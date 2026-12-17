"""按既有隔离验收账本，在正式事务中复核并补写日常病程缺行。"""

import json
import re
from collections import Counter
from contextlib import closing
from hashlib import sha256

from medqc_ingest import daily_dedup_preview as dedup
from medqc_ingest import daily_dual as dual
from medqc_ingest import daily_standard_pending as pending
from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.domain import IngestError, canonical_json
from medqc_ingest.surgery_standard_pending import _private_input, _readonly_sqlite

AUDIT_REASON = "accepted_daily_backfill"


def _acceptance(path, expected_sha, members):
    _private_input(path, "daily_finalize_acceptance_file")
    require(sha256(path.read_bytes()).hexdigest() == expected_sha, "daily_finalize_acceptance_hash")
    with closing(_readonly_sqlite(path)) as db:
        db.execute("BEGIN")
        require(
            db.execute("PRAGMA journal_mode").fetchone() != ("wal",),
            "daily_finalize_acceptance_unsealed",
        )
        rows = db.execute(
            "SELECT unit_key,state,result FROM units "
            "WHERE phase='standard:' || (SELECT max(id) FROM passes)"
        ).fetchall()
        require(
            len(rows) == len(members) and {r[0] for r in rows} == set(members),
            "daily_finalize_acceptance_scope",
        )
        proofs = {}
        for key, state, raw in rows:
            result = json.loads(raw or "{}")
            require(
                state == "succeeded"
                and result.pop("action", "") in {"inserted", "unchanged"}
                and set(result) == {"generation", "activation", "body_length", "body_sha256"}
                and result["generation"] == members[key][2][2]["generation"]
                and type(result["activation"]) is int
                and result["activation"] > 0
                and type(result["body_length"]) is int
                and result["body_length"] > 0
                and isinstance(result["body_sha256"], str)
                and re.fullmatch("[0-9a-f]{64}", result["body_sha256"]),
                "daily_finalize_acceptance_proof",
            )
            proofs[key] = result
        require(
            sha256(path.read_bytes()).hexdigest() == expected_sha, "daily_finalize_acceptance_hash"
        )
    return proofs


def _member(iq, q, contract, active, member, frozen, proof, *, held, approval, acceptance):
    keys, native, _ = member
    try:
        pending._case_ready(q, keys, contract, active)
        dual.bind_case(q, keys[:3], native, execute=False)
        records = std._current_evidence(iq, contract, native, require_complete=True)
        live = {doc: revision for doc, (revision, _) in records.items()}
        reason, values, publication, current_proof = pending._full_id_values(
            iq, q, member, contract, live, confirmed_hold=held
        )
    except IngestError as exc:
        if exc.location in std.MEMBER_EVIDENCE_ERRORS or exc.location in {
            "daily_binding_conflict",
            "daily_pending_case_missing",
        }:
            return "review", exc.location
        raise
    if reason != "usable":
        return "review", reason
    if current_proof != proof:
        return "review", "accepted_version_changed"
    state = pending._standard_state(q, keys, values, publication, proof["body_sha256"])
    if state == "unchanged":
        return state, None
    if state != "would_insert":
        return "review", state
    clinical = dedup._clinical_notes(records, frozen)
    decision = dedup.compare_case(clinical, dedup._target_case(q, keys[:3]).values())[keys[3]]
    if decision.action != "would_insert":
        return "review", decision.reason

    dual.bind_case(q, keys[:3], native, execute=True)
    dual.write_row(q, keys, values, publication, execute=True, expected_stamp=None)
    dual.record(
        q,
        keys,
        live[keys[3]],
        active[0],
        "inserted",
        AUDIT_REASON,
        publication={**publication, "approval_ref": approval, "acceptance_sha256": acceptance},
    )
    return "inserted", None


def run(args, binding, preview, scope, members, grouped):
    require(binding.cdm.user == "medqc_sync", "daily_finalize_role")
    pending._target_identity(binding.cdm, execute=True)
    batches = []
    for select, path, sha in zip(
        ("ambiguous_revision", "held"), args.daily_finalize, args.daily_finalize_sha256, strict=True
    ):
        approved = pending._approved_preview(
            preview, scope, members, args.daily_preview_sha256, select=select
        )
        selected = {key: members[key] for key in approved}
        batches.append((select, selected, _acceptance(path, sha, selected), sha))

    counts, review = Counter(), []
    with dual.current_snapshot(binding, execute=True) as (iq, q, contract, _, active):
        require(dual.reverse_enabled(q), "daily_locked_reverse_protection_missing")
        for select, selected, proofs, sha in batches:
            for key, member in sorted(selected.items()):
                action, reason = _member(
                    iq,
                    q,
                    contract,
                    active,
                    member,
                    grouped[member[1]],
                    proofs[key],
                    held=select == "held",
                    approval=args.approval_ref,
                    acceptance=sha,
                )
                counts[action] += 1
                if reason is not None:
                    review.append({"source_key_hash": key, "reason": reason})
    print(canonical_json({"actions": dict(counts), "count": counts.total(), "review": review}))
    return int(bool(review))
