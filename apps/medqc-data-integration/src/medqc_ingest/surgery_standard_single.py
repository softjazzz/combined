"""标准表单例正式操作。范围固定为已核验的一条四键和一个源版本。"""

import json
import re
import sqlite3
from contextlib import closing
from hashlib import sha256

from medqc_ingest import primary_store
from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.clinical_primary import digest
from medqc_ingest.clinical_roster import _manifest
from medqc_ingest.delivery import contract_identity

BUSINESS_KEY_SHA = "b66f6a38a8e561ad6e7f3394e8cbaf59114ee1d34a3006307bfa543d4db91475"
BODY_SHA = "e01bb9f31374d48b0c8b3275a1d5effc24881e0103485f59189b9422197bffd5"
GENERATION = 861733
ACTIVATION = 3
LENGTH = 494
AUDIT = "sync_material.clinical_standard_surgery_single_audit"
STAMP_WITHOUT_RECORD_DATETIME = (
    "encode(sha256(convert_to((to_jsonb(s)-'record_datetime')::text,'UTF8')),'hex')"
)


def _endpoint(settings, role):
    require(
        (settings.host, settings.port, settings.database)
        == ("127.0.0.1", 5432, "medqc_sync_" + role),
        "standard_production_endpoint",
    )


def _locked(settings, role, locks):
    _endpoint(settings, role)
    return std.locked_snapshot(settings, role, locks, readonly=role == "ingest")


def _audit(q, *, lock=True):
    q.execute(
        f"SELECT source_key_hash,source_epoch::text,generation,activation,body_sha256,"
        f"row_stamp,rollback_ref FROM {AUDIT} WHERE case_doc_hash=%s"
        + (" FOR UPDATE" if lock else ""),
        (BUSINESS_KEY_SHA,),
    )
    return q.fetchone()


def _owner(q, keys, *, lock=True):
    q.execute(
        f"SELECT source_key_hash,source_epoch::text,generation,row_stamp FROM {std.OWNER} "
        f"WHERE {std.WHERE_KEY}" + (" FOR UPDATE" if lock else ""),
        keys,
    )
    return q.fetchone()


def _write(q, keys, pub, values, approval):
    prior = _audit(q)
    owner = _owner(q, keys)
    identity = (pub["source_key_hash"], pub["source_epoch"], GENERATION)
    if prior:
        require(
            prior[:5] == (*identity, ACTIVATION, BODY_SHA)
            and prior[6] is None
            and owner == (*identity, prior[5]),
            "standard_single_audit_conflict",
        )
    else:
        require(owner is None, "standard_single_preexisting_owner")
    state = std._sync_row(q, keys, identity[1], identity[0], GENERATION, values)
    require(state == ("unchanged" if prior else "inserted"), "standard_single_row_conflict")
    if not prior:
        q.execute(
            f"INSERT INTO {AUDIT} (case_doc_hash,source_key_hash,source_epoch,generation,"
            "activation,body_sha256,row_stamp,insert_ref) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
            (BUSINESS_KEY_SHA, *identity, ACTIVATION, BODY_SHA, _owner(q, keys)[3], approval),
        )
    return state


def _rollback(q, keys, key, approval):
    audit = _audit(q)
    require(
        audit and audit[:1] == (key,) and audit[2:5] == (GENERATION, ACTIVATION, BODY_SHA),
        "standard_single_audit_missing",
    )
    owner = _owner(q, keys)
    q.execute(
        f"SELECT {std.STAMP} FROM cdm.surgery_record s WHERE {std.WHERE_KEY} FOR UPDATE", keys
    )
    row = q.fetchone()
    if audit[6] is not None:
        require(row is None and owner == (*audit[:3], None), "standard_single_rollback_conflict")
        return "already_rolled_back"
    require(
        row == (audit[5],) and owner == (*audit[:3], audit[5]), "standard_single_rollback_conflict"
    )
    require(
        std._sync_row(q, keys, audit[1], key, GENERATION, None) == "withdrawn",
        "standard_single_rollback_conflict",
    )
    q.execute(
        f"UPDATE {AUDIT} SET rollback_ref=%s,rolled_back_by=current_user,"
        "rolled_back_at=clock_timestamp() WHERE case_doc_hash=%s",
        (approval, BUSINESS_KEY_SHA),
    )
    return "rolled_back"


def _column_type_matches(q, table, column, sql_type):
    q.execute(
        "SELECT atttypid=to_regtype(%s) FROM pg_catalog.pg_attribute "
        "WHERE attrelid=to_regclass(%s) AND attname=%s AND attnum>0 AND NOT attisdropped",
        (sql_type, table, column),
    )
    row = q.fetchone()
    return row[0] if row is not None else None


