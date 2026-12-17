"""从原账本复用 Clinical 日常病程，正式 CDM 只读，隔离 CDM 仅插入缺行。"""

import json
import re
from collections import Counter
from contextlib import closing, nullcontext
from datetime import date
from hashlib import sha256

from medqc_ingest import clinical_roster as roster
from medqc_ingest import surgery_standard as std
from medqc_ingest import surgery_standard_single as single
from medqc_ingest.clinical_daily import require
from medqc_ingest.clinical_primary import digest
from medqc_ingest.domain import IngestError, denormalize
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.surgery_standard_pending import (
    _private_input,
    _readonly_sqlite,
    _require_preview,
    _run_ledger,
)

KIND = "daily_course_record"
TARGET = "cdm." + KIND
OWNER = "sync_material.clinical_standard_daily_ownership"
DAY = date(2026, 11, 20)
VISIT_COUNT = 651
MISSING_VISIT_COUNT = 94
RECON_COUNTS = {"consistent": 683, "missing": 200, "conflict": 40}
SUBSET_COUNTS = {"would_insert": 19, "ambiguous_revision": 172, "held": 9}
HOLD_EXCLUSIONS_HASH = "f24936844d8f5cc1340eb2371ea597e73f20efdd6f8dc13929a8a02a73b8e360"
HELD_COUNT = 54
TEXT_FIELDS = (
    "document_title",
    "submitter",
    "submitter_id",
    "last_modifier",
    "last_modifier_id",
    "physician_sign",
)
LOCAL_TIMES = {
    "record_datetime": "record_time",
    "submit_datetime": "submit_time",
    "last_modified_datetime": "last_modified_time",
    "update_time": "update_time",
}
FIELDS = ("record_content", *TEXT_FIELDS, *LOCAL_TIMES, "physician_sign_datetime")


def _recon(path, expected):
    _private_input(path, "daily_pending_recon_file")
    require(path.stat().st_size <= 2 * 1024 * 1024, "daily_pending_recon_file")
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected, "daily_pending_recon_hash")
    rows = json.loads(raw)
    require(isinstance(rows, list), "daily_pending_recon_format")
    items = {}
    for row in rows:
        require(
            isinstance(row, dict)
            and set(row) == {*std.KEYS, "disposition", "generation", "frozen_pin"}
            and isinstance(row["disposition"], str)
            and row["disposition"] in RECON_COUNTS
            and type(row["generation"]) is int
            and row["generation"] > 0
            and isinstance(row["frozen_pin"], str)
            and re.fullmatch("[0-9a-f]{64}", row["frozen_pin"]),
            "daily_pending_recon_format",
        )
        key = roster._identity(row, std.KEYS)
        require(key not in items, "daily_pending_recon_duplicate")
        items[key] = (row["disposition"], row["generation"], row["frozen_pin"])
    require(
        Counter(item[0] for item in items.values()) == RECON_COUNTS
        and len({k[:3] for k, v in items.items() if v[0] == "missing"}) == MISSING_VISIT_COUNT,
        "daily_pending_recon_count",
    )
    return items


def _bind_members(db, cases, resolved, grouped, items):
    states = Counter(status for group in grouped.values() for _, status, _ in group.values())
    require(
        states == {"succeeded": len(items), "held": HELD_COUNT},
        "daily_pending_original_count",
    )
    members = {}
    for keys, (disposition, generation, pin) in items.items():
        native = resolved.get(keys[:3])
        member = grouped.get(native, {}).get(keys[3])
        require(member is not None, "daily_pending_recon_member")
        entry, status, receipt = member
        require(
            status == "succeeded"
            and receipt.get("readback") is True
            and receipt.get("generation") == generation
            and entry["pin"] == pin,
            "daily_pending_recon_member",
        )
        if disposition == "missing":
            members[entry["source_key"]] = (keys, native, member)
    for native in sorted({m[1] for m in members.values()}):
        std._capture_complete(db, cases, native, grouped, kind=KIND)
    return members


