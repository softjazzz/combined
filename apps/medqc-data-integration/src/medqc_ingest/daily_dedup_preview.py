"""只读比较整次住院的已保存 Clinical 病程与 CDM 日常病程。"""

import json
import os
import re
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime
from tempfile import NamedTemporaryFile
from typing import NamedTuple

from medqc_ingest import daily_standard_pending as pending
from medqc_ingest import primary_store
from medqc_ingest import surgery_standard as standard
from medqc_ingest.clinical_daily import require
from medqc_ingest.clinical_primary import digest
from medqc_ingest.config import source_zone
from medqc_ingest.domain import IngestError, denormalize

SECOND_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})?"
)
SIGNATURE_LABEL = r"(?:医师签名|医生签名|医师签字|医生签字|签名)"
SIGNATURE_LINE = re.compile(rf"(?m)^[^\S\r\n]*{SIGNATURE_LABEL}[^\S\r\n]*[:：][^\r\n]*\r?$")


class Note(NamedTuple):
    document_id: str
    body: str | None
    record_time: datetime | None
    signature: str | None = None


class Decision(NamedTuple):
    action: str
    reason: str
    matched_document_id: str | None = None


def _body(note):
    return note.body if note.body and note.body.strip() else None


def _normalized(note):
    body = _body(note)
    if body is None:
        return None
    body = re.sub(r"^\s*查房内容\s*[:：]\s*", "", body)
    body = SIGNATURE_LINE.sub("", body)
    if note.signature and note.signature.strip():
        name = re.escape(note.signature.strip())
        body = re.sub(rf"\s+{SIGNATURE_LABEL}\s*[:：]\s*{name}\s*$", "", body)
    return "".join(body.split()) or None


def _conflicting_time(first, second):
    return (
        first.record_time is not None
        and second.record_time is not None
        and first.record_time != second.record_time
    )


def _record_time(value, *, cache=False):
    value = denormalize(value)
    if not isinstance(value, str) or not SECOND_TIMESTAMP.fullmatch(value.strip()):
        return None
    encoded = value.strip()
    try:
        result = datetime.fromisoformat(encoded.replace("Z", "+00:00"))
    except ValueError:
        return None
    if result.tzinfo is None:
        return result if cache else None
    return result.astimezone(source_zone("Asia/Shanghai")).replace(tzinfo=None)


def compare_case(clinical, cdm):
    """根据同次住院两侧全量记录匹配，来源证明在最终判定前另行核对。"""
    by_id = {note.document_id: note for note in cdm}
    cdm_by_body = defaultdict(list)
    for note in cdm:
        cdm_by_body[_body(note)].append(note)
    normalized = {_normalized(note) for note in cdm} - {None}
    clinical_by_body = defaultdict(Counter)
    for note in clinical:
        clinical_by_body[_body(note)][note.record_time] += 1

    decisions = {}
    for note in clinical:
        body = _body(note)
        same_id = by_id.get(note.document_id)
        exact = cdm_by_body.get(body, [])
        if body is None:
            decision = Decision("review", "empty_clinical_body")
        elif same_id is not None and body != _body(same_id):
            decision = Decision("review", "same_id_body_conflict", same_id.document_id)
        elif same_id is not None and _conflicting_time(note, same_id):
            decision = Decision("review", "record_time_conflict", same_id.document_id)
        elif exact:
            candidates = [row for row in exact if not _conflicting_time(note, row)]
            decision = _exact(note, same_id, candidates, clinical_by_body[body])
        elif _normalized(note) in normalized:
            decision = Decision("review", "normalized_body_match")
        else:
            decision = Decision("would_insert", "no_matching_body")
        decisions[note.document_id] = decision
    return decisions


def _exact(note, same_id, candidates, clinical_times):
    if not candidates:
        return Decision("review", "record_time_conflict")
    if same_id is None and len(candidates) != 1:
        return Decision("review", "multiple_matches")
    match = same_id or candidates[0]
    counterpart_time = match.record_time
    competitors = (
        clinical_times[None] + clinical_times[counterpart_time]
        if counterpart_time is not None
        else clinical_times.total()
    )
    if competitors != 1:
        return Decision("review", "multiple_matches", match.document_id)
    if same_id is not None:
        return Decision("match", "same_id_exact", match.document_id)
    if note.record_time is None or counterpart_time is None:
        return Decision("review", "record_time_not_comparable", match.document_id)
    return Decision("match", "cross_id_exact", match.document_id)


