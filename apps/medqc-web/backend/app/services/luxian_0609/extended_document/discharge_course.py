"""LX0609-08-02-01 出院前病程文书的确定性窗口判定。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any, Mapping, Sequence

from app.services.material_review import material_review_active
from ..course_row_material import course_row_has_material
from .shared import _clean, _row_time


_SIGNATURE_LINE_PATTERN = re.compile(
    r"(?:医生|医师)签名\s*[:：]\s*"
    r"(?:[\u4e00-\u9fff·]{1,6}\s*(?:(?:副主任|主任|主治|住院)?医师)?)?"
    r"\s*"
)


def _has_signature_marker(row: Mapping[str, Any]) -> bool:
    """确认正文确含签名栏/签名行（区分纯签名壳与纯标题无签名壳）。"""
    body = _clean(row.get("record_content"))
    return bool(body and _SIGNATURE_LINE_PATTERN.search("".join(body.split())))


def _has_course_body(row: Mapping[str, Any]) -> bool:
    """只排除空正文、纯文书标题与签名行，不评价临床正文长短。"""
    body = _clean(row.get("record_content"))
    signature = re.compile(
        r"(?:医生|医师)签名\s*[:：]\s*"
        r"(?:[\u4e00-\u9fff·]{1,6}\s*(?:(?:副主任|主任|主治|住院)?医师)?)?"
        r"\s*"
    )
    title = re.compile(
        r"(?:(?:首次|日常|日常查房|术后首次|术后|出院前)?病程记录|"
        r"(?:(?:上级|主治|住院|副主任|主任)(?:医师|医生)?)?查房记录)[:：]?"
    )
    title_and_signature = re.compile(f"(?:{title.pattern})(?:{signature.pattern})?")
    return any(
        (compact := "".join(line.split()))
        and not signature.fullmatch(compact)
        and not title_and_signature.fullmatch(compact)
        for line in body.splitlines()
    )


@dataclass(frozen=True)
class PredischargeCourseOutcome:
    final_state: str
    reason_code: str
    display_facts: Mapping[str, Any] | None = None


def evaluate_predischarge_course_presence(
    *,
    death_state: str,
    death_error: str,
    registration_error: str,
    discharge_error: str,
    discharge_time: datetime | None,
    daily_error: str,
    senior_error: str,
    daily_rows: Sequence[Mapping[str, Any]],
    senior_rows: Sequence[Mapping[str, Any]],
    clinical_body_states: Mapping[tuple[str, int], str] | None = None,
    daily_scope_complete: bool = True,
) -> PredischargeCourseOutcome:
    """仅核对出院日及前一日的日常/上级医师病程。"""

    if death_state == "present":
        return PredischargeCourseOutcome(
            "not_applicable",
            "trigger_absent_complete",
        )
    if death_state == "unknown" and death_error:
        return PredischargeCourseOutcome("data_gap", death_error)
    source_error = registration_error or discharge_error
    if source_error:
        return PredischargeCourseOutcome("data_gap", source_error)
    if discharge_time is None:
        return PredischargeCourseOutcome(
            "not_applicable",
            "trigger_absent_complete",
        )
    valid_dates = {
        discharge_time.date(),
        (discharge_time - timedelta(days=1)).date(),
    }
    missing_time_rows = tuple(
        (source_key, row)
        for source_key, rows in (
            ("daily_course_record", daily_rows),
            ("senior_course_record", senior_rows),
        )
        for row in rows
        if _row_time(row) is None and course_row_has_material(row)
    )
    # 原行序号仅用于请求内关联已验证原子事实，不以docID合并正文。
    states = clinical_body_states or {}
    indexed_matched = tuple(
        (source, ordinal, row)
        for source, rows in (("daily_course_record", daily_rows), ("senior_course_record", senior_rows))
        for ordinal, row in enumerate(rows)
        if (value := _row_time(row)) is not None and value.date() in valid_dates
    )
    body_rows = tuple((source, row) for source, ordinal, row in indexed_matched if states.get((source, ordinal)) == "present")
    present = bool(body_rows)
    if not present and (daily_error or senior_error):
        return PredischargeCourseOutcome("data_gap", daily_error or senior_error)
    if not present and missing_time_rows:
        return PredischargeCourseOutcome(
            "data_gap",
            "authoritative_time_missing",
            {
                "failure_kind": "predischarge_course_time_missing",
                "discharge_date": discharge_time.date().isoformat(),
                "checked_dates": sorted(item.isoformat() for item in valid_dates),
                "missing_time_count": len(missing_time_rows),
                "source_document_refs": [
                    {"source_type": source_key, "source_document_id": document_id}
                    for source_key, row in missing_time_rows
                    if (document_id := _clean(row.get("document_id") or row.get("id")))
                ],
            },
        )

    if not present and any(
        states.get((source, ordinal), "unknown" if isinstance(row.get("record_content"), str) and row["record_content"].strip() else "unreadable") == "unknown"
        for source, ordinal, row in indexed_matched
    ):
        return PredischargeCourseOutcome("data_gap", "semantic_extraction_unresolved")

    if not present and indexed_matched:
        # 第八节.4（08-02-01）：确认完整窗口内仅有纯签名且无其他实质病程时判 non_compliant；
        # 纯标题无签名空壳、纯空白内容或窗口覆盖未证实完整时，继续保留 data_gap 保护。
        all_pure_signature_only = all(
            bool(_clean(row.get("record_content")))
            and _has_signature_marker(row)
            and not _has_course_body(row)
            and states.get((source, ordinal)) in {"absent", "empty", "template_only", None}
            for source, ordinal, row in indexed_matched
        )
        matched_refs = [
            {"source_type": source_key, "source_document_id": document_id}
            for source_key, _, row in indexed_matched
            if (document_id := _clean(row.get("document_id") or row.get("id")))
        ]
        if daily_scope_complete and all_pure_signature_only:
            return PredischargeCourseOutcome(
                "non_compliant",
                "required_document_missing",
                {
                    "verification_kind": "predischarge_course_presence_check",
                    "discharge_date": discharge_time.date().isoformat(),
                    "checked_dates": sorted(item.isoformat() for item in valid_dates),
                    "course_present": False,
                    "source_document_refs": matched_refs,
                },
            )
        return PredischargeCourseOutcome(
            "data_gap",
            "required_field_missing",
            {
                "failure_kind": "predischarge_course_body_missing",
                "discharge_date": discharge_time.date().isoformat(),
                "checked_dates": sorted(item.isoformat() for item in valid_dates),
                "missing_body_count": len(indexed_matched),
                "source_document_refs": matched_refs,
            },
        )

    if not present and not daily_scope_complete:
        return PredischargeCourseOutcome(
            "data_gap", "source_empty" if material_review_active() else "source_readiness_unproven",
        )

    source_document_refs: list[dict[str, str]] = []
    seen_document_refs: set[tuple[str, str]] = set()
    for source_key, row in body_rows:
        document_id = _clean(row.get("document_id") or row.get("id"))
        reference_key = (source_key, document_id)
        if not document_id or reference_key in seen_document_refs:
            continue
        seen_document_refs.add(reference_key)
        source_document_refs.append(
            {
                "source_type": source_key,
                "source_document_id": document_id,
            }
        )
        if len(source_document_refs) >= 8:
            break

    return PredischargeCourseOutcome(
        "compliant" if present else "non_compliant",
        "requirement_satisfied" if present else "required_document_missing",
        {
            "verification_kind": "predischarge_course_presence_check",
            "discharge_date": discharge_time.date().isoformat(),
            "checked_dates": sorted(item.isoformat() for item in valid_dates),
            "course_present": present,
            "source_document_refs": source_document_refs,
        },
    )