def _target_identity(target, *, execute=False):
    with std.locked_snapshot(target, "cdm", (), readonly=True) as q:
        q.execute("SELECT oid FROM pg_database WHERE datname=current_database()")
        identity = (*std._endpoint_id(target), q.fetchone()[0])
        q.execute(
            "SELECT attname,typname FROM pg_attribute JOIN pg_type ON atttypid=pg_type.oid "
            "WHERE attrelid=to_regclass(%s) AND attnum>0 AND NOT attisdropped",
            (TARGET,),
        )
        columns = dict(q.fetchall())
        require(
            all(
                columns.get(f) in {"text", "varchar"}
                for f in (*std.KEYS, "record_content", *TEXT_FIELDS)
            )
            and all(columns.get(f) == "timestamp" for f in LOCAL_TIMES)
            and columns.get("physician_sign_datetime") == "timestamptz",
            "daily_pending_target_schema",
        )
        q.execute(
            "SELECT array_agg(attname::text ORDER BY n) FROM pg_constraint "
            "CROSS JOIN LATERAL unnest(conkey) WITH ORDINALITY k(a,n) "
            "JOIN pg_attribute ON attrelid=conrelid AND attnum=a "
            "WHERE contype='p' AND conrelid=to_regclass(%s)",
            (TARGET,),
        )
        (key_columns,) = q.fetchone()
        require(key_columns and set(key_columns) == set(std.KEYS), "daily_pending_target_key")
        q.execute("SELECT to_regclass(%s) IS NOT NULL", (OWNER,))
        has_owner = q.fetchone()[0]
        require(has_owner or not execute, "daily_pending_ownership_missing")
        return identity


def _approved_preview(path, scope, members, expected_sha, *, select="would_insert"):
    _private_input(path, "daily_pending_preview_required")
    require(sha256(path.read_bytes()).hexdigest() == expected_sha, "daily_pending_preview_hash")
    approved = {}
    actions = Counter()
    with closing(_readonly_sqlite(path)) as db:
        db.execute("BEGIN")
        require(
            db.execute("PRAGMA journal_mode").fetchone() != ("wal",),
            "daily_pending_preview_not_sealed",
        )
        require(
            db.execute("SELECT fingerprint FROM manifest").fetchall() == [(scope,)],
            "daily_pending_preview_scope",
        )
        rows = db.execute(
            "SELECT unit_key,state,result FROM units "
            "WHERE phase='standard:' || (SELECT max(id) FROM passes)"
        ).fetchall()
        require({row[0] for row in rows} == set(members), "daily_pending_preview_members")
        for key, state, raw in rows:
            result = json.loads(raw or "{}")
            action = result.get("action")
            require(
                (state, action)
                in {
                    ("succeeded", "would_insert"),
                    ("review", "ambiguous_revision"),
                    ("review", "held"),
                },
                "daily_pending_preview_state",
            )
            actions[action] += 1
            if action == "would_insert":
                generation = members[key][2][2]["generation"]
                require(
                    result.get("generation") == generation
                    and type(result.get("activation")) is int
                    and result["activation"] > 0
                    and type(result.get("body_length")) is int
                    and result["body_length"] > 0
                    and isinstance(result.get("body_sha256"), str)
                    and re.fullmatch("[0-9a-f]{64}", result["body_sha256"]),
                    "daily_pending_preview_proof",
                )
            if action == select:
                approved[key] = {
                    field: value for field, value in result.items() if field != "action"
                }
        require(sha256(path.read_bytes()).hexdigest() == expected_sha, "daily_pending_preview_hash")
    require(actions == SUBSET_COUNTS, "daily_pending_preview_counts")
    return approved


