"""复用已保存的履历和回执，补写锁定的术前、术后标准表缺行。"""

import argparse
import json
import re
from collections import Counter
from contextlib import ExitStack, closing
from hashlib import sha256
from pathlib import Path

from medqc_ingest import clinical_roster as roster
from medqc_ingest import daily_dedup_preview as dedup
from medqc_ingest import daily_dual as dual
from medqc_ingest import daily_standard_pending as daily
from medqc_ingest import periop_cache_guard as reverse
from medqc_ingest import surgery_standard as std
from medqc_ingest import surgery_standard_single as single
from medqc_ingest.clinical_daily import require
from medqc_ingest.domain import IngestError, canonical_json, denormalize
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.surgery_standard_pending import _private_input, _readonly_sqlite

COUNTS = {"presurg_summary": 192, "postsurg_firstcourse_record": 1}
PARTIAL_COUNTS = {"presurg_summary": 180, "postsurg_firstcourse_record": 1}
AUDIT = "sync_material.clinical_periop_pending_audit"
HEX = re.compile("[0-9a-f]{64}")


def _read_json(path, digest):
    _private_input(path, "periop_pending_input")
    require(path.stat().st_size <= 2 * 1024 * 1024, "periop_pending_input_size")
    raw = path.read_bytes()
    require(HEX.fullmatch(digest or "") and sha256(raw).hexdigest() == digest, "periop_pending_sha")
    return json.loads(raw)


def _members(path, digest):
    data = _read_json(path, digest)
    require(isinstance(data, list) and len(data) == sum(COUNTS.values()), "periop_pending_count")
    members = {}
    for row in data:
        require(
            isinstance(row, dict)
            and set(row) == {"kind", *std.KEYS, "generation", "pin", "activation", "body_sha256"}
            and isinstance(row["kind"], str)
            and row["kind"] in COUNTS
            and all(
                type(row[name]) is int and row[name] > 0 for name in ("generation", "activation")
            )
            and all(
                isinstance(row[name], str) and HEX.fullmatch(row[name])
                for name in ("pin", "body_sha256")
            ),
            "periop_pending_member",
        )
        identity = (row["kind"], *roster._identity(row, std.KEYS))
        require(identity not in members, "periop_pending_duplicate")
        members[identity] = row
    require(Counter(key[0] for key in members) == COUNTS, "periop_pending_kinds")
    return members


def _original(args, binding, members):
    resolved, scope = roster.load_roster_bindings(args.roster, args.case_bindings)
    require(len(resolved) == daily.VISIT_COUNT, "periop_pending_roster_count")
    active = {}
    fingerprint = roster._manifest(scope, daily.DAY, binding, active)
    cases = tuple(sorted(resolved.values()))
    source_path = _private_input(args.state_dir / "run.sqlite3", "periop_pending_source_ledger")
    originals = {}
    with closing(_readonly_sqlite(source_path)) as db:
        db.execute("BEGIN")
        for kind in COUNTS:
            grouped = std._members(db, cases, fingerprint, kind=kind)
            for identity, row in members.items():
                if identity[0] != kind:
                    continue
                native = resolved.get(identity[1:4])
                frozen = grouped.get(native, {}).get(identity[4])
                require(frozen is not None, "periop_pending_frozen_missing")
                entry, state, result = frozen
                require(
                    state == "succeeded"
                    and result.get("readback") is True
                    and result.get("generation") == row["generation"]
                    and entry["pin"] == row["pin"],
                    "periop_pending_frozen_mismatch",
                )
                std._capture_complete(db, cases, native, grouped, kind=kind)
                originals[identity] = (native, frozen)
    return active, originals


def _read_target_notes(q, kind, case, with_time):
    time_column = "record_datetime" if with_time else "NULL"
    q.execute(
        f"SELECT document_id,record_content,{time_column} FROM cdm.{kind} "
        "WHERE institute_id=%s AND patient_id=%s AND visit_id=%s LIMIT 20001",
        case,
    )
    rows = q.fetchall()
    require(len(rows) <= 20000, "periop_pending_case_budget")
    return [dedup.Note(*row) for row in rows]


def _material(iq, q, contract, active, keys, row, native, frozen):
    daily._case_ready(q, keys, contract, active)
    dual.bind_case(q, keys[:3], native, execute=False)
    evidence = std._current_evidence(iq, contract, native, require_complete=True)
    live = {doc: rev for doc, (rev, _) in evidence.items()}
    current = live.get(keys[3])
    blocked, _ = std._revision_blocks(live, kind=contract.table)
    reason, material, pub = std._member_material(
        iq, q, native, contract, *frozen, current, blocked(keys[3], current)
    )
    if reason != "usable":
        return reason, None, None, ()
    signature_column = "recorder_sign" if contract.table == "presurg_summary" else "physician_sign"
    clinical = []
    for document, (rev, payload) in evidence.items():
        if rev.action == "USABLE":
            fields = dict(zip(payload["columns"], payload["values"], strict=True))
            clinical.append(
                dedup.Note(
                    document,
                    denormalize(fields["record_content"]),
                    dedup._record_time(fields["record_time"]),
                    denormalize(fields.get(signature_column)),
                )
            )
    if (pub["generation"], pub["activation"], pub["row_hash"]) != (
        row["generation"],
        row["activation"],
        row["pin"],
    ) or sha256(material["body"].encode("utf8")).hexdigest() != row["body_sha256"]:
        return "current_version_changed", None, None, ()
    return "usable", material, pub, clinical