def _verify_enrichment_column(q, keys, *, prepare):
    column = _column_type_matches(
        q, "cdm.surgery_record", "record_datetime", "timestamp without time zone"
    )
    if column is None and prepare:
        q.execute(
            f"SELECT EXISTS (SELECT 1 FROM {std.OWNER} WHERE row_stamp IS NOT NULL "
            f"AND NOT ({std.WHERE_KEY})) OR EXISTS (SELECT 1 FROM {AUDIT} "
            "WHERE case_doc_hash<>%s AND row_stamp IS NOT NULL AND rollback_ref IS NULL)",
            (*keys, BUSINESS_KEY_SHA),
        )
        require(q.fetchone() == (False,), "standard_enrichment_other_active_fingerprints")
        q.execute(
            "ALTER TABLE cdm.surgery_record ADD COLUMN record_datetime timestamp without time zone"
        )
        return
    require(column is True, "standard_enrichment_record_datetime_type")


def _enrich(q, keys, pub, fields, *, write, approval=None):
    prior = _audit(q, lock=write)
    owner = _owner(q, keys, lock=write)
    identity = (pub["source_key_hash"], pub["source_epoch"], GENERATION)
    require(
        prior
        and prior[:5] == (*identity, ACTIVATION, BODY_SHA)
        and prior[6] is None
        and prior[5] is not None
        and owner == (*identity, prior[5]),
        "standard_enrichment_audit",
    )
    if approval is not None:
        q.execute(
            f"SELECT insert_ref,to_jsonb(a)->>'enrich_ref' FROM {AUDIT} a WHERE case_doc_hash=%s",
            (BUSINESS_KEY_SHA,),
        )
        insert_ref, enrich_ref = q.fetchone()
        require(
            approval != insert_ref and enrich_ref in (None, approval),
            "standard_enrichment_approval",
        )
    values = tuple(std._enrichment_values(fields).values())
    record_time = values[-1]
    _verify_enrichment_column(q, keys, prepare=approval is not None)
    columns = ",".join(std.ENRICH_FIELDS)

    def read_row():
        q.execute(
            f"SELECT {std.STAMP},{STAMP_WITHOUT_RECORD_DATETIME},"
            f"to_jsonb(s)-%s::text[],surgery_process,{columns} "
            f"FROM cdm.surgery_record s WHERE {std.WHERE_KEY}" + (" FOR UPDATE" if write else ""),
            (list(std.ENRICH_FIELDS), *keys),
        )
        rows = q.fetchall()
        require(len(rows) == 1, "standard_enrichment_row_count")
        return rows[0]

    current_stamp, legacy_stamp, protected, body, *current_values = read_row()
    before = tuple(current_values)
    require(
        (current_stamp == prior[5] or (before[-1] is None and legacy_stamp == prior[5]))
        and isinstance(body, str)
        and len(body) == LENGTH
        and sha256(body.encode()).hexdigest() == BODY_SHA,
        "standard_enrichment_row_conflict",
    )
    require(
        before[-1] in (None, record_time)
        and all(
            current == value or current is None or not current.strip()
            for current, value in zip(before[:-1], values[:-1], strict=True)
        ),
        "standard_enrichment_value_conflict",
    )
    if before == values:
        return "unchanged"
    if not write:
        return "would_enrich"

    assignments = ",".join(column + "=%s" for column in std.ENRICH_FIELDS)
    q.execute(
        f"UPDATE cdm.surgery_record SET {assignments} WHERE {std.WHERE_KEY}",
        (*values, *keys),
    )
    require(q.rowcount == 1, "standard_enrichment_row_count")
    stamp, _, actual_protected, actual_body, *actual_values = read_row()
    require(
        (actual_protected, actual_body) == (protected, body) and tuple(actual_values) == values,
        "standard_enrichment_readback",
    )
    q.execute(f"UPDATE {std.OWNER} SET row_stamp=%s WHERE {std.WHERE_KEY}", (stamp, *keys))
    if approval is None:
        q.execute(
            f"UPDATE {AUDIT} SET row_stamp=%s WHERE case_doc_hash=%s", (stamp, BUSINESS_KEY_SHA)
        )
    else:
        column = _column_type_matches(q, AUDIT, "enrich_ref", "text")
        require(column is not False, "standard_enrichment_audit_ref_type")
        if column is None:
            q.execute(f"ALTER TABLE {AUDIT} ADD COLUMN enrich_ref text")
        q.execute(
            f"UPDATE {AUDIT} SET row_stamp=%s,enrich_ref=%s WHERE case_doc_hash=%s "
            "AND enrich_ref IS NULL RETURNING enrich_ref",
            (stamp, approval, BUSINESS_KEY_SHA),
        )
        require(q.fetchone() == (approval,), "standard_enrichment_approval")
    require(
        _owner(q, keys) == (*identity, stamp) and _audit(q) == (*prior[:5], stamp, prior[6]),
        "standard_enrichment_stamp_readback",
    )
    return "enriched"