def _confirmed_hold_exclusions(path):
    _private_input(path, "daily_confirmed_hold_exclusions")
    require(path.stat().st_size <= 1024, "daily_confirmed_hold_exclusions")
    visits = json.loads(path.read_bytes())
    require(
        isinstance(visits, list)
        and all(isinstance(visit, str) and visit for visit in visits)
        and (not visits or digest(sorted(visits)) == HOLD_EXCLUSIONS_HASH),
        "daily_confirmed_hold_exclusions",
    )
    return frozenset(visits)


def _confirmed_hold_members(members, held, excluded_visits):
    held_members = {key: members[key] for key in held}
    held_visits = {member[0][2] for member in held_members.values()}
    require(excluded_visits <= held_visits, "daily_confirmed_hold_scope")
    selected = {
        key: member for key, member in held_members.items() if member[0][2] not in excluded_visits
    }
    require(selected, "daily_confirmed_hold_scope")
    return selected


def _values(material):
    fields = material["native_fields"]
    require(
        material["body"] == fields["record_content"],
        "daily_pending_body_projection_mismatch",
    )
    return (
        material["body"],
        *(fields[f] for f in TEXT_FIELDS),
        *(
            std._timestamp(denormalize(fields[source]), local=True)
            for source in LOCAL_TIMES.values()
        ),
        std._timestamp(denormalize(fields["physician_sign_time"])),
    )


def _standard_row(q, keys):
    q.execute(
        f"SELECT {','.join(FIELDS)},{std.STAMP} FROM {TARGET} s WHERE {std.WHERE_KEY}",
        keys,
    )
    return q.fetchone()


def _standard_state(q, keys, values, publication, body_sha, *, execute=False):
    row = _standard_row(q, keys)
    q.execute("SELECT to_regclass(%s) IS NOT NULL", (OWNER,))
    owner = None
    provenance = (
        publication["source_epoch"],
        publication["source_key_hash"],
        publication["generation"],
        publication["activation"],
        body_sha,
    )
    if q.fetchone()[0]:
        q.execute(
            "SELECT source_epoch::text,source_key_hash,generation,activation,body_sha256,row_stamp "
            f"FROM {OWNER} WHERE {std.WHERE_KEY}",
            keys,
        )
        owner = q.fetchone()
    if row is not None:
        return (
            "unchanged"
            if row[:-1] == values and owner == (*provenance, row[-1])
            else "target_conflict"
        )
    if owner is not None:
        return "ownership_conflict"
    q.execute(
        "SELECT 1 FROM sync_delivery.receipt "
        "WHERE interface_name=%s AND target_key_hash=%s LIMIT 1",
        ("web." + KIND, digest(dict(zip(std.KEYS, keys, strict=True)))),
    )
    if q.fetchone() is not None:
        return "cache_receipt_conflict"
    if not execute:
        return "would_insert"
    columns = (*std.KEYS, *FIELDS)
    placeholders = ",".join(["%s"] * len(columns))
    q.execute(
        f"INSERT INTO {TARGET} ({','.join(columns)}) VALUES({placeholders})", (*keys, *values)
    )
    row = _standard_row(q, keys)
    require(row and row[:-1] == values, "daily_pending_row_readback")
    q.execute(
        f"INSERT INTO {OWNER} ({','.join(std.KEYS)},source_epoch,source_key_hash,generation,"
        "activation,body_sha256,row_stamp) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING row_stamp",
        (*keys, *provenance, row[-1]),
    )
    require(q.fetchone() == (row[-1],), "daily_pending_owner_readback")
    return "inserted"


def _case_ready(cq, keys, contract, expected_contract):
    cq.execute(
        "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required "
        "FROM sync_delivery.contract WHERE interface_name=%s",
        (contract.spec.name,),
    )
    require(cq.fetchone() == expected_contract, "daily_pending_contract_inactive")
    cq.execute(
        "SELECT 1 FROM cdm.mr WHERE institute_id=%s AND patient_id=%s AND visit_id=%s", keys[:3]
    )
    require(cq.fetchall() == [(1,)], "daily_pending_case_missing")


