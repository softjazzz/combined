"""LX0609 基础时限规则的受控事实与最小事件关联。

本模块只把请求内材料标准化为时间、文书和医生职级事实，不产生质控状态，
也不读取数据库。最终状态仍由 ``native_basic_timeliness`` 决定。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
import re
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from .source_evidence_reader import (
    authoritative_document_time_value,
)


_AUTHORITATIVE_DATETIME_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?$"
)
_HOSPITAL_TIMEZONE = ZoneInfo("Asia/Shanghai")
_RESCUE_END_LABEL_PATTERN = re.compile(r"(?<![\w\u4e00-\u9fff])抢救结束时间\s*[:：]")
_RESCUE_END_VALUE_PATTERN = re.compile(
    r"\s*(?P<value>(?:\d{4}-\d{2}-\d{2}[ T]+\d{2}:\d{2}"
    r"|\d{4}年\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2})"
    r"(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}(?::?\d{2})?)?)"
    r"(?![A-Za-z0-9_:+.\-])"
)
_INITIAL_RECORD_TIME_LABEL_PATTERN = re.compile(
    r"(?<![\w\u4e00-\u9fff])记录时间\s*[:：]\s*"
    r"(?P<value>"
    r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日\s+\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?"
    r"|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}[ T]+\d{1,2}[:：]\d{2}(?:[:：]\d{2})?"
    r")"
    r"(?![0-9:])"
)
_POST_ADMISSION_AMENDMENT_SECTION_PATTERN = re.compile(
    r"(?:修正诊断|补充诊断|确定诊断|出院诊断)\s*[:：]"
)
_ATTENDING_MARKERS = ("主治医师", "主治查房", "代主治医师", "代主治查房")
_SENIOR_MARKERS = ("副主任医师", "主任医师", "副主任查房", "主任查房", "高级职称")
_EXPLICIT_SENIOR_ROUND_BODY_PATTERN = re.compile(
    r"(?:^|[。；;\n\r])\s*(?:今日|今晨|今早)\s*"
    r"[\u4e00-\u9fff]{1,4}\s*(?:副主任医师|主任医师)\s*查房"
)
_ATTENDING_OR_ABOVE_DOCUMENT_TITLES = frozenset(
    {
        "上级医师查房记录",
        "上级医师首次查房记录",
        "上级医生查房记录",
        "上级医生首次查房记录",
    }
)


class AdmissionAnchorState(str, Enum):
    EXACT = "exact"
    DATE_ONLY = "date_only"
    MISSING = "missing"
    CONFLICT = "conflict"


class CourseRoundRole(str, Enum):
    NONE = "none"
    AMBIGUOUS = "ambiguous"
    ATTENDING_OR_ABOVE = "attending_or_above"
    SENIOR = "senior"


@dataclass(frozen=True)
class AdmissionAnchorFact:
    state: AdmissionAnchorState
    anchor_time: datetime | None = None
    anchor_date: date | None = None
    source_key: str = ""
    candidate_count: int = 0


@dataclass(frozen=True)
class DocumentEvent:
    observed_time: datetime | None
    document_id: str | None
    row: Mapping[str, Any]


@dataclass(frozen=True)
class RescueEvent:
    rescue_end_time: datetime | None
    document: DocumentEvent


@dataclass(frozen=True)
class TimelinessAssociation:
    state: str
    elapsed_hours: float
    overdue_hours: float
    anchor_time: datetime
    observed_event: DocumentEvent


def parse_authoritative_datetime(value: Any) -> datetime | None:
    """只接受权威字段整值，显式时区转换为医院本地时间后比较。"""

    if isinstance(value, datetime):
        return (
            value.astimezone(_HOSPITAL_TIMEZONE).replace(tzinfo=None)
            if value.utcoffset() is not None
            else value
        )
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not _AUTHORITATIVE_DATETIME_PATTERN.fullmatch(normalized):
        return None
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (
        parsed.astimezone(_HOSPITAL_TIMEZONE).replace(tzinfo=None)
        if parsed.utcoffset() is not None
        else parsed
    )


def parse_authoritative_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    try:
        parsed = date.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == normalized else None


def parse_initial_admission_body_record_time(
    row: Mapping[str, Any],
) -> tuple[datetime | None, bool]:
    """解析入院记录正文初始落款“记录时间”，并标记后部是否含修正/出院诊断段。"""

    body = row.get("record_content") or row.get("content")
    if not isinstance(body, str) or not body.strip():
        return None, False
    amend_match = _POST_ADMISSION_AMENDMENT_SECTION_PATTERN.search(body)
    has_amendment = amend_match is not None
    initial_segment = body[: amend_match.start()] if amend_match is not None else body
    candidates: set[datetime] = set()
    for match in _INITIAL_RECORD_TIME_LABEL_PATTERN.finditer(initial_segment):
        raw_value = match.group("value")
        normalized = (
            raw_value.replace("年", "-")
            .replace("月", "-")
            .replace("日", "")
            .replace("：", ":")
            .replace("/", "-")
            .replace(".", "-")
            .replace("T", " ")
        )
        normalized = re.sub(r"\s*-\s*", "-", normalized)
        normalized = re.sub(r"\s*:\s*", ":", normalized)
        normalized = re.sub(r"\s+", " ", normalized).strip()
        parsed: datetime | None = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                parsed = datetime.strptime(normalized, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            return None, has_amendment
        candidates.add(parsed)
    return (next(iter(candidates)) if len(candidates) == 1 else None), has_amendment


def resolve_admission_record_completion_time(
    row: Mapping[str, Any],
    *,
    structured_time: datetime | None,
    anchor_time: datetime | None,
    anchor_date: date | None,
) -> datetime | None:
    """结构化 record_time 缺失且回退时间被后期修正/保存刷新时，采信合法初始正文落款。"""

    if structured_time is None:
        return None
    if parse_authoritative_datetime(row.get("record_time")) is not None:
        return structured_time
    body_time, has_amendment = parse_initial_admission_body_record_time(row)
    if body_time is None or not (body_time < structured_time):
        return structured_time
    if anchor_time is not None and body_time < anchor_time:
        return structured_time
    if anchor_time is None and anchor_date is not None and body_time.date() < anchor_date:
        return structured_time
    record_dt = parse_authoritative_datetime(row.get("record_datetime"))
    submit_or_mod_times = {
        parsed
        for key in ("submit_time", "submit_datetime", "last_modified_datetime")
        if (parsed := parse_authoritative_datetime(row.get(key))) is not None
    }
    refreshed_by_later_save = (
        has_amendment
        or record_dt is None
        or structured_time in submit_or_mod_times
    )
    return body_time if refreshed_by_later_save else structured_time


def extract_document_events(rows: Sequence[Mapping[str, Any]]) -> tuple[DocumentEvent, ...]:
    return tuple(
        DocumentEvent(
            observed_time=parse_authoritative_datetime(
                authoritative_document_time_value(row)
            ),
            document_id=str(row.get("document_id") or "").strip() or None,
            row=row,
        )
        for row in rows
    )


def _unique_times(rows: Sequence[Mapping[str, Any]], *fields: str) -> tuple[datetime, ...]:
    return tuple(
        sorted(
            {
                parsed
                for row in rows
                for field in fields
                if (parsed := parse_authoritative_datetime(row.get(field))) is not None
            }
        )
    )


def extract_admission_anchor(
    *,
    registration_rows: Sequence[Mapping[str, Any]],
    admission_rows: Sequence[Mapping[str, Any]],
    discharge_rows: Sequence[Mapping[str, Any]],
    allow_date_fallback: bool,
) -> AdmissionAnchorFact:
    """按既有优先级抽取入院锚点，同一权威层出现多值时显式冲突。"""

    tiers = (
        (
            "inpat_registration",
            _unique_times(registration_rows, "admission_datetime", "admission_time"),
        ),
        ("admission_record", _unique_times(admission_rows, "admission_datetime", "admission_time")),
    )
    for source_key, candidates in tiers:
        if len(candidates) > 1:
            return AdmissionAnchorFact(
                state=AdmissionAnchorState.CONFLICT,
                source_key=source_key,
                candidate_count=len(candidates),
            )
        if candidates:
            return AdmissionAnchorFact(
                state=AdmissionAnchorState.EXACT,
                anchor_time=candidates[0],
                source_key=source_key,
                candidate_count=1,
            )

    if allow_date_fallback:
        dates = tuple(
            sorted(
                {
                    parsed
                    for row in discharge_rows
                    if (parsed := parse_authoritative_date(row.get("admission_date")))
                    is not None
                }
            )
        )
        if len(dates) > 1:
            return AdmissionAnchorFact(
                state=AdmissionAnchorState.CONFLICT,
                source_key="discharge_record",
                candidate_count=len(dates),
            )
        if dates:
            return AdmissionAnchorFact(
                state=AdmissionAnchorState.DATE_ONLY,
                anchor_date=dates[0],
                source_key="discharge_record",
                candidate_count=1,
            )
    return AdmissionAnchorFact(state=AdmissionAnchorState.MISSING)


def parse_rescue_end_time(value: Any) -> datetime | None:
    """标签整值保留精度与时区；多标签必须可核实为同一结束时刻。"""
    if not isinstance(value, str):
        return None
    candidates = set()
    for label in _RESCUE_END_LABEL_PATTERN.finditer(value):
        match = _RESCUE_END_VALUE_PATTERN.match(value, label.end())
        if match is None:
            return None
        normalized = match.group("value").replace("年", "-").replace("月", "-").replace("日", "").replace("T", " ")
        normalized = re.sub(r"([+-]\d{2})$", r"\1:00", normalized)
        parsed = None
        for date_format in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            for offset in ("%z", ""):
                try:
                    parsed = parse_authoritative_datetime(datetime.strptime(normalized, date_format + offset))
                    break
                except ValueError:
                    continue
            if parsed is not None:
                break
        if parsed is None:
            return None
        candidates.add(parsed)
    return next(iter(candidates)) if len(candidates) == 1 else None


def extract_rescue_events(rows: Sequence[Mapping[str, Any]]) -> tuple[RescueEvent, ...]:
    documents = extract_document_events(rows)
    return tuple(
        RescueEvent(
            rescue_end_time=parse_rescue_end_time(
                document.row.get("record_content")
                or document.row.get("content")
            ),
            document=document,
        )
        for document in documents
    )


def classify_course_round_role(
    row: Mapping[str, Any],
    *,
    source_key: str = "",
) -> CourseRoundRole:
    document_titles = tuple(
        re.sub(r"\s+", "", str(row.get(field) or "").strip())
        for field in ("document_title", "title")
    )
    author_title = str(row.get("author_title") or "").strip()
    role_text = " ".join((*document_titles, author_title))
    if any(marker in role_text for marker in _SENIOR_MARKERS):
        return CourseRoundRole.SENIOR
    if any(marker in role_text for marker in _ATTENDING_MARKERS):
        return CourseRoundRole.ATTENDING_OR_ABOVE
    body = str(row.get("record_content") or row.get("content") or "").strip()
    if _EXPLICIT_SENIOR_ROUND_BODY_PATTERN.search(body):
        return CourseRoundRole.SENIOR
    if is_generic_upper_physician_round(row, source_key=source_key):
        return CourseRoundRole.ATTENDING_OR_ABOVE
    if "查房" in role_text:
        return CourseRoundRole.AMBIGUOUS
    return CourseRoundRole.NONE


def is_generic_upper_physician_round(
    row: Mapping[str, Any],
    *,
    source_key: str = "",
) -> bool:
    """识别仅声明“上级医师”、但未声明具体职称的标准查房文书类型。"""

    document_titles = tuple(
        re.sub(r"\s+", "", str(row.get(field) or "").strip())
        for field in ("document_title", "title")
    )
    if (
        source_key.strip().lower() == "senior_course_record"
        and not any(document_titles)
    ):
        return True
    return any(title in _ATTENDING_OR_ABOVE_DOCUMENT_TITLES for title in document_titles)


def associate_timeliness_event(
    *,
    anchor_time: datetime,
    observed_event: DocumentEvent,
    threshold_hours: int,
) -> TimelinessAssociation | None:
    observed_time = observed_event.observed_time
    if observed_time is None:
        return None
    elapsed_hours = (observed_time - anchor_time).total_seconds() / 3600
    state = (
        "before"
        if elapsed_hours < 0
        else "within" if elapsed_hours <= threshold_hours else "late"
    )
    return TimelinessAssociation(
        state=state,
        elapsed_hours=elapsed_hours,
        overdue_hours=max(elapsed_hours - threshold_hours, 0),
        anchor_time=anchor_time,
        observed_event=observed_event,
    )


__all__ = [
    "AdmissionAnchorFact",
    "AdmissionAnchorState",
    "CourseRoundRole",
    "DocumentEvent",
    "RescueEvent",
    "TimelinessAssociation",
    "associate_timeliness_event",
    "classify_course_round_role",
    "is_generic_upper_physician_round",
    "extract_admission_anchor",
    "extract_document_events",
    "extract_rescue_events",
    "parse_authoritative_date",
    "parse_authoritative_datetime",
    "parse_initial_admission_body_record_time",
    "parse_rescue_end_time",
    "resolve_admission_record_completion_time",
]