def run(args, state, resolved, roster_hash, binding, *, target=None):
    require(
        not args.retry
        and args.visit
        and args.expect_document
        and (args.expect_generation, args.expect_activation) == (GENERATION, ACTIVATION),
        "standard_single_authorization",
    )
    if target is None:
        require(
            args.execute
            and not args.isolated_cdm
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", args.approval_ref or ""),
            "standard_single_authorization",
        )
    else:
        std.require_isolated_target(target, "cdm")
        require(
            args.enrich_existing
            and args.isolated_cdm
            and args.production_action is None
            and args.approval_ref is None
            and std._endpoint_id(target) != std._endpoint_id(binding.cdm),
            "standard_enrichment_scope",
        )
    matches = [(c, n) for c, n in resolved.items() if c[2] == args.visit]
    require(len(matches) == 1, "standard_visit_not_unique")
    case, native = matches[0]
    doc = args.expect_document
    keys = (*case, doc)
    require(digest(list(keys)) == BUSINESS_KEY_SHA, "standard_single_scope")
    native_key = digest(dict(zip(std.KEYS, (*native, doc), strict=True)))
    _endpoint(binding.cdm, "cdm")
    contract = binding.contracts[std.KIND]
    locks = std.delivery_locks(contract)
    if args.production_action == "rollback":
        with _locked(binding.cdm, "cdm", locks) as q:
            result = _rollback(q, keys, native_key, args.approval_ref)
    else:
        production_enrich = args.production_action == "enrich"
        require(
            target is not None or args.production_action in ("insert", "enrich"),
            "standard_single_action",
        )
        _endpoint(binding.ingest, "ingest")
        fingerprint = _manifest(roster_hash, args.day, binding)
        cases = tuple(sorted(resolved.values()))
        with closing(sqlite3.connect(state.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            grouped = std._members(db, cases, fingerprint)
            std._capture_complete(db, cases, native, grouped)
            entry, status, receipt = grouped[native][doc]
        require(
            status == "succeeded"
            and receipt.get("readback") is True
            and receipt.get("generation") == GENERATION
            and entry["source_key"] == native_key,
            "standard_single_ledger",
        )
        with (
            _locked(binding.ingest, "ingest", [("extract:" + contract.spec.name, False)]) as iq,
            std.locked_snapshot(
                binding.cdm,
                "cdm",
                locks,
                readonly=target is not None,
                exclusive_tables=("cdm.surgery_record", std.OWNER, AUDIT)
                if production_enrich
                else (),
            ) as q,
        ):
            live = std._current(iq, contract, native)
            current = live.get(doc)
            require(
                current is not None
                and current.generation == GENERATION
                and current.source_key == native_key
                and current.pin == entry["pin"]
                and current.action == "USABLE"
                and sum(std._family(d) == std._family(doc) for d in live) == 1,
                "standard_single_lifecycle",
            )
            q.execute(
                "SELECT 1 FROM cdm.mr WHERE institute_id=%s AND patient_id=%s AND visit_id=%s",
                case,
            )
            require(q.fetchall() == [(1,)], "standard_business_case_missing")
            spec = contract.spec
            q.execute(
                "SELECT source_epoch::text,activation,mapping_hash,bootstrap_required "
                "FROM sync_delivery.contract "
                "WHERE interface_name=%s",
                (spec.name,),
            )
            registered = q.fetchone()
            require(
                registered
                and registered[1:]
                == (ACTIVATION, contract_identity(spec, spec.evidence_version), False),
                "standard_single_contract",
            )
            materials = primary_store._collect(
                iq, q, "clinical", std.KIND, native, contract, exact_key=native_key
            )
            require(len(materials) == 1, "standard_receipt_missing")
            m = materials[0]
            pub = m["publication"]
            require(
                tuple(m["native_key"]) == (*native, doc)
                and pub["row_hash"] == entry["pin"]
                and pub["source_key_hash"] == native_key
                and pub["generation"] == GENERATION
                and pub["activation"] == ACTIVATION
                and pub["source_epoch"] == registered[0]
                and pub["mapping_hash"] == registered[2]
                and isinstance(m["body"], str)
                and len(m["body"]) == LENGTH
                and sha256(m["body"].encode()).hexdigest() == BODY_SHA,
                "standard_single_version",
            )
            if production_enrich:
                result = _enrich(
                    q, keys, pub, m["native_fields"], write=True, approval=args.approval_ref
                )
            elif target is None:
                result = _write(
                    q, keys, pub, std._values(m, std._has_record_datetime(q)), args.approval_ref
                )
            else:
                with std.locked_snapshot(target, "cdm", locks, readonly=not args.execute) as tq:
                    result = _enrich(tq, keys, pub, m["native_fields"], write=args.execute)
    print(
        json.dumps(
            {
                "state": result,
                "generation": GENERATION,
                "activation": ACTIVATION,
                "approved_body_sha256": BODY_SHA,
                "approved_length": LENGTH,
            }
        )
    )
    return 0