def _frozen_values(iq, cq, member, contract, current, blocked):
    _, native, (entry, state, receipt) = member
    reason, material, pub = std._member_material(
        iq, cq, native, contract, entry, state, receipt, current, blocked
    )
    if reason != "usable":
        return reason, None, None, None
    values = _values(material)
    proof = {
        "generation": pub["generation"],
        "activation": pub["activation"],
        "body_length": len(values[0]),
        "body_sha256": sha256(values[0].encode("utf8")).hexdigest(),
    }
    return reason, values, pub, proof


def _verified_values(iq, cq, member, contract, live, preview_proof):
    doc = member[0][3]
    current = live.get(doc)
    blocked, _ = std._revision_blocks(live, kind="daily_course_record")
    reason, values, pub, proof = _frozen_values(
        iq, cq, member, contract, current, blocked(doc, current)
    )
    if reason == "usable" and preview_proof is not None and proof != preview_proof:
        return "preview_proof_changed", None, None, None
    return reason, values, pub, proof


def _process(binding, target, member, expected_contract, preview_proof=None):
    keys, native, _ = member
    contract = binding.contracts[KIND]
    locks = std.delivery_locks(contract)
    with (
        std.locked_snapshot(
            binding.ingest, "ingest", [("extract:" + contract.spec.name, False)], readonly=True
        ) as iq,
        std.locked_snapshot(binding.cdm, "cdm", locks, readonly=True) as cq,
    ):
        _case_ready(cq, keys, contract, expected_contract)
        live = std._current(iq, contract, native)
        reason, values, pub, proof = _verified_values(iq, cq, member, contract, live, preview_proof)
        if reason != "usable":
            return "review", {"action": reason}
        body_sha = proof["body_sha256"]
        action = _standard_state(cq, keys, values, pub, body_sha)
        if target is not None and action in ("would_insert", "unchanged"):
            with std.locked_snapshot(target, "cdm", locks, readonly=False) as q:
                action = _standard_state(q, keys, values, pub, body_sha, execute=True)
        return (
            "succeeded" if action in ("inserted", "unchanged", "would_insert") else "review",
            {"action": action, **proof},
        )


def _full_id_acceptance(
    binding, target, member, expected_contract, frozen, *, confirmed_hold=False
):
    from medqc_ingest import daily_dedup_preview as dedup

    keys, native, _ = member
    with dedup._case_snapshot(binding, expected_contract, keys, native, frozen) as evidence:
        iq, cq, contract, live, clinical = evidence
        reason, values, pub, proof = _full_id_values(
            iq, cq, member, contract, live, confirmed_hold=confirmed_hold
        )
        if reason != "usable":
            return "review", {"action": reason}
        body_sha = proof["body_sha256"]
        state = _standard_state(cq, keys, values, pub, body_sha)
        if target is None and state == "unchanged":
            return "succeeded", {"action": state, **proof}
        source_rows = dedup._target_case(cq, keys[:3])
        decision = dedup.compare_case(clinical, source_rows.values())[keys[3]]
        if decision.action != "would_insert":
            return "review", {"action": "cdm_" + decision.reason, **proof}
        if state != "would_insert":
            return "review", {"action": "cdm_" + state, **proof}
        if target is None:
            return "succeeded", {"action": "would_insert", **proof}

        # 保持正式只读快照和发布锁，隔离侧在同一事务内查重、写入和读回。
        with std.locked_snapshot(target, "cdm", std.delivery_locks(contract), readonly=False) as q:
            state = _standard_state(q, keys, values, pub, body_sha)
            if state == "unchanged":
                return "succeeded", {"action": state, **proof}
            if state != "would_insert":
                return "review", {"action": "isolated_" + state, **proof}
            isolated_rows = dedup._target_case(q, keys[:3])
            decision = dedup.compare_case(clinical, isolated_rows.values())[keys[3]]
            if decision.action != "would_insert":
                return "review", {"action": "isolated_" + decision.reason, **proof}
            state = _standard_state(q, keys, values, pub, body_sha, execute=True)
            require(state == "inserted", "daily_full_id_insert_conflict")
        return "succeeded", {"action": state, **proof}


