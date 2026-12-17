"""复用已核对的手术清单和投递证据，只插入正式标准表缺行。"""

import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import ExitStack, closing
from datetime import date
from hashlib import sha256

from medqc_ingest import clinical_roster as roster
from medqc_ingest import surgery_standard as std
from medqc_ingest import surgery_standard_single as single
from medqc_ingest.clinical_daily import require
from medqc_ingest.clinical_primary import digest
from medqc_ingest.daily_reconcile import _transaction
from medqc_ingest.domain import IngestError
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.surgery_standard_batch import _phase

PENDING_COUNT = 191
VISIT_COUNT = 651
FROZEN_COUNT = 202
DAY = date(2026, 11, 20)
FIELD_TYPES = {
    "dept_name": "character varying(100)",
    "surgery_name": "text",
    "surgeon": "character varying(100)",
    "anesthesia_method": "character varying(100)",
    "record_datetime": "timestamp without time zone",
}


def _private_input(path, error):
    require(
        path
        and path.is_file()
        and not path.is_symlink()
        and (os.name == "nt" or path.stat().st_mode & 0o077 == 0),
        error,
    )
    return path


def _readonly_sqlite(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _pending(path, expected):
    _private_input(path, "standard_pending_file")
    require(path.stat().st_size <= 1024 * 1024, "standard_pending_file")
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected, "standard_pending_hash")
    rows = json.loads(raw)
    require(isinstance(rows, list) and len(rows) == PENDING_COUNT, "standard_pending_count")
    keys = set()
    for row in rows:
        if isinstance(row, list) and len(row) == len(std.KEYS):
            row = dict(zip(std.KEYS, row, strict=True))
        require(isinstance(row, dict) and set(row) == set(std.KEYS), "standard_pending_keys")
        keys.add(roster._identity(row, std.KEYS))
    require(len(keys) == PENDING_COUNT, "standard_pending_duplicates")
    return sorted(keys)


def _baseline(path, fingerprint):
    _private_input(path, "standard_pending_baseline")
    with closing(_readonly_sqlite(path)) as db:
        db.execute("BEGIN")
        require(
            db.execute("SELECT fingerprint FROM manifest").fetchall() == [(fingerprint,)],
            "standard_pending_baseline_scope",
        )
        number = db.execute("SELECT max(id) FROM passes").fetchone()[0]
        rows = db.execute("SELECT state,result FROM units WHERE phase=?", (f"standard:{number}",))
        count = processed = 0
        approved = {}
        for state, raw in rows:
            count += 1
            require(state in ("succeeded", "review") and raw, "standard_pending_baseline_state")
            for key, item in json.loads(raw)["records"].items():
                if not item["member"]:
                    continue
                processed += 1
                if (item["disposition"], item["action"]) == ("usable", "would_insert"):
                    require(key not in approved, "standard_pending_baseline_duplicate")
                    approved[key] = item
        require(
            count == VISIT_COUNT and processed == FROZEN_COUNT and len(approved) == PENDING_COUNT,
            "standard_pending_baseline_count",
        )
    return approved


def _target_identity(settings):
    with closing(_transaction(settings, readonly=True)) as conn, conn.cursor() as q:
        q.execute("SELECT oid FROM pg_database WHERE datname=current_database()")
        identity = (*std._endpoint_id(settings), q.fetchone()[0])
        q.execute(
            "SELECT attname,format_type(atttypid,atttypmod) FROM pg_attribute "
            "WHERE attrelid=to_regclass('cdm.surgery_record') AND attnum>0 AND NOT attisdropped"
        )
        columns = dict(q.fetchall())
        require(all(columns.get(k) == v for k, v in FIELD_TYPES.items()), "standard_pending_schema")
        q.execute(
            "SELECT to_regclass(%s) IS NOT NULL,to_regclass(%s) IS NOT NULL,"
            "to_regclass('sync_delivery.receipt') IS NOT NULL",
            (std.OWNER, single.AUDIT),
        )
        require(q.fetchone() == (True, True, True), "standard_pending_audit_schema")
        return identity


def _bind_members(keys, grouped, resolved, approved):
    result = {}
    for row in keys:
        case, doc = row[:3], row[3]
        require(case in resolved, "standard_pending_case_scope")
        native = resolved[case]
        member = grouped[native].get(doc)
        require(member is not None, "standard_pending_frozen_member")
        entry, state, receipt = member
        key = entry["source_key"]
        pin = approved.get(key)
        require(
            pin
            and state == "succeeded"
            and receipt.get("readback") is True
            and receipt.get("generation") == pin["generation"] == pin["published_generation"]
            and entry["pin"] == pin["frozen_pin"]
            and isinstance(pin["activation"], int)
            and re.fullmatch("[0-9a-f]{64}", pin["body_sha256"] or ""),
            "standard_pending_unapproved_member",
        )
        result[key] = (row, native, member, pin)
    require(set(result) == set(approved), "standard_pending_member_set")
    return result


