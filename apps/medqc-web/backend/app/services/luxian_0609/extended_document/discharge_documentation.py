"""LX0609-08-01-01 出院记录完成时限的确定性判定。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any, Mapping, Sequence

from ..source_evidence_reader import authoritative_document_time_value
from ..positive_evidence_admission import (
    DISCHARGE_COURSE_NARRATIVE_FIELDS,
    count_source_business_identities,
    document_content_integrity_issue,
    document_validity_issue,
    has_unique_business_identity,
    is_discharge_course_empty_or_template_shell,
)
from ..basic_timeliness_facts import parse_authoritative_datetime


@dataclass(frozen=True)
class DischargeDocumentationOutcome:
    final_state: str
    reason_code: str
    display_facts: Mapping[str, Any] | None = None


def discharge_narrative_issue(rows: Sequence[Mapping[str, Any]]) -> str:
    """时限与诊疗经过共用文书准入。时间戳或文书编号不能单独代表已完成文书。"""
    identities = count_source_business_identities(("discharge_record", row) for row in rows)
    for row in rows:
        if document_validity_issue(row) or not has_unique_business_identity("discharge_record", row, identities):
            return "association_failed"
        integrity = document_content_integrity_issue(
            row, texts=tuple(row.get(k) for k in DISCHARGE_COURSE_NARRATIVE_FIELDS),
        )
        if integrity == "body_truncated":
            return "source_truncated"
        if integrity or is_discharge_course_empty_or_template_shell(row):
            return "required_field_missing"
    return ""


def _discharge_record_completion_time(row: Mapping[str, Any]) -> datetime | None:
    """仅用于历史非材料入口和旧来源诊断，保留原有提交时间回退。"""
    return parse_authoritative_datetime(authoritative_document_time_value(row))


_BODY_RECORD_TIME_PATTERN = re.compile(
    r"记录时间\s*[:：]+\s*"
    r"(?P<year>\d{4})\s*[-/.年]\s*(?P<month>\d{1,2})\s*[-/.月]\s*(?P<day>\d{1,2})(?:\s*日)?"
    r"\s+(?P<hour>\d{1,2})\s*[:：]\s*(?P<minute>\d{1,2})(?:\s*[:：]\s*(?P<second>\d{1,2}))?"
)


def _body_record_times(row: Mapping[str, Any]) -> set[datetime]:
    """仅当结构化记录时间列均为空时，解析出院记录正文落款自带的精确「记录时间」。"""
    content = str(row.get("record_content") or "")
    if "记录时间" not in content:
        return set()
    parsed: set[datetime] = set()
    for match in _BODY_RECORD_TIME_PATTERN.finditer(content):
        try:
            year = int(match.group("year"))
            month = int(match.group("month"))
            day = int(match.group("day"))
            hour = int(match.group("hour"))
            minute = int(match.group("minute"))
            second = int(match.group("second") or 0)
            parsed.add(datetime(year, month, day, hour, minute, second))
        except ValueError:
            continue
    return parsed


def _completion_times(
    rows: Sequence[Mapping[str, Any]], *, observed: bool,
) -> tuple[list[datetime], str]:
    """同一份文书的记录时间必须一致。提交或修订时间不能替代记录时间。"""
    times = []
    for row in rows:
        if observed:
            values = {
                parse_authoritative_datetime(row[key]) for key in ("record_time", "record_datetime")
                if row.get(key) is not None and str(row[key]).strip()
            }
            if not values:
                body_values = _body_record_times(row)
                if len(body_values) > 1:
                    return [], "authoritative_time_conflict"
                if body_values:
                    values = body_values
            if not values or None in values:
                return [], "authoritative_time_missing"
            if len(values) > 1:
                return [], "authoritative_time_conflict"
            times.append(values.pop())
        else:
            # 兼容历史非材料入口的提交时间回退。
            value = _discharge_record_completion_time(row)
            if value is not None:
                times.append(value)
    return times, ""


def evaluate_discharge_documentation_timeliness(
    *,
    death_state: str,
    death_error: str,
    registration_error: str,
    discharge_error: str,
    discharge_time: datetime | None,
    discharge_rows: Sequence[Mapping[str, Any]],
    discharge_time_source: str = "",
    registration_time_conflicts: Sequence[datetime] = (),
    observed: bool = False,
) -> DischargeDocumentationOutcome:
    """按权威出院时间核对出院记录是否在24小时内完成。"""

    if death_state == "present":
        return DischargeDocumentationOutcome(
            "not_applicable",
            "trigger_absent_complete",
        )
    if death_state == "unknown" and death_error:
        return DischargeDocumentationOutcome("data_gap", death_error)
    if registration_error or discharge_error:
        return DischargeDocumentationOutcome(
            "data_gap",
            registration_error or discharge_error,
        )
    if registration_time_conflicts:
        conflict_times = tuple(sorted(set(registration_time_conflicts)))
        return DischargeDocumentationOutcome(
            "data_gap",
            "authoritative_time_conflict",
            {
                "verification_kind": "discharge_record_timeliness_check",
                "discharge_time": None,
                "record_time": None,
                "threshold_hours": 24,
                "actual_interval_hours": None,
                "conflicting_discharge_times": [
                    value.isoformat(sep=" ") for value in conflict_times
                ],
            },
        )

    if discharge_time is None:
        return DischargeDocumentationOutcome(
            "not_applicable",
            "trigger_absent_complete",
        )

    # 同一就诊可能返回初次书写、补录或修订后的多条出院记录。
    # 出院记录完成时限应以该就诊最后一条权威文书时间为准，不能依赖
    # 数据库返回顺序，否则同一批数据会因排序变化得到不同结论。
    if observed and (issue := discharge_narrative_issue(discharge_rows)):
        return DischargeDocumentationOutcome("data_gap", issue)
    record_times, time_issue = _completion_times(discharge_rows, observed=observed)
    if time_issue:
        return DischargeDocumentationOutcome("data_gap", time_issue)
    record_time = max(record_times) if record_times else None
    actual_interval_hours: float | None = None
    if not discharge_rows:
        final_state, reason_code = (
            "data_gap",
            "source_empty",
        )
    elif len(record_times) != len(discharge_rows):
        # 最新权威版本的时间可能恰好缺失，不能丢掉它再选一份已知版本通过。
        final_state, reason_code = "data_gap", "authoritative_time_missing"
    else:
        hours = (record_time - discharge_time).total_seconds() / 3600
        actual_interval_hours = hours if hours < 0 else round(hours, 2)
        # 超时数秒（如 24 小时 0 分 17 秒）舍入后会显示为 24.0，与“超时”判定矛盾；
        # 展示值不得因舍入越过 24 小时界线（1022 C13）。
        if hours > 24 and actual_interval_hours <= 24:
            actual_interval_hours = 24.01
        # 院方口径（2026-10-10）：24 小时是完成期限上限，出院前已完成同样满足；
        # 负间隔保留符号供文案说明“出院前完成”。
        final_state = "compliant" if hours <= 24 else "non_compliant"
        reason_code = (
            "requirement_within_threshold"
            if hours <= 24
            else "threshold_exceeded"
        )

    customer_display_facts = {
        "verification_kind": "discharge_record_timeliness_check",
        "discharge_time": discharge_time.isoformat(sep=" "),
        "record_time": record_time.isoformat(sep=" ") if record_time else None,
        "threshold_hours": 24,
        "actual_interval_hours": actual_interval_hours,
    }
    if discharge_time_source:
        customer_display_facts["discharge_time_source"] = discharge_time_source

    return DischargeDocumentationOutcome(
        final_state,
        reason_code,
        customer_display_facts,
    )