def _full_id_values(iq, q, member, contract, live, *, confirmed_hold):
    from medqc_ingest import daily_dedup_preview as dedup

    if not confirmed_hold:
        return dedup._review_values(iq, q, member, contract, live)
    current = live.get(member[0][3])
    if current is None:
        return "current_version_unconfirmed", None, None, None
    if current.action != "USABLE":
        return "self_lifecycle_hold", None, None, None
    return _frozen_values(iq, q, member, contract, current, None)


def run(args):
    dedup = args.mode == "daily-dedup-preview"
    full_id = args.daily_full_id_acceptance
    confirmed_hold = args.daily_confirmed_hold_acceptance is not None
    finalize = args.daily_finalize is not None
    require(
        (
            finalize
            and args.daily_finalize_sha256
            and not (dedup or full_id or confirmed_hold or args.retry)
        )
        or (not finalize and args.daily_finalize_sha256 is None),
        "daily_finalize_scope",
    )
    require(
        not (full_id or confirmed_hold)
        or (
            not dedup
            and not (full_id and confirmed_hold)
            and not args.daily_revision_review
            and re.fullmatch("[0-9a-f]{64}", args.daily_preview_sha256 or "")
        ),
        "daily_full_id_isolated_only",
    )
    require(dedup or not args.daily_revision_review, "daily_dedup_readonly_only")
    if dedup:
        require(
            not any(
                (
                    args.execute,
                    args.isolated_cdm,
                    args.approval_ref,
                    args.production_action,
                    args.retry,
                )
            )
            and re.fullmatch("[0-9a-f]{64}", args.daily_preview_sha256 or ""),
            "daily_dedup_readonly_only",
        )
    elif finalize:
        require(
            args.execute
            and args.isolated_cdm is None
            and args.production_action is None
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", args.approval_ref or "")
            and re.fullmatch("[0-9a-f]{64}", args.daily_preview_sha256 or "")
            and all(re.fullmatch("[0-9a-f]{64}", h) for h in args.daily_finalize_sha256),
            "daily_finalize_approval",
        )
    else:
        require(
            args.execute == (args.isolated_cdm is not None)
            and not args.approval_ref
            and not args.production_action
            and (
                args.daily_preview_sha256 is None
                or (
                    (args.execute or full_id or confirmed_hold)
                    and re.fullmatch("[0-9a-f]{64}", args.daily_preview_sha256)
                )
            ),
            "daily_pending_isolated_only",
        )
    require(
        args.day == DAY
        and args.daily_recon
        and args.daily_recon_sha256
        and args.bindings
        and args.state_dir
        and args.state_dir.is_dir()
        and not args.state_dir.is_symlink()
        and not any(
            (
                args.visit,
                args.expect_document,
                args.expect_generation,
                args.expect_activation,
                args.enrich_existing,
                args.policy,
                args.policy_sha256,
                args.baseline_ledger,
                args.pending,
                args.pending_sha256,
            )
        ),
        "daily_pending_inputs",
    )
    resolved, roster_hash = roster.load_roster_bindings(args.roster, args.case_bindings)
    require(len(resolved) == VISIT_COUNT, "daily_pending_visit_count")
    items = _recon(args.daily_recon, args.daily_recon_sha256)
    original = _private_input(args.state_dir / "run.sqlite3", "daily_pending_original_ledger")
    binding = roster.load_binding(
        json.loads(args.bindings.read_bytes())["profiles"]["clinical_primary_pilot"]
    )
    single._endpoint(binding.ingest, "ingest")
    single._endpoint(binding.cdm, "cdm")
    target = None
    if args.execute and not finalize:
        target = roster._isolated_target(
            _private_input(args.isolated_cdm, "daily_pending_isolated_file")
        )
        require_isolated_target(target, "cdm")
        require(
            std._endpoint_id(target) != std._endpoint_id(binding.cdm), "daily_pending_isolated_only"
        )
    run_lock = (
        nullcontext()
        if dedup
        else closing(roster._private_db(args.state_dir / "run.lock.sqlite3", timeout=0))
    )
    with run_lock as lock:
        if lock is not None:
            lock.execute("BEGIN IMMEDIATE")
        active = {}
        fingerprint = roster._manifest(roster_hash, args.day, binding, active)
        contract = active[binding.contracts[KIND].spec.name]
        cases = tuple(sorted(resolved.values()))
        with closing(_readonly_sqlite(original)) as db:
            db.execute("BEGIN")
            grouped = std._members(db, cases, fingerprint, kind=KIND)
            members = _bind_members(db, cases, resolved, grouped, items)
        scope = digest(
            [
                "daily-pending-v1",
                fingerprint,
                args.daily_recon_sha256,
                _target_identity(binding.cdm),
            ]
        )
        path = args.state_dir / f"daily-pending-preview-{scope}.sqlite3"
        if finalize:
            from medqc_ingest import daily_standard_finalize

            return daily_standard_finalize.run(args, binding, path, scope, members, grouped)
        if dedup:
            from medqc_ingest import daily_dedup_preview

            selected_action = "ambiguous_revision" if args.daily_revision_review else "would_insert"
            approved = _approved_preview(
                path, scope, members, args.daily_preview_sha256, select=selected_action
            )
            return daily_dedup_preview.run(
                args, binding, contract, grouped, {key: members[key] for key in approved}, approved
            )
        approved = {}
        if target is not None or full_id or confirmed_hold:
            if args.daily_preview_sha256:
                select = (
                    "held"
                    if confirmed_hold
                    else "ambiguous_revision"
                    if full_id
                    else "would_insert"
                )
                approved = _approved_preview(
                    path, scope, members, args.daily_preview_sha256, select=select
                )
                if confirmed_hold:
                    excluded_visits = _confirmed_hold_exclusions(
                        args.daily_confirmed_hold_acceptance
                    )
                    members = _confirmed_hold_members(members, approved, excluded_visits)
                    mode = "isolated-confirmed-hold"
                    if not excluded_visits:
                        # 扩围后使用新的账本，保留原 5 份验收的检查点。
                        scope = digest([scope, sorted(members)])
                else:
                    members = {key: members[key] for key in approved}
                    mode = "isolated-full-id" if full_id else "isolated-approved"
                scope = digest([scope, args.daily_preview_sha256])
            else:
                _require_preview(path, scope, members)
                mode = "isolated"
            if target is None:
                mode = mode.replace("isolated-", "formal-preview-", 1)
                scope = digest([scope, mode])
            else:
                scope = digest([scope, mode, _target_identity(target, execute=True)])
            path = args.state_dir / f"daily-pending-{mode}-{scope}.sqlite3"

        def worker(key, _payload):
            try:
                if full_id or confirmed_hold:
                    member = members[key]
                    return _full_id_acceptance(
                        binding,
                        target,
                        member,
                        contract,
                        grouped[member[1]],
                        confirmed_hold=confirmed_hold,
                    )
                return _process(binding, target, members[key], contract, approved.get(key))
            except IngestError as error:
                if error.location in std.MEMBER_EVIDENCE_ERRORS:
                    return "review", {"action": error.location}
                raise
            except Exception as error:
                code = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
                if isinstance(code, str) and re.fullmatch("[A-Z0-9]{5}", code):
                    return "failed", {"reason": "daily_pending_sqlstate_" + code}
                raise

        return _run_ledger(path, scope, members, args.retry, worker)