def _write_member(q, keys, pub, values, body_sha, approval, *, peers=None):
    # 缺行可插入；任何既有所有权或审计冲突都保留原状。
    row_key = digest(list(keys))
    fields = (pub["source_key_hash"], pub["source_epoch"], pub["generation"])
    q.execute(
        f"SELECT source_key_hash,source_epoch::text,generation,activation,body_sha256,"
        f"row_stamp,rollback_ref FROM {single.AUDIT} WHERE case_doc_hash=%s",
        (row_key,),
    )
    audit = q.fetchone()
    target = std._sync_row(
        q,
        keys,
        fields[1],
        fields[0],
        fields[2],
        values,
        write=False,
        insert_only=True,
        serial_peers=peers,
        verified_dates=peers is not None,
    )
    if target not in ("unchanged", "would_insert"):
        return target
    if target == "unchanged":
        owner = single._owner(q, keys, lock=False)
        return (
            target
            if (audit is None and peers is None)
            or audit
            == (
                *fields,
                pub["activation"],
                body_sha,
                owner[3],
                None,
            )
            else "conflict"
        )
    if audit is not None:
        return "conflict"
    if approval is None:
        return target
    result = std._sync_row(
        q,
        keys,
        fields[1],
        fields[0],
        fields[2],
        values,
        insert_only=True,
        serial_peers=peers,
        verified_dates=peers is not None,
    )
    require(result == "inserted", "standard_pending_concurrent_conflict")
    owner = single._owner(q, keys)
    require(owner and owner[:3] == fields and owner[3], "standard_pending_owner_readback")
    q.execute(
        f"INSERT INTO {single.AUDIT} "
        "(case_doc_hash,source_key_hash,source_epoch,generation,activation,body_sha256,"
        "row_stamp,insert_ref) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING row_stamp,insert_ref",
        (row_key, *fields, pub["activation"], body_sha, owner[3], approval),
    )
    require(q.fetchone() == (owner[3], approval), "standard_pending_audit_readback")
    return result


def _process(binding, destination, approved, member, approval):
    keys, native, (entry, state, receipt), pin = member
    contract = binding.contracts[std.KIND]
    locks = std.delivery_locks(contract)
    with ExitStack() as stack:
        iq = stack.enter_context(
            std.locked_snapshot(
                binding.ingest,
                "ingest",
                [("extract:" + contract.spec.name, False)],
                readonly=True,
            )
        )
        cq = stack.enter_context(
            std.locked_snapshot(
                binding.cdm,
                "cdm",
                locks,
                readonly=destination is not binding.cdm or approval is None,
            )
        )
        cq.execute(
            "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required "
            "FROM sync_delivery.contract WHERE interface_name=%s",
            (contract.spec.name,),
        )
        require(cq.fetchone() == approved, "standard_contract_inactive")
        cq.execute(
            "SELECT 1 FROM cdm.mr WHERE institute_id=%s AND patient_id=%s AND visit_id=%s", keys[:3]
        )
        require(cq.fetchall() == [(1,)], "standard_business_case_missing")
        live = std._current(iq, contract, native)
        current = live.get(keys[3])
        blocked, _ = std._revision_blocks(live, kind=std.KIND)
        reason, values, pub = std._member_values(
            iq,
            cq,
            native,
            contract,
            entry,
            state,
            receipt,
            current,
            blocked(keys[3], current),
            True,
            enriched=True,
        )
        if reason != "usable":
            return "review", {"action": reason}
        body = values["surgery_process"]
        body_sha = sha256(body.encode()).hexdigest()
        if (pub["source_epoch"], pub["mapping_hash"], pub["activation"]) != approved[:3] or (
            pub["generation"],
            pub["activation"],
            body_sha,
            len(body),
        ) != (pin["generation"], pin["activation"], pin["body_sha256"], pin["body_length"]):
            return "review", {"action": "frozen_version_changed"}
        if any(len(values[field]) > 100 for field in ("dept_name", "surgeon", "anesthesia_method")):
            return "review", {"action": "target_field_too_long"}
        if destination is not binding.cdm:
            evidence = _write_member(cq, keys, pub, values, body_sha, None)
            if evidence not in ("unchanged", "would_insert"):
                return "review", {"action": evidence}
            q = stack.enter_context(std.locked_snapshot(destination, "cdm", locks, readonly=False))
        else:
            q = cq
        action = _write_member(q, keys, pub, values, body_sha, approval)
        result = {
            "action": action,
            "generation": pub["generation"],
            "activation": pub["activation"],
            "body_length": len(body),
            "body_sha256": body_sha,
        }
        return (
            "succeeded" if action in ("inserted", "unchanged", "would_insert") else "review"
        ), result