def _clinical_notes(records, frozen):
    expected = {doc for doc, (_, state, _) in frozen.items() if state == "succeeded"}
    require(expected <= set(records), "daily_dedup_current_evidence_incomplete")
    notes = []
    for doc, (revision, payload) in records.items():
        if revision.action != "USABLE":
            continue
        fields = dict(zip(payload["columns"], payload["values"], strict=True))
        body = denormalize(fields["record_content"])
        signature = denormalize(fields["physician_sign"])
        require(body is None or isinstance(body, str), "daily_dedup_invalid_body")
        require(signature is None or isinstance(signature, str), "daily_dedup_invalid_signature")
        notes.append(Note(doc, body, _record_time(fields["record_time"]), signature))
    return notes


def _cache_receipt(iq, cq, case, contract, note, *, cross_id):
    keys = (*case, note.document_id)
    key = digest(dict(zip(standard.KEYS, keys, strict=True)))
    evidence = primary_store._collect(iq, cq, "cache", pending.KIND, case, contract, exact_key=key)
    require(len(evidence) == 1, "cache_provenance_unconfirmed")
    saved = evidence[0]
    require(
        tuple(saved["native_key"]) == keys and saved["body"] == note.body,
        "cache_provenance_unconfirmed",
    )
    if cross_id:
        timestamp = _record_time(saved["raw_fields"].get("record_datetime"), cache=True)
        require(
            timestamp is not None and timestamp == note.record_time,
            "record_time_not_comparable",
        )
    return saved["publication"]


@contextmanager
def _case_snapshot(binding, expected_contract, keys, native, frozen):
    contract = binding.contracts[pending.KIND]
    with (
        standard.locked_snapshot(
            binding.ingest, "ingest", [("extract:" + contract.spec.name, False)], readonly=True
        ) as iq,
        standard.locked_snapshot(
            binding.cdm, "cdm", standard.delivery_locks(contract), readonly=True
        ) as cq,
    ):
        pending._case_ready(cq, keys, contract, expected_contract)
        records = standard._current_evidence(iq, contract, native, require_complete=True)
        live = {doc: revision for doc, (revision, _) in records.items()}
        clinical = _clinical_notes(records, frozen)
        yield iq, cq, contract, live, clinical


def _target_case(q, case):
    q.execute(
        "SELECT document_id,record_content,record_datetime,physician_sign "
        f"FROM {pending.TARGET} WHERE institute_id=%s AND patient_id=%s AND visit_id=%s "
        "LIMIT 20001",
        case,
    )
    cdm = {row[0]: Note(*row) for row in q.fetchall()}
    require(len(cdm) <= 20000, "daily_dedup_case_budget")
    return cdm


def _preview_case(binding, expected_contract, members, frozen, approved, *, revision_review):
    keys, native, _ = members[0][1]
    with _case_snapshot(binding, expected_contract, keys, native, frozen) as evidence:
        iq, cq, contract, live, clinical = evidence
        cdm = _target_case(cq, keys[:3])
        decisions = compare_case(clinical, cdm.values())
        return [
            _preview_member(
                iq,
                cq,
                member,
                contract,
                live,
                approved[key],
                decisions,
                cdm,
                revision_review=revision_review,
            )
            for key, member in members
        ]


def _review_values(iq, cq, member, contract, live):
    doc = member[0][3]
    current = live.get(doc)
    blocked, _ = standard._revision_blocks(live, kind="daily_course_record")
    if blocked(doc, current) != "ambiguous_revision":
        return "revision_gate_changed", None, None, None
    # 仅在只读连接中取正文作为查重证据，报告仍保留原修订待核。
    return pending._frozen_values(iq, cq, member, contract, current, None)