def _plan(q, kind, keys, material, pub, clinical, with_time, *, owner_exists):
    values = std._values(material, with_time, kind)
    state = std._sync_row(
        q,
        keys,
        pub["source_epoch"],
        pub["source_key_hash"],
        pub["generation"],
        values,
        write=False,
        owner_exists=owner_exists,
        kind=kind,
        insert_only=True,
    )
    if state == "would_insert":
        decision = dedup.compare_case(clinical, _read_target_notes(q, kind, keys[:3], with_time))[
            keys[3]
        ]
        if decision.action != "would_insert":
            state = decision.reason
    return state, values


def _audit(q, kind, keys, row, pub, manifest_sha, approval, state):
    q.execute(f"SELECT {std.STAMP} FROM cdm.{kind} s WHERE {std.WHERE_KEY}", keys)
    (stamp,) = q.fetchone()
    owner = std._owner_table(kind)
    q.execute(
        f"SELECT row_stamp FROM {owner} WHERE {std.WHERE_KEY} "
        "AND source_epoch=%s AND source_key_hash=%s AND generation=%s",
        (*keys, pub["source_epoch"], pub["source_key_hash"], row["generation"]),
    )
    require(q.fetchone() == (stamp,), "periop_pending_owner_readback")
    record = (stamp, row["body_sha256"], manifest_sha, approval, row["activation"], row["pin"])
    audit_key = (kind, pub["source_epoch"], pub["source_key_hash"], row["generation"])
    if state == "inserted":
        q.execute(
            f"INSERT INTO {AUDIT} VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (*audit_key, *record),
        )
    q.execute(
        f"SELECT row_stamp,body_sha256,manifest_sha256,approval_ref,activation,pin FROM {AUDIT} "
        "WHERE kind=%s AND source_epoch=%s AND source_key_hash=%s AND generation=%s",
        audit_key,
    )
    require(q.fetchone() == record, "periop_pending_audit_readback")
    return stamp


def _one(iq, evidence, target, identity, row, binding, active, original, manifest_sha, approval):
    kind, *keys = identity
    contract = binding.contracts[kind]
    native, frozen = original
    reason, material, pub, notes = _material(
        iq, evidence, contract, active[contract.spec.name], keys, row, native, frozen
    )
    if reason != "usable":
        return "review", {"reason": reason}
    if evidence is not target:
        current, _ = _plan(
            evidence,
            kind,
            keys,
            material,
            pub,
            notes,
            std._has_record_datetime(evidence, kind),
            owner_exists=std._owner_exists(evidence, kind),
        )
        if current != "would_insert":
            return "review", {"reason": current}
    dual.bind_case(target, keys[:3], native, execute=False)
    action, values = _plan(
        target,
        kind,
        keys,
        material,
        pub,
        notes,
        std._has_record_datetime(target, kind),
        owner_exists=True,
    )
    if action not in {"unchanged", "would_insert"}:
        return "review", {"reason": action}
    if action == "would_insert":
        dual.bind_case(target, keys[:3], native, execute=True)
        action = std._sync_row(
            target,
            keys,
            pub["source_epoch"],
            pub["source_key_hash"],
            pub["generation"],
            values,
            kind=kind,
            insert_only=True,
        )
        require(action == "inserted", "periop_pending_write_result")
    stamp = _audit(target, kind, keys, row, pub, manifest_sha, approval, action)
    return action, {
        "body_sha256": row["body_sha256"],
        "owner_stamp": stamp,
        "generation": row["generation"],
        "activation": row["activation"],
        "pin": row["pin"],
    }


def _apply(binding, destination, active, originals, members, manifest_sha, approval, ordinals):
    # 按表级发布锁对齐两侧版本发布，同行查重和读回均在同一事务内。
    names = [*("web." + kind for kind in COUNTS), *(binding.contracts[k].spec.name for k in COUNTS)]
    scopes = [("extract:" + name, True) for name in names]
    locks = [("delivery:destination", True), ("target:web.mr", True)]
    locks.extend(("target:" + name, False) for name in names)
    same = destination is binding.cdm
    details, counts = [], Counter()
    with ExitStack() as stack:
        iq = stack.enter_context(
            std.locked_snapshot(binding.ingest, "ingest", scopes, readonly=True)
        )
        evidence = stack.enter_context(
            std.locked_snapshot(binding.cdm, "cdm", locks, readonly=not same)
        )
        target = (
            evidence
            if same
            else stack.enter_context(std.locked_snapshot(destination, "cdm", locks, readonly=False))
        )
        require(
            all(reverse.enabled(target, kind) for kind in COUNTS), "periop_pending_reverse_missing"
        )
        for key, row in sorted(members.items()):
            try:
                action, proof = _one(
                    iq,
                    evidence,
                    target,
                    key,
                    row,
                    binding,
                    active,
                    originals[key],
                    manifest_sha,
                    approval,
                )
            except IngestError as error:
                if error.location not in std.MEMBER_EVIDENCE_ERRORS | {
                    "daily_binding_conflict",
                    "daily_pending_case_missing",
                }:
                    raise
                action, proof = "review", {"reason": error.location}
            counts[action] += 1
            details.append({"ordinal": ordinals[key], "kind": key[0], "action": action, **proof})
    return {
        "scope_sha256": manifest_sha,
        "target": "formal" if same else "isolated",
        "actions": dict(counts),
        "count": len(members),
        "items": details,
    }