def _run_ledger(path, scope, members, retry, worker):
    require(not retry or path.is_file(), "standard_no_previous_pass")
    with closing(roster.open_run(path)) as db:
        with db:
            db.execute("INSERT OR IGNORE INTO manifest VALUES(?)", (scope,))
            require(
                db.execute("SELECT fingerprint FROM manifest").fetchall() == [(scope,)],
                "standard_pending_checkpoint_scope",
            )
        phase = _phase(db, members, retry)
        stored = {
            key for (key,) in db.execute("SELECT unit_key FROM units WHERE phase=?", (phase,))
        }
        require(stored == set(members), "standard_pending_checkpoint_members")
        roster.run_units(db, phase, retry=retry, worker=worker)
        counts = roster.count_states(db, phase)
        actions, errors = Counter(), Counter()
        for (raw,) in db.execute(
            "SELECT result FROM units WHERE phase=? AND result IS NOT NULL "
            "AND state IN ('succeeded','review','failed')",
            (phase,),
        ):
            result = json.loads(raw)
            if "action" in result:
                actions[result["action"]] += 1
            elif "reason" in result:
                errors[result["reason"]] += 1
        print(
            json.dumps(
                {
                    "ledger": path.name,
                    "pass": phase,
                    "states": counts,
                    "actions": actions,
                    "errors": errors,
                },
                sort_keys=True,
            )
        )
        return int(counts.get("succeeded") != len(members))


def _require_preview(path, scope, members):
    _private_input(path, "standard_pending_preview_required")
    with closing(_readonly_sqlite(path)) as db:
        require(
            db.execute("SELECT fingerprint FROM manifest").fetchall() == [(scope,)],
            "standard_pending_preview_scope",
        )
        number = db.execute("SELECT max(id) FROM passes").fetchone()[0]
        rows = db.execute("SELECT unit_key,state FROM units WHERE phase=?", (f"standard:{number}",))
        require(
            dict(rows) == dict.fromkeys(members, "succeeded"), "standard_pending_preview_incomplete"
        )


def run(args):
    require(
        args.day == DAY
        and args.baseline_ledger
        and args.pending
        and args.pending_sha256
        and args.bindings
        and args.state_dir
        and args.state_dir.is_dir()
        and not args.state_dir.is_symlink()
        and not (
            args.visit
            or args.expect_document
            or args.expect_generation
            or args.expect_activation
            or args.enrich_existing
            or args.production_action
            or args.policy
            or args.policy_sha256
        )
        and (not args.isolated_cdm or args.execute),
        "standard_pending_inputs",
    )
    formal = args.execute and args.isolated_cdm is None
    require(
        bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", args.approval_ref or ""))
        if formal
        else args.approval_ref is None,
        "standard_pending_authorization",
    )
    resolved, roster_hash = roster.load_roster_bindings(args.roster, args.case_bindings)
    require(len(resolved) == VISIT_COUNT, "standard_pending_visit_count")
    keys = _pending(args.pending, args.pending_sha256)
    original = _private_input(args.state_dir / "run.sqlite3", "standard_pending_original_ledger")
    binding = roster.load_binding(
        json.loads(args.bindings.read_bytes())["profiles"]["clinical_primary_pilot"]
    )
    single._endpoint(binding.ingest, "ingest")
    single._endpoint(binding.cdm, "cdm")
    destination = binding.cdm
    approval = args.approval_ref
    if args.isolated_cdm:
        destination = roster._isolated_target(args.isolated_cdm)
        require_isolated_target(destination, "cdm")
        require(
            std._endpoint_id(destination) != std._endpoint_id(binding.cdm),
            "standard_pending_isolated_scope",
        )
        approval = "isolated-pending-batch"
    with closing(roster._private_db(args.state_dir / "run.lock.sqlite3", timeout=0)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        contracts = {}
        fingerprint = roster._manifest(roster_hash, args.day, binding, contracts)
        contract = contracts[binding.contracts[std.KIND].spec.name]
        identity = _target_identity(binding.cdm)
        baseline = _baseline(args.baseline_ledger, digest([fingerprint, "preview", *identity]))
        cases = tuple(sorted(resolved.values()))
        with closing(_readonly_sqlite(original)) as source_db:
            source_db.execute("BEGIN")
            grouped = std._members(source_db, cases, fingerprint)
            members = _bind_members(keys, grouped, resolved, baseline)
            for native in {m[1] for m in members.values()}:
                std._capture_complete(source_db, cases, native, grouped)

        scope = digest([fingerprint, args.pending_sha256, identity, sorted(baseline.items())])
        preview = args.state_dir / f"surgery-pending-preview-{scope}.sqlite3"
        if formal:
            _require_preview(preview, scope, members)
        path = preview
        if args.execute:
            mode = "formal" if formal else "isolated"
            scope = digest([scope, mode, _target_identity(destination), approval])
            path = args.state_dir / f"surgery-pending-{mode}-{scope}.sqlite3"

        def worker(key, _payload):
            try:
                return _process(binding, destination, contract, members[key], approval)
            except IngestError as error:
                if error.location in std.MEMBER_EVIDENCE_ERRORS | {
                    "standard_enrichment_source_empty",
                    "standard_enrichment_record_time_missing",
                    "standard_time_offset_missing",
                    "standard_idempotent_readback",
                }:
                    return "review", {"action": error.location}
                raise
            except Exception as error:
                code = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
                if isinstance(code, str) and re.fullmatch(r"[A-Z0-9]{5}", code):
                    return "failed", {"reason": "standard_sqlstate_" + code}
                raise

        return _run_ledger(path, scope, members, args.retry, worker)
