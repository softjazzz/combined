"""把已确认的 Clinical 手术文书写入隔离 CDM 的标准表，正文保持原值。"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from hashlib import sha256
from typing import NamedTuple

from medqc_ingest import primary_store
from medqc_ingest.clinical_daily import KEYS, independent_database, require
from medqc_ingest.clinical_primary import digest
from medqc_ingest.clinical_roster import CAPTURE_CASES, _manifest
from medqc_ingest.config import source_zone
from medqc_ingest.domain import ErrorKind, IngestError, advisory_lock_key, denormalize
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.repositories.postgres import _connect

KIND = "surgery_record"
WHERE_KEY = "institute_id=%s AND patient_id=%s AND visit_id=%s AND document_id=%s"
STAMP = "encode(sha256(convert_to(to_jsonb(s)::text,'UTF8')),'hex')"
FIELDS = (
    "document_title",
    "record_content",
    "surgery_process",
    "submit_datetime",
    "last_modified_datetime",
    "surgery_begin_time",
    "surgery_end_time",
)
# 正式版本需另行复审后锁定批准号、生效出院日及机构策略摘要。本候选不放行。
SERIAL_RELEASES = frozenset()
OWNER = "sync_material.clinical_standard_surgery_owner"
ENRICH_TEXT_FIELDS = ("dept_name", "surgery_name", "surgeon", "anesthesia_method")
ENRICH_FIELDS = (*ENRICH_TEXT_FIELDS, "record_datetime")


class CurrentRevision(NamedTuple):
    generation: int
    source_key: str
    pin: str
    action: str
    reasons: tuple[str, ...]


def delivery_locks(contract):
    return (
        ("delivery:destination", True),
        ("target:web.mr", True),
        ("target:web." + contract.table, False),
        ("target:" + contract.spec.name, False),
    )


def case_snapshot_locks(contract, ingest_locks, discharge_anchor):
    locks = delivery_locks(contract)
    if discharge_anchor is not None:
        from medqc_ingest import discharge_roster

        ingest_locks = (*ingest_locks, ("extract:" + discharge_roster.INTERFACE, True))
        locks = (*locks, ("target:" + discharge_roster.INTERFACE, True))
    return ingest_locks, locks


@contextmanager
def locked_snapshot(settings, role, locks, *, readonly, exclusive_tables=()):
    independent_database(settings, role)
    kind = ErrorKind.INGEST_CONNECT if role == "ingest" else ErrorKind.CDM_CONNECT
    with (
        closing(_connect(settings, kind, "standard_connect", readonly=readonly)) as conn,
        conn.cursor() as q,
    ):
        # 会话锁先于 RR 快照建立。进程异常结束时由数据库释放。
        for scope, shared in locks:
            fn = "pg_try_advisory_lock_shared" if shared else "pg_try_advisory_lock"
            q.execute(f"SELECT {fn}(%s)", (advisory_lock_key(scope),))
            require(q.fetchone()[0], "standard_busy")
        conn.commit()
        mode = "READ ONLY" if readonly else "READ WRITE"
        q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ " + mode)
        q.execute("SET LOCAL lock_timeout='3s'")
        q.execute("SET LOCAL statement_timeout='15s'")
        q.execute("SET LOCAL TIME ZONE 'UTC'")
        if exclusive_tables:
            # 加列前先锁定业务表与指纹账本，再由 SELECT 建立 RR 快照。
            q.execute("LOCK TABLE " + ",".join(exclusive_tables) + " IN ACCESS EXCLUSIVE MODE")
        q.execute("SELECT current_database()")
        require(q.fetchone()[0] == settings.database, "standard_database")
        yield q
        conn.commit()


def _members(db, cases, fingerprint, *, kind=KIND):
    require(
        db.execute("SELECT fingerprint FROM manifest").fetchall() == [(fingerprint,)],
        "roster_run_changed",
    )
    grouped = defaultdict(dict)
    for key, payload, state, result in db.execute(
        "SELECT unit_key,payload,state,result FROM units WHERE phase='publish' AND unit_key GLOB ?",
        (kind + ":*",),
    ):
        entry = json.loads(payload)
        native = tuple(entry["keys"][:3])
        doc = entry["keys"][3]
        require(
            entry["kind"] == kind
            and native in cases
            and len(entry["keys"]) == 4
            and doc not in grouped[native]
            and key == kind + ":" + entry["source_key"]
            and digest(dict(zip(KEYS, entry["keys"], strict=True))) == entry["source_key"],
            "standard_member_identity",
        )
        grouped[native][doc] = (entry, state, json.loads(result) if result else {})
    return grouped


def _capture_complete(db, cases, native, grouped, *, kind=KIND):
    offset = cases.index(native) // CAPTURE_CASES * CAPTURE_CASES
    chunk = cases[offset : offset + CAPTURE_CASES]
    row = db.execute(
        "SELECT state,payload,result FROM units WHERE phase='capture' AND unit_key=?",
        (f"{offset:04d}:{kind}",),
    ).fetchone()
    require(
        row
        and row[0] == "succeeded"
        and json.loads(row[1]) == {"kind": kind, "cases": list(map(list, chunk))}
        and json.loads(row[2])
        == {
            "observed": sum(len(grouped[c]) for c in chunk),
            "zero_row_visits": sum(not grouped[c] for c in chunk),
        },
        "standard_capture_incomplete",
    )


def _family(doc):
    # 数字尾段只是可能的修订线索，同前缀本身不能证明替代关系。
    head, sep, revision = doc.rpartition("||")
    return (
        ("revision", head)
        if head and sep and revision.isascii() and revision.isdigit()
        else ("id", doc)
    )


def serial_inputs(evidence, contract):
    live, bodies, windows = {}, {}, {}
    for doc, (revision, raw) in evidence.items():
        fields = dict(zip(contract.columns, raw["values"], strict=True))
        live[doc] = revision
        bodies[doc] = fields["surgery_process"]
        require(bodies[doc] is None or isinstance(bodies[doc], str), "surgery_serial_body")
        try:
            start, end = (
                _timestamp(denormalize(fields[k]), local=True)
                for k in ("surgery_begin_time", "surgery_end_time")
            )
        except (ValueError, TypeError, AttributeError, IngestError):
            continue
        if start and end and start < end:
            windows[doc] = (start, end)
    return live, bodies, windows


def _revision_blocks(live, *, kind=KIND, serial_bodies=None, windows=None):
    if serial_bodies is not None:
        # 流水号候选。整组先判重，保证同文异号不会先到先得。
        require(kind == KIND and live.keys() == serial_bodies.keys(), "serial_evidence_scope")
        counts = Counter(
            body for doc, body in serial_bodies.items() if live[doc].action == "USABLE" and body
        )

        families = defaultdict(list)
        for doc, rev in live.items():
            if rev.action == "USABLE":
                families[_family(doc)].append(doc)
        unsafe = set()
        for docs in families.values():
            if len(docs) < 2:
                continue
            if not windows or any(d not in windows for d in docs):
                unsafe.update(docs)
                continue
            ordered = sorted(windows[d] for d in docs)
            if any(
                a[0].date() == b[0].date() or a[1] > b[0]
                for a, b in zip(ordered, ordered[1:], strict=False)
            ):
                unsafe.update(docs)

        def serial_block(doc, current):
            if current and current.action == "HOLD":
                return "held"
            if current and counts[serial_bodies[doc]] > 1:
                family = families[_family(doc)]
                if doc in unsafe or counts[serial_bodies[doc]] != sum(
                    serial_bodies[d] == serial_bodies[doc] for d in family
                ):
                    return "possible_duplicate"
            if current and windows is not None and doc in unsafe:
                return "ambiguous_revision"
            return None

        return serial_block, lambda doc: doc in live and live[doc].action == "HOLD"

    if kind == KIND:
        # 同前缀只能提示身份待核。不得跨完整文书号传播删除、HOLD 或排序。
        peers = Counter(_family(doc) for doc in live)

        def blocked(doc, current):
            if current and current.action == "HOLD":
                return "held"
            if current and peers[_family(doc)] > 1:
                return "ambiguous_revision"
            return None

        return blocked, lambda doc: doc in live and live[doc].action == "HOLD"

    # 其余文书沿用既有合同。

    families = Counter()
    held_revisions = {}
    for doc, current in live.items():
        family = _family(doc)
        # 只有单独命中已批准作废的修订不构成并存歧义。所有 HOLD 仍阻断低修订。
        if current.reasons != ("IS_DELETED_APPROVED_HOLD",):
            families[family] += 1
        if family[0] == "revision" and current.action == "HOLD":
            revision = int(doc.rsplit("||", 1)[1])
            held_revisions[family] = max(held_revisions.get(family, -1), revision)

    def held_at_or_after(doc):
        maximum = held_revisions.get(_family(doc))
        return maximum is not None and int(doc.rsplit("||", 1)[1]) <= maximum

    def revision_block(doc, current):
        if (current and current.action == "HOLD") or held_at_or_after(doc):
            return "held"
        if current and families[_family(doc)] > 1:
            return "ambiguous_revision"
        return None

    return revision_block, held_at_or_after


def _current_evidence(iq, contract, native, *, require_complete=False):
    iq.execute(
        "SELECT p.payload,p.row_hash,v.generation,p.source_key_hash FROM cache_raw.source_record p "
        "JOIN sync_delivery.current_revision v USING(interface_name,source_key_hash) "
        "JOIN sync_delivery.revision r USING(interface_name,source_key_hash,generation) "
        "WHERE p.interface_name=%s AND p.payload->>'institute_id'=%s "
        "AND p.payload->>'patient_id'=%s "
        "AND p.payload->>'visit_id'=%s AND r.row_hash=p.row_hash AND r.payload=p.payload "
        "AND EXISTS (SELECT 1 FROM sync_delivery.membership m "
        "JOIN sync_ops.sync_batch b USING(batch_id) "
        "WHERE m.interface_name=v.interface_name AND m.source_key_hash=v.source_key_hash "
        "AND m.generation=v.generation AND b.status='succeeded') LIMIT 20001",
        (contract.spec.name, *native),
    )
    records = {}
    for payload, pin, generation, key in iq.fetchall():
        native_key = {k: payload[k] for k in KEYS}
        doc = native_key["document_id"]
        require(
            digest(payload) == pin and digest(native_key) == key and doc not in records,
            "standard_revision_evidence",
        )
        original = json.loads(payload["source_payload"])
        admission = contract.lifecycle_admission(original)
        revision = CurrentRevision(
            generation, key, pin, admission["action"], tuple(admission["reasons"])
        )
        records[doc] = (revision, original)
    require(len(records) <= 20000, "standard_case_budget")
    if require_complete:
        iq.execute(
            "SELECT source_key_hash FROM cache_raw.source_record WHERE interface_name=%s "
            "AND payload->>'institute_id'=%s AND payload->>'patient_id'=%s "
            "AND payload->>'visit_id'=%s LIMIT 20001",
            (contract.spec.name, *native),
        )
        require(
            {row[0] for row in iq.fetchall()}
            == {revision.source_key for revision, _ in records.values()},
            "daily_dedup_current_evidence_incomplete",
        )
    return records


def _current(iq, contract, native):
    return {doc: evidence[0] for doc, evidence in _current_evidence(iq, contract, native).items()}


def _has_record_datetime(q, kind=KIND):
    # 读物理表列，避免把列级 SELECT 授权误当作目标表结构。
    q.execute(
        "SELECT attname FROM pg_catalog.pg_attribute "
        "WHERE attrelid=to_regclass(%s) AND attnum>0 AND NOT attisdropped",
        ("cdm." + kind,),
    )
    columns = {name for (name,) in q.fetchall()}
    required = (
        FIELDS
        if kind == KIND
        else tuple(
            column
            for column in primary_store.cache_spec(kind).publish.target_columns
            if column != "record_datetime"
        )
    )
    require({*KEYS, *required} <= columns, "standard_required_columns_missing")
    return "record_datetime" in columns


def _timestamp(value, *, local=False):
    if value is None:
        return None
    result = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    require(result.tzinfo is not None, "standard_time_offset_missing")
    return result.astimezone(source_zone("Asia/Shanghai")).replace(tzinfo=None) if local else result


def _values(material, has_record_datetime, kind=KIND):
    if kind != KIND:
        native = material["native_fields"]
        source_fields = {
            "record_datetime": "record_time",
            "submit_datetime": "submit_time",
            "last_modified_datetime": "last_modified_time",
        }
        values = {}
        for mapping in primary_store.cache_spec(kind).publish.mappings:
            column = mapping.target
            if column in KEYS or column == "record_datetime" and not has_record_datetime:
                continue
            value = denormalize(native[source_fields.get(column, column)])
            values[column] = (
                _timestamp(value, local=True) if mapping.target_type == "datetime" else value
            )
        if has_record_datetime and "record_datetime" not in values:
            values["record_datetime"] = _timestamp(denormalize(native["record_time"]), local=True)
        require(values["record_content"] == material["body"], "standard_body_mapping")
        return values
    fields = material["raw_fields"]
    times = material["times"]
    values = {
        "document_title": material["title"],
        "record_content": fields["record_content"],
        "surgery_process": material["body"],
        "submit_datetime": _timestamp(times["submit_time"], local=True),
        "last_modified_datetime": _timestamp(times["modified_time"], local=True),
        "surgery_begin_time": _timestamp(times["surgery_begin_time"]),
        "surgery_end_time": _timestamp(times["surgery_end_time"]),
    }
    if has_record_datetime:
        values["record_datetime"] = _timestamp(times["record_time"], local=True)
    return values


def _enrichment_values(fields):
    text_values = tuple(fields.get(column) for column in ENRICH_TEXT_FIELDS)
    require(
        all(isinstance(value, str) and value.strip() for value in text_values),
        "standard_enrichment_source_empty",
    )
    source_time = denormalize(fields.get("record_time"))
    require(isinstance(source_time, str) and source_time, "standard_enrichment_record_time_missing")
    return dict(
        zip(ENRICH_FIELDS, (*text_values, _timestamp(source_time, local=True)), strict=True)
    )


def _owner_table(kind):
    require(
        kind in {KIND, "presurg_summary", "postsurg_firstcourse_record"},
        "standard_document_kind",
    )
    return OWNER if kind == KIND else f"sync_material.clinical_standard_{kind}_owner"


def _owner_exists(q, kind=KIND):
    q.execute("SELECT to_regclass(%s) IS NOT NULL", (_owner_table(kind),))
    return q.fetchone()[0]


def _other_source_same_body(
    q,
    keys,
    body,
    owner_exists,
    *,
    table="cdm.surgery_record",
    owner_table=OWNER,
    body_column="surgery_process",
    distinct=(),
):
    # 新手术异号同文须复核。已归属的原件仍按完整键核对版本。
    where = "s.institute_id=%s AND s.patient_id=%s AND s.visit_id=%s AND s.document_id<>%s"
    owned = (
        f" AND NOT EXISTS (SELECT 1 FROM {owner_table} o WHERE "
        + " AND ".join("o." + k + "=s." + k for k in KEYS)
        + f" AND o.row_stamp={STAMP})"
        if owner_exists
        else ""
    )
    where += " AND NOT (s.document_id=ANY(%s))"
    q.execute(
        f"SELECT 1 FROM {table} s WHERE " + where + f" AND s.{body_column}=%s" + owned + " LIMIT 1",
        (*keys, list(distinct), body),
    )
    return q.fetchone() is not None


def _other_standard_revision(q, keys, planned_withdrawals, *, table="cdm.surgery_record"):
    family = _family(keys[3])
    if family[0] != "revision":
        return False
    q.execute(
        f"SELECT document_id FROM {table} "
        "WHERE institute_id=%s AND patient_id=%s AND visit_id=%s "
        "AND document_id<>%s AND starts_with(document_id,%s) LIMIT 20001",
        (*keys, family[1] + "||"),
    )
    rows = q.fetchall()
    require(len(rows) <= 20000, "standard_case_budget")
    return any(doc not in planned_withdrawals and _family(doc) == family for (doc,) in rows)


def _sync_row(
    q,
    keys,
    epoch,
    key,
    generation,
    values,
    *,
    write=True,
    owner_exists=True,
    planned_withdrawals=(),
    insert_only=False,
    kind=KIND,
    diagnostic=None,
    preserve_current=False,
    serial_peers=None,
    verified_dates=False,
):
    def conflict(reason):
        if diagnostic is not None:
            diagnostic["reason"] = reason
        return "conflict"

    if insert_only and values is None:
        return conflict("insert_without_material")
    owner_table = _owner_table(kind)
    table = "cdm." + kind
    body_column = "surgery_process" if kind == KIND else "record_content"
    q.execute(
        "SELECT 1 FROM sync_delivery.receipt WHERE interface_name=%s "
        "AND target_key_hash=%s LIMIT 1",
        ("web." + kind, digest(dict(zip(KEYS, keys, strict=True)))),
    )
    if q.fetchone():
        return conflict("cache_receipt_present")
    lock = " FOR UPDATE" if write else ""
    owner = None
    if owner_exists:
        q.execute(
            f"SELECT source_epoch::text,source_key_hash,generation,row_stamp FROM {owner_table} "
            f"WHERE {WHERE_KEY}" + lock,
            keys,
        )
        owner = q.fetchone()
    q.execute(f"SELECT {STAMP} FROM {table} s WHERE {WHERE_KEY}" + lock, keys)
    row = q.fetchone()
    if owner and (owner[:2] != (epoch, key) or generation < owner[2]):
        return conflict("owner_identity_or_newer_generation")
    if row and (not owner or owner[3] != row[0]):
        return conflict("row_unowned_or_modified")
    if insert_only and owner and (not row or owner[2] != generation):
        return conflict("insert_owner_collision")
    if values is None:
        # 异号并存不能撤销手术原件。后继代际待核时保留原指纹与原代际。
        if preserve_current and owner and (kind == KIND or owner[2] == generation):
            if row:
                return "retained"
            if owner[3] is not None:
                return conflict("owned_standard_missing")
            # 已撤回的归属继续保持空行，待核只按成员计一次。
            return "absent"
        if write and row:
            q.execute(f"DELETE FROM {table} WHERE {WHERE_KEY}", keys)
        if write and owner and (row or (owner[2], owner[3]) != (generation, None)):
            q.execute(
                f"UPDATE {owner_table} SET row_stamp=NULL,generation=%s WHERE {WHERE_KEY}",
                (generation, *keys),
            )
        if row:
            return "withdrawn" if write else "would_withdraw"
        return "absent"
    if owner and owner[3] is None and (owner[2] == generation or serial_peers is not None):
        return "revoked"
    if serial_peers is not None and owner:
        if not row:
            return conflict("owned_standard_missing")
        if generation > owner[2]:
            # 源时钟仅作倒退否决。只有同完整键、有新代际和投递凭据才允许更新。
            q.execute(f"SELECT last_modified_datetime FROM {table} WHERE {WHERE_KEY}", keys)
            previous = q.fetchone()[0]
            incoming = values.get("last_modified_datetime")
            if previous is not None and (incoming is None or incoming < previous):
                return conflict("older_source_revision")
    ignored = set(planned_withdrawals) if not write else set()
    if serial_peers is not None:
        require(kind == KIND and owner_exists, "surgery_serial_owner_required")
        # 只豁免同机构同就诊、完整键与当前源一致且指纹完好的本源兄弟。
        q.execute(
            f"SELECT s.document_id,o.source_key_hash,o.generation FROM {table} s "
            f"JOIN {owner_table} o USING(institute_id,patient_id,visit_id,document_id) "
            "WHERE s.institute_id=%s AND s.patient_id=%s AND s.visit_id=%s "
            f"AND o.source_epoch=%s AND o.row_stamp={STAMP}",
            (*keys[:3], epoch),
        )
        for doc, peer_key, peer_generation in q.fetchall():
            if doc == keys[3] or _family(doc) != _family(keys[3]):
                continue
            peer = serial_peers.get(doc)
            if (
                peer
                and peer.action == "USABLE"
                and peer.source_key == peer_key
                and peer.generation == peer_generation
            ):
                peer_keys = (*keys[:3], doc)
                q.execute(
                    "SELECT 1 FROM sync_delivery.receipt WHERE interface_name=%s "
                    "AND target_key_hash=%s LIMIT 1",
                    ("web." + KIND, digest(dict(zip(KEYS, peer_keys, strict=True)))),
                )
                if not q.fetchone():
                    ignored.add(doc)
    if _other_standard_revision(q, keys, ignored, table=table):
        return conflict("other_standard_revision")
    if _other_source_same_body(
        q,
        keys,
        values[body_column],
        owner_exists and (kind != KIND or (bool(row) and serial_peers is None)),
        table=table,
        owner_table=owner_table,
        body_column=body_column,
        distinct=ignored if verified_dates and serial_peers is not None else (),
    ):
        return "possible_duplicate"
    columns = tuple(values)
    parameters = tuple(values.values())
    if row and owner[2] == generation:
        q.execute(f"SELECT {','.join(columns)} FROM {table} WHERE {WHERE_KEY}", keys)
        require(q.fetchone() == parameters, "standard_idempotent_readback")
        return "unchanged"
    if not write:
        return "would_update" if row else "would_insert"
    if row:
        q.execute(
            f"UPDATE {table} SET "
            + ",".join(col + "=%s" for col in columns)
            + f" WHERE {WHERE_KEY}",
            (*parameters, *keys),
        )
    else:
        q.execute(
            f"INSERT INTO {table} ({','.join((*KEYS, *columns))}) "
            + "VALUES ("
            + ",".join(["%s"] * (len(KEYS) + len(columns)))
            + ")",
            (*keys, *parameters),
        )
    q.execute(f"SELECT {STAMP},{','.join(columns)} FROM {table} s WHERE {WHERE_KEY}", keys)
    stamp, *actual = q.fetchone()
    require(tuple(actual) == parameters, "standard_target_readback")
    q.execute(
        f"INSERT INTO {owner_table} VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (institute_id,patient_id,visit_id,document_id) DO UPDATE SET "
        "generation=excluded.generation,row_stamp=excluded.row_stamp",
        (*keys, epoch, key, generation, stamp),
    )
    return "updated" if row else "inserted"


REVIEW = frozenset(
    {
        "conflict",
        "possible_duplicate",
        "revoked",
        "unconfirmed",
        "ambiguous_revision",
        "unconfirmed_presence",
    }
)
MEMBER_EVIDENCE_ERRORS = frozenset(
    {
        "standard_receipt_missing",
        "standard_current_delivery_mismatch",
        "primary_revision_missing",
        "primary_revision_hash",
        "primary_membership_unconfirmed",
        "primary_operation_unconfirmed",
        "primary_target_key_hash",
        "primary_target_not_equal",
    }
)


def _member_material(iq, cq, native, contract, entry, state, result, current, blocked):
    doc = entry["keys"][3]
    if current is None:
        return "unconfirmed", None, None
    generation, key, pin = current.generation, current.source_key, current.pin
    require(key == entry["source_key"], "standard_current_key")
    if blocked:
        return blocked, None, None
    if (
        pin != entry["pin"]
        or state != "succeeded"
        or result.get("readback") is not True
        or generation != result.get("generation")
    ):
        return "unconfirmed", None, None
    versions = primary_store._collect(
        iq, cq, "clinical", contract.table, native, contract, exact_key=key
    )
    require(len(versions) == 1, "standard_receipt_missing")
    material = versions[0]
    pub = material["publication"]
    require(
        tuple(material["native_key"]) == (*native, doc)
        and pub["row_hash"] == pin
        and pub["generation"] == generation,
        "standard_current_delivery_mismatch",
    )
    if not material["body"] or not material["body"].strip():
        return "empty", None, pub
    return "usable", material, pub


def _member_values(
    iq,
    cq,
    native,
    contract,
    entry,
    state,
    result,
    current,
    blocked,
    with_time,
    *,
    enriched=False,
    fill_available=False,
):
    reason, material, pub = _member_material(
        iq, cq, native, contract, entry, state, result, current, blocked
    )
    if reason != "usable":
        return reason, None, pub
    values = _values(material, with_time, contract.table)
    if enriched:
        values.update(_enrichment_values(material["native_fields"]))
    elif fill_available and contract.table == KIND:
        values.update(
            (field, denormalize(material["native_fields"].get(field)))
            for field in ENRICH_TEXT_FIELDS
        )
    return reason, values, pub


def _endpoint_id(settings):
    return (settings.host, settings.port, settings.database)


def verify_mr(q, case):
    q.execute(
        "SELECT 1 FROM cdm.mr WHERE institute_id=%s AND patient_id=%s AND visit_id=%s", case
    )
    require(q.fetchall() == [(1,)], "standard_business_case_missing")


def reconcile_case(
    binding,
    target,
    case,
    native,
    members,
    *,
    active_contract=None,
    expect=None,
    details=None,
    kind=KIND,
    from_queue=False,
    formal_trial=False,
    discharge_anchor=None,
    serial=False,
    serial_release=None,
):
    if serial:
        require(kind == KIND and target is not None, "surgery_serial_isolated_only")
        if formal_trial:
            require(from_queue and serial_release in SERIAL_RELEASES, "serial_release_locked")
        else:
            require_isolated_target(binding.ingest, "ingest")
            require_isolated_target(binding.cdm, "cdm")
            require_isolated_target(target, "cdm")
    owner_table = _owner_table(kind)
    contract = binding.contracts[kind]
    body_column = "surgery_process" if kind == KIND else "record_content"
    counts = Counter()
    matched = None
    if formal_trial:
        from medqc_ingest.surgery_standard_single import _endpoint

        require(from_queue and target is binding.cdm, "standard_formal_trial_target")
        _endpoint(target, "cdm")
        require(target.user == "medqc_sync", "standard_formal_trial_role")
    elif target is not None:
        require_isolated_target(target, "cdm")
    same = target is not None and _endpoint_id(target) == _endpoint_id(binding.cdm)
    if discharge_anchor is not None:
        require(from_queue and same, "standard_queue_target_mismatch")

    def record(key, generation, reason, action, *, member=True, delivery=None, current=None):
        # 一份冻结成员只记一个去向。撤回等行操作单独统计。
        if reason == "usable" and action in REVIEW:
            reason = action
        if member:
            counts[reason] += 1
        if action and action != reason:
            counts[action] += 1
        if not member:
            counts["previous_owner_" + reason] += 1
        if details is not None:
            details[key] = {
                "generation": generation,
                "disposition": reason,
                "action": action,
                "member": member,
                "delivery": delivery,
                "lifecycle": current.action if current else "unconfirmed",
                "lifecycle_reasons": current.reasons if current else (),
            }

    ingest_locks, locks = case_snapshot_locks(
        contract, [("extract:" + contract.spec.name, False)], discharge_anchor
    )
    with ExitStack() as stack:
        iq = stack.enter_context(
            locked_snapshot(binding.ingest, "ingest", ingest_locks, readonly=True)
        )
        # 同库的写入及证据读取共用连接。跨库复验时正式证据连接严格只读。
        cq = stack.enter_context(
            locked_snapshot(
                target if same else binding.cdm,
                "cdm",
                locks if same else [(scope, True) for scope, _ in locks],
                readonly=not same,
            )
        )
        q = (
            cq
            if target is None or same
            else stack.enter_context(locked_snapshot(target, "cdm", locks, readonly=False))
        )
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        epoch = iq.fetchone()[0]
        spec = contract.spec
        cq.execute(
            "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required "
            "FROM sync_delivery.contract "
            "WHERE interface_name=%s",
            (spec.name,),
        )
        require(
            active_contract
            and active_contract[0] == epoch
            and not active_contract[3]
            and cq.fetchone() == active_contract,
            "standard_contract_inactive",
        )
        if discharge_anchor is not None:
            from medqc_ingest import discharge_roster

            discharge_roster.verify_anchor(iq, cq, case, discharge_anchor)
        else:
            verify_mr(cq, case)
        if from_queue:
            from medqc_ingest.daily_dual import bind_case

            require(same, "standard_queue_target_mismatch")
            bind_case(q, case, native, execute=True)
        bodies = windows = None
        if serial:
            evidence = _current_evidence(iq, contract, native, require_complete=True)
            live, bodies, windows = serial_inputs(evidence, contract)
        else:
            live = _current(iq, contract, native)
        revision_block, held_at_or_after = _revision_blocks(
            live, kind=kind, serial_bodies=bodies, windows=windows
        )

        with_time = _has_record_datetime(q, kind)
        owner_exists = _owner_exists(q, kind)
        require(target is None or owner_exists, "standard_owner_migration_required")
        evidence_owner = _owner_exists(cq, kind) if q is not cq else owner_exists
        planned_withdrawals = set()

        diagnostics = {}

        unsafe_families = {_family(doc) for doc, rev in live.items() if rev.action != "USABLE"}

        def sync(keys, key, generation, values, *, reason=None, frozen_reasons=None):
            # 只有本键合同明确批准的删除才能撤回，未知状态不等价于删除。
            if kind == KIND and values is None:
                rev = live.get(keys[3])
                reasons = rev.reasons if rev and rev.source_key == key else ()
                if frozen_reasons is not None:
                    reasons = tuple(frozen_reasons)
                if reason == "held" and reasons != ("IS_DELETED_APPROVED_HOLD",):
                    reason = "unverified_hold"
            preserve = (
                kind == KIND
                and reason
                in {"ambiguous_revision", "empty", "unverified_hold", "possible_duplicate"}
            ) or (reason == "ambiguous_revision" and _family(keys[3]) not in unsafe_families)
            diag = diagnostics.setdefault(key, {})
            observed = None
            if q is not cq:
                observed = _sync_row(
                    cq,
                    keys,
                    epoch,
                    key,
                    generation,
                    values,
                    write=False,
                    owner_exists=evidence_owner,
                    planned_withdrawals=planned_withdrawals,
                    kind=kind,
                    diagnostic=diag,
                    preserve_current=preserve,
                    serial_peers=live if serial else None,
                    verified_dates=serial,
                )
                if observed in REVIEW:
                    return observed
            action = _sync_row(
                q,
                keys,
                epoch,
                key,
                generation,
                values,
                write=target is not None,
                owner_exists=owner_exists,
                planned_withdrawals=planned_withdrawals,
                kind=kind,
                diagnostic=diag,
                preserve_current=preserve,
                serial_peers=live if serial else None,
                verified_dates=serial,
            )
            # 只读时只模拟已通过归属和行指纹检查的撤回。隔离目标仍检查实际标准行。
            if action == "would_withdraw" or (
                observed == "would_withdraw" and action in {"withdrawn", "absent"}
            ):
                planned_withdrawals.add(keys[3])
            return action

        owners = {}
        if owner_exists:
            q.execute(
                f"SELECT document_id,source_key_hash,generation FROM {owner_table} "
                "WHERE institute_id=%s AND patient_id=%s AND visit_id=%s "
                "AND source_epoch=%s AND row_stamp IS NOT NULL",
                (*case, epoch),
            )
            owners = {doc: (key, gen) for doc, key, gen in q.fetchall()}
        for doc, (key, generation) in owners.items():
            if doc in members or (expect and doc != expect[0]):
                continue
            current = live.get(doc)
            reason = revision_block(doc, current)
            if reason:
                observed_generation = current.generation if current else generation
                action = sync((*case, doc), key, observed_generation, None, reason=reason)
                record(key, observed_generation, reason, action, member=False, current=current)
            else:
                # 没收录在本次冻结成员中不构成删除证据。
                record(key, generation, "unconfirmed_presence", None, member=False, current=current)

        # 旧修订优先撤回。未获授权或未能撤回的同族标准行会阻断后续写入。
        ordered = sorted(members, key=lambda doc: revision_block(doc, live.get(doc)) is None)
        for doc in ordered:
            if expect and doc != expect[0]:
                continue
            entry, state, result = members[doc]
            current = live.get(doc)
            gap = None
            try:
                reason, values, pub = _member_values(
                    iq,
                    cq,
                    native,
                    contract,
                    entry,
                    state,
                    result,
                    current,
                    revision_block(doc, current),
                    with_time,
                    fill_available=from_queue,
                )
            except IngestError as error:
                # 可归于一份材料的证据缺口逐条待核。连接、权限和合同错误仍回滚整次住院。
                if expect or error.location not in MEMBER_EVIDENCE_ERRORS:
                    raise
                gap = error.location
                reason, values, pub = "unconfirmed", None, None
            key = entry["source_key"]
            generation = current.generation if current else None
            if expect and values:
                require((generation, pub["activation"]) == expect[1:], "standard_expected_version")
                body = values[body_column]
                matched = {
                    "generation": generation,
                    "activation": pub["activation"],
                    "target_has_record_datetime": with_time,
                    "length": len(body),
                    "sha256": sha256(body.encode()).hexdigest(),
                }
            keys = (*case, doc)
            if from_queue and state == "held":
                # 冻结 HOLD 可能未成为 ingest 当前代际。只撤回仍与捕获基线相符的自有行。
                still_current = current and (
                    current.pin == entry["pin"]
                    or entry.get("baseline") == [current.generation, current.pin]
                )
                owner = owners.get(doc)
                if current is None or still_current:
                    reason = "held"
                    action = (
                        sync(
                            keys,
                            key,
                            generation,
                            None,
                            reason=reason,
                            frozen_reasons=result.get("lifecycle") or (),
                        )
                        if still_current and owner and owner[0] == key
                        else None
                    )
                else:
                    reason, action = "unconfirmed", None
            elif reason == "unconfirmed":
                action = None
                owner = owners.get(doc)
                if owner and owner[0] == key and held_at_or_after(doc):
                    reason = "held"
                    action = sync(keys, key, generation, None, reason=reason)
                elif (
                    kind != KIND
                    and owner
                    and owner[0] == key
                    and generation is not None
                    and owner[1] < generation
                ):
                    # 已知有更新代际但尚未投递，只撤回由本入口拥有的旧代际。
                    action = sync(keys, key, owner[1], None)
            else:
                action = sync(keys, key, generation, values, reason=reason)
            delivery = state
            if state == "succeeded":
                delivery = (
                    "recovered"
                    if result.get("recovered")
                    else "published"
                    if result.get("written")
                    else "same_version"
                )
            record(key, generation, reason, action, delivery=delivery, current=current)
            if details is not None:
                details[key].update(
                    evidence_gap=gap,
                    conflict_reason=diagnostics.get(key, {}).get("reason"),
                    frozen_pin=entry["pin"],
                    published_generation=result.get("generation"),
                    activation=pub["activation"] if pub else None,
                    body_length=len(values[body_column]) if values else None,
                    body_sha256=sha256(values[body_column].encode()).hexdigest()
                    if values
                    else None,
                )
        require(not expect or matched is not None, "standard_expected_document")
    return counts, matched


def run(args, state, resolved, roster_hash, binding, target):
    cases = tuple(sorted(resolved.values()))
    subset = [
        (case, native)
        for case, native in sorted(resolved.items())
        if args.visit is None or case[2] == args.visit
    ]
    require(args.visit is None or len(subset) == 1, "standard_visit_not_unique")
    expect = None
    if any(
        v is not None
        for v in (args.expect_document, args.expect_generation, args.expect_activation)
    ):
        require(
            args.visit
            and args.expect_document
            and args.expect_generation
            and args.expect_activation,
            "standard_expected_inputs",
        )
        expect = (args.expect_document, args.expect_generation, args.expect_activation)
    active_contracts = {}
    fingerprint = _manifest(roster_hash, args.day, binding, active_contracts)
    active_contract = active_contracts[binding.contracts[KIND].spec.name]
    counts = Counter()
    matched = None
    with closing(sqlite3.connect(state.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        members = _members(db, cases, fingerprint)
        if args.visit is None:
            from medqc_ingest.surgery_standard_batch import reconcile_batch

            return reconcile_batch(
                state,
                db,
                fingerprint,
                binding,
                target,
                resolved,
                cases,
                members,
                active_contract,
                args.mode == "surgery-standard" and args.retry,
                serial=getattr(args, "isolated_surgery_serial", False),
            )
        for case, native in subset:
            _capture_complete(db, cases, native, members)
            totals, matched = reconcile_case(
                binding,
                target,
                case,
                native,
                members[native],
                active_contract=active_contract,
                expect=expect,
                serial=getattr(args, "isolated_surgery_serial", False),
            )
            counts.update(totals)
    print(
        json.dumps(
            {
                "mode": "isolated" if target else "preview",
                "visits": len(subset),
                "counts": dict(counts),
                "expected": matched,
            },
            sort_keys=True,
        )
    )
    if counts["retained"]:
        return 1
    return int(any(counts[k] or counts["previous_owner_" + k] for k in REVIEW))