def _acceptance(path, digest, manifest_sha, members, approved_count, ordinals):
    evidence = _read_json(path, digest)
    expected = PARTIAL_COUNTS if approved_count == sum(PARTIAL_COUNTS.values()) else COUNTS
    require(approved_count == sum(expected.values()), "periop_pending_approved_count")
    expected_actions = {"unchanged": approved_count}
    excluded = len(members) - approved_count
    if excluded:
        expected_actions["review"] = excluded
    details = evidence.get("items", [])
    require(
        evidence.get("target") == "isolated"
        and evidence.get("scope_sha256") == manifest_sha
        and evidence.get("count") == len(members) == len(details)
        and evidence.get("actions") == expected_actions,
        "periop_pending_acceptance",
    )
    accepted = {}
    for (key, row), item in zip(sorted(members.items()), details, strict=True):
        require(
            item.get("ordinal") == ordinals[key] and item.get("kind") == key[0],
            "periop_pending_acceptance_member",
        )
        if item.get("action") == "review":
            require(
                excluded
                and key[0] == "presurg_summary"
                and item.get("reason") == "ambiguous_revision",
                "periop_pending_acceptance_review",
            )
            continue
        require(
            item.get("action") == "unchanged"
            and all(
                item.get(field) == row[field]
                for field in ("body_sha256", "pin", "generation", "activation")
            )
            and isinstance(item.get("owner_stamp"), str)
            and HEX.fullmatch(item["owner_stamp"]),
            "periop_pending_acceptance_member",
        )
        accepted[key] = row
    require(Counter(key[0] for key in accepted) == expected, "periop_pending_approved_members")
    return accepted


def run(args):
    config = json.loads(args.bindings.read_bytes())
    binding = roster.load_binding(config["profiles"]["clinical_primary_pilot"])
    single._endpoint(binding.ingest, "ingest")
    single._endpoint(binding.cdm, "cdm")
    members = _members(args.locked, args.locked_sha256)
    ordinals = {key: n for n, key in enumerate(sorted(members), 1)}
    if args.isolated_cdm:
        require(
            not (args.approval_ref or args.acceptance or args.acceptance_sha256)
            and args.approved_count is None,
            "periop_pending_scope",
        )
        destination = roster._isolated_target(args.isolated_cdm)
        require_isolated_target(destination, "cdm")
        require(
            std._endpoint_id(binding.cdm) != std._endpoint_id(destination), "periop_pending_scope"
        )
        approval = "isolated-periop-pending"
    else:
        require(
            args.acceptance
            and args.acceptance_sha256
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", args.approval_ref or "")
            and binding.cdm.user == "medqc_sync"
            and config.get("periop_dual_reverse") is True,
            "periop_pending_formal_approval",
        )
        members = _acceptance(
            args.acceptance,
            args.acceptance_sha256,
            args.locked_sha256,
            members,
            args.approved_count if args.approved_count is not None else len(members),
            ordinals,
        )
        destination, approval = binding.cdm, args.approval_ref
    active, originals = _original(args, binding, members)
    result = _apply(
        binding, destination, active, originals, members, args.locked_sha256, approval, ordinals
    )
    if args.acceptance_sha256:
        result["acceptance_sha256"] = args.acceptance_sha256
        result["excluded_from_acceptance"] = len(ordinals) - len(members)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("roster", "case-bindings", "bindings", "state-dir", "locked"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--locked-sha256", required=True)
    parser.add_argument("--isolated-cdm", type=Path)
    parser.add_argument("--approval-ref")
    parser.add_argument("--acceptance", type=Path)
    parser.add_argument("--acceptance-sha256")
    parser.add_argument("--approved-count", type=int)
    parser.add_argument("--execute", action="store_true", required=True)
    try:
        result = run(parser.parse_args(argv))
    except IngestError as error:
        print(canonical_json({"error": error.location}))
        return 1
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        print(canonical_json({"error": "periop_pending_input_invalid"}))
        return 1
    except Exception as error:
        sqlstate = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
        if not isinstance(sqlstate, str) or not re.fullmatch("[0-9A-Z]{5}", sqlstate):
            raise
        print(canonical_json({"error": "periop_pending_sqlstate_" + sqlstate}))
        return 1
    print(canonical_json(result))
    return int("review" in result["actions"])


if __name__ == "__main__":
    raise SystemExit(main())