def _preview_member(
    iq,
    cq,
    member,
    contract,
    live,
    approved,
    decisions,
    cdm,
    *,
    revision_review,
):
    keys, _, (entry, _, delivery) = member
    row = {
        "source_key_hash": entry["source_key"],
        "frozen_pin": entry["pin"],
        "generation": delivery["generation"],
        **approved,
    }
    try:
        if revision_review:
            reason, values, pub, proof = _review_values(iq, cq, member, contract, live)
        else:
            reason, values, pub, proof = pending._verified_values(
                iq, cq, member, contract, live, approved
            )
        if reason != "usable":
            return {**row, "action": "review", "reason": reason}
        row.update(proof)
        decision = decisions[keys[3]]
        if decision.matched_document_id is not None:
            row["matched_document_id"] = decision.matched_document_id
        if decision.action == "review":
            return {**row, "action": "review", "reason": decision.reason}
        if decision.matched_document_id in (None, keys[3]):
            state = pending._standard_state(cq, keys, values, pub, proof["body_sha256"])
            if state == "unchanged":
                return {**row, "action": "would_skip", "reason": "same_clinical_version"}
            if decision.action == "would_insert":
                if state == "would_insert":
                    return {**row, "action": state, "reason": decision.reason}
                return {**row, "action": "review", "reason": state}
        target = cdm[decision.matched_document_id]
        receipt = _cache_receipt(
            iq, cq, keys[:3], contract, target, cross_id=decision.reason == "cross_id_exact"
        )
        return {**row, "action": "would_skip", "reason": decision.reason, "cache_receipt": receipt}
    except IngestError as error:
        return {**row, "action": "review", "reason": error.location}


def _retain_revision_review(row):
    compare = {
        "would_skip": "verified_match",
        "would_insert": "no_matching_body",
        "review": "comparison_review",
    }[row["action"]]
    return {
        **row,
        "cross_source": compare,
        "cross_source_reason": row["reason"],
        "action": "review",
        "reason": "ambiguous_revision",
    }


def run(args, binding, active_contract, frozen, members, approved):
    require(
        os.name == "nt" or args.state_dir.stat().st_mode & 0o077 == 0,
        "roster_state_directory_permissions",
    )
    by_case = defaultdict(list)
    for key, member in members.items():
        by_case[member[1]].append((key, member))
    results = []
    revision_review = args.daily_revision_review
    for native, group in sorted(by_case.items()):
        try:
            results.extend(
                _preview_case(
                    binding,
                    active_contract,
                    group,
                    frozen[native],
                    approved,
                    revision_review=revision_review,
                )
            )
        except Exception as error:
            state = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
            if isinstance(error, IngestError):
                reason = error.location
            elif isinstance(state, str) and re.fullmatch("[0-9A-Z]{5}", state):
                reason = "daily_dedup_sqlstate_" + state
            else:
                raise
            results.extend(
                {
                    "source_key_hash": key,
                    "frozen_pin": entry["pin"],
                    "generation": delivery["generation"],
                    **approved[key],
                    "action": "review",
                    "reason": reason,
                }
                for key, (_, _, (entry, _, delivery)) in group
            )
    if revision_review:
        results = [_retain_revision_review(row) for row in results]
    summary = {
        "mode": "daily-dedup-preview",
        "count": len(results),
        "visits": len(by_case),
        "decisions": Counter(row["action"] for row in results),
        "reasons": Counter(row["reason"] for row in results),
        "preview_sha256": args.daily_preview_sha256,
        "recon_sha256": args.daily_recon_sha256,
    }
    if revision_review:
        summary["cross_source"] = Counter(row["cross_source"] for row in results)
        summary["cross_source_reasons"] = Counter(row["cross_source_reason"] for row in results)
        summary["preserved_held"] = pending.SUBSET_COUNTS.get("held", 0)
    with NamedTemporaryFile(
        mode="w",
        dir=args.state_dir,
        prefix="daily-dedup-preview-",
        suffix=".json",
        encoding="utf8",
        newline="\n",
        delete=False,
    ) as report:
        json.dump({**summary, "records": results}, report, ensure_ascii=False, indent=2)
        report.write("\n")
    print(json.dumps({**summary, "report": os.path.basename(report.name)}, sort_keys=True))
    return 0
