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

from .positive_evidence_admission import (
    document_validity_issue,
    has_substantive_clinical_content,
)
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
_ATTENDING_MARKERS = ("主治医师", "主治医生", "主治查房", "代主治医师", "代主治查房", "中级职称")
_SENIOR_MARKERS = (
    "副主任医师",
    "主任医师",
    "副主任医生",
    "主任医生",
    "副主任查房",
    "主任查房",
    "高级职称",
    "副高级",
    "正高级",
    "副高",
    "正高",
    "副教授",
    "教授",
    "科主任",
)
_RESIDENT_ONLY_MARKERS = ("住院医师", "住院医生", "规培医师", "实习医师")
_STRUCTURED_TITLE_FIELDS = (
    "author_title",
    "physician_title",
    "round_physician_title",
    "doctor_title",
    "title_level",
    "staff_title",
    "professional_title",
)
_STAFF_IDENTITY_FIELDS = (
    "author_id",
    "author_name",
    "physician_sign",
    "round_physician",
    "submitter_id",
    "submitter",
)
_SENIOR_TITLE_TOKEN_RE = r"(?:副主任医师|主任医师|副主任医生|主任医生|副教授|教授|科主任|副高级?|正高级?|高级职称)"
_ATTENDING_TITLE_TOKEN_RE = r"(?:主治医师|主治医生|代主治医师|中级职称)"
_PLANNED_OR_NEGATED_ROUND_PREFIX_RE = re.compile(
    r"(?:拟请|拟行|计划|待请|待|建议请|明日请|未进行|未完成|取消|请示|汇报)"
    r"[^。；;\n\r]{0,16}$"
)
_EXPLICIT_SENIOR_ROUND_BODY_PATTERN = re.compile(
    rf"(?:"
    rf"(?:[\u4e00-\u9fff·]{{1,5}}\s*[（(]?)?{_SENIOR_TITLE_TOKEN_RE}[）)]?\s*(?:[\u4e00-\u9fff·、与和及联合协同相关专业医师医生]{{0,16}}\s*)?(?:查房|首次查房|上级查房|看病人|检视患者)"
    rf"|(?:查房医师|查房医生|上级医师|上级医生|主任医师|副主任医师|查房者|审签医师|签字|签名)\s*[:：]\s*[^\n\r。；;]{{0,24}}{_SENIOR_TITLE_TOKEN_RE}"
    rf"|[\u4e00-\u9fff·]{{1,5}}\s*[（(]\s*{_SENIOR_TITLE_TOKEN_RE}\s*[）)]\s*(?:查房|审签|签字|签名|指导)"
    rf")"
)
_EXPLICIT_ATTENDING_ROUND_BODY_PATTERN = re.compile(
    rf"(?:"
    rf"(?:[\u4e00-\u9fff·]{{1,5}}\s*[（(]?)?{_ATTENDING_TITLE_TOKEN_RE}[）)]?\s*(?:[\u4e00-\u9fff·、与和及联合协同相关专业医师医生]{{0,16}}\s*)?(?:查房|首次查房|上级查房|看病人|检视患者)"
    rf"|(?:查房医师|查房医生|上级医师|上级医生|主治医师|查房者|审签医师|签字|签名)\s*[:：]\s*[^\n\r。；;]{{0,24}}{_ATTENDING_TITLE_TOKEN_RE}"
    rf"|[\u4e00-\u9fff·]{{1,5}}\s*[（(]\s*{_ATTENDING_TITLE_TOKEN_RE}\s*[）)]\s*(?:查房|审签|签字|签名|指导)"
    rf")"
)
_ATTENDING_OR_ABOVE_DOCUMENT_TITLES = frozenset(
    {
        "上级医师查房记录",
        "上级医师首次查房记录",
        "上级医生查房记录",
        "上级医生首次查房记录",
    }
)
_WARD_ROUND_EVENT_TIME_FIELDS = (
    "record_time",
    "record_datetime",
    "round_time",
    "round_datetime",
)
_BODY_EXPLICIT_ROUND_TIME_PATTERN = re.compile(
    r"(?:(?:查房时间|查房日期|记录时间)\s*[:：]\s*"
    r"(?P<labeled>"
    r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}(?:\s*日)?"
    r"\s+\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?"
    r")"
    r"|(?:^|[\r\n])\s*(?P<leading>"
    r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}(?:\s*日)?"
    r"\s+\d{1,2}\s*[:：]\s*\d{2}(?:\s*[:：]\s*\d{2})?"
    r")(?=\s*(?:[\u4e00-\u9fff]|查房|病程|患者|今|术|主任|副主任|主治|上级)))"
)
_RECALL_OR_RESUBMIT_FIELDS = (
    "recalled_datetime",
    "recall_datetime",
    "withdrawn_datetime",
    "resubmit_datetime",
    "resubmitted_datetime",
)
_REVISION_BOOL_FIELDS = (
    "is_revised",
    "is_recalled",
    "is_resubmitted",
    "submit_overwritten",
    "submit_time_overwritten",
)
_VERSION_FIELDS = (
    "version_no",
    "revision_no",
    "document_version",
)
_REVISION_STATUS_CUE_RE = re.compile(r"(?:修订|重提|撤回|退回|修改|补录|作废|草稿|暂存|待审|错误)")
_UNHEALTHY_SUBMIT_MATERIAL_STATES = frozenset({"held", "version_review", "conflict", "invalid"})
_TRUTHY_FLAG_STRINGS = frozenset({"true", "1", "yes", "y", "是"})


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


@dataclass(frozen=True)
class DocumentCompletionTimeResolution:
    """方案 B 文书完成时间解析结果（仅限文书完成类规则，严禁用于实际医疗事件时间）。"""

    completion_time: datetime | None
    time_basis: str  # "record" | "body_record" | "submit" | ""
    issue: str = ""


@dataclass(frozen=True)
class WardRoundTimeResolution:
    """查房专用时间解析结果：权威查房时间 -> 正文明确查房时间 -> 期内 submit_datetime 辅助。"""

    event_time: datetime | None
    time_basis: str  # "event" | "body" | "submit" | ""
    conflict: bool = False
    is_submit_fallback: bool = False


@dataclass(frozen=True)
class CourseRoundRoleDetail:
    """查房医师资质细粒度解析，用于落实 #07 B（区分已核实副高/主任、通用上级缺职称、仅主治）。"""

    role: CourseRoundRole
    is_generic_upper_without_title: bool = False
    is_confirmed_attending_only: bool = False
    title_source: str = ""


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


def _parse_cn_or_iso_datetime(raw_value: str) -> datetime | None:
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
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    return None


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_FLAG_STRINGS
    return False


def _version_indicates_revision(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value > 1
    if isinstance(value, float):
        return value > 1.0
    text = str(value).strip()
    if not text:
        return False
    if any(marker in text for marker in ("修订", "重提", "修改", "更正", "补录")):
        return True
    match = re.fullmatch(r"[vV]?(\d+)(?:\.(\d+))?", text)
    if match:
        major = int(match.group(1))
        minor = int(match.group(2) or 0)
        return major > 1 or (major == 1 and minor > 0)
    return False


def submit_datetime_revision_risk_issue(
    row: Mapping[str, Any],
    *,
    submit_dt: datetime,
) -> str:
    """方案 B 严格排除：后续修订覆写、撤回重提、错误版本、状态异常等不可确认首次提交语义的情形。"""
    if document_validity_issue(row):
        return "document_completion_time_missing"
    if str(row.get("validation_material_state") or "").strip().lower() in _UNHEALTHY_SUBMIT_MATERIAL_STATES:
        return "document_completion_time_missing"
    for field in _RECALL_OR_RESUBMIT_FIELDS:
        if str(row.get(field) or "").strip():
            return "document_completion_time_missing"
    for field in _REVISION_BOOL_FIELDS:
        if _is_truthy_flag(row.get(field)):
            return "document_completion_time_missing"
    rev_count = row.get("revision_count")
    if isinstance(rev_count, int) and not isinstance(rev_count, bool) and rev_count > 0:
        return "document_completion_time_missing"
    for field in _VERSION_FIELDS:
        if _version_indicates_revision(row.get(field)):
            return "document_completion_time_missing"
    for field in ("document_status", "documentstatus"):
        raw_status = str(row.get(field) or "").strip()
        if raw_status and _REVISION_STATUS_CUE_RE.search(raw_status):
            return "document_completion_time_missing"
    for initial_field in ("first_submit_datetime", "initial_submit_datetime", "first_submit_time"):
        initial_dt = parse_authoritative_datetime(row.get(initial_field))
        if initial_dt is not None and initial_dt < submit_dt:
            return "document_completion_time_missing"
    # 若存在后期修订段且 submit_datetime 与 last_modified_datetime 一致，说明提交时间可能已被后期修订刷新。
    last_mod = parse_authoritative_datetime(
        row.get("last_modified_datetime") or row.get("last_modified_time")
    )
    body = str(row.get("record_content") or row.get("content") or "")
    if last_mod is not None and last_mod == submit_dt:
        if _POST_ADMISSION_AMENDMENT_SECTION_PATTERN.search(body):
            return "document_completion_time_missing"
        created_dt = parse_authoritative_datetime(
            row.get("create_datetime") or row.get("created_at")
        )
        if created_dt is not None and (submit_dt - created_dt).total_seconds() > 3600 and any(
            marker in body for marker in ("修订", "补录", "更正诊断", "修正诊断")
        ):
            return "document_completion_time_missing"
    return ""


def resolve_document_completion_time_scheme_b(
    row: Mapping[str, Any],
    *,
    allow_body_record_time: bool = False,
) -> DocumentCompletionTimeResolution:
    """工作包 A 方案 B：文书完成时间对称判定解析器。

    优先级：
    1. 权威记录时间（record_time / record_datetime），多值不一致直接报 authoritative_time_conflict；
    2. 可选正文明确落款「记录时间」（allow_body_record_time=True）；
    3. 有效首次提交时间（submit_time / submit_datetime），严格排除修订覆写、撤回重提、错误版本、
       状态异常与明确时间冲突；严禁用 last_modified_datetime 替代首次提交时间。
    """
    record_raws = [
        row[key]
        for key in ("record_time", "record_datetime")
        if row.get(key) is not None and str(row[key]).strip()
    ]
    if record_raws:
        parsed_records = {parse_authoritative_datetime(value) for value in record_raws}
        if None in parsed_records:
            return DocumentCompletionTimeResolution(None, "", "authoritative_time_missing")
        if len(parsed_records) > 1:
            return DocumentCompletionTimeResolution(None, "", "authoritative_time_conflict")
        return DocumentCompletionTimeResolution(parsed_records.pop(), "record", "")

    if allow_body_record_time:
        body = str(row.get("record_content") or row.get("content") or "")
        if "记录时间" in body:
            body_times: set[datetime] = set()
            for match in _INITIAL_RECORD_TIME_LABEL_PATTERN.finditer(body):
                parsed_body = _parse_cn_or_iso_datetime(match.group("value"))
                if parsed_body is not None:
                    body_times.add(parsed_body)
            if len(body_times) > 1:
                return DocumentCompletionTimeResolution(None, "", "authoritative_time_conflict")
            if len(body_times) == 1:
                return DocumentCompletionTimeResolution(body_times.pop(), "body_record", "")

    submit_raws = [
        row[key]
        for key in ("submit_time", "submit_datetime")
        if row.get(key) is not None and str(row[key]).strip()
    ]
    if not submit_raws:
        return DocumentCompletionTimeResolution(None, "", "authoritative_time_missing")
    parsed_submits = {parse_authoritative_datetime(value) for value in submit_raws}
    if None in parsed_submits:
        return DocumentCompletionTimeResolution(None, "", "authoritative_time_missing")
    if len(parsed_submits) > 1:
        return DocumentCompletionTimeResolution(None, "", "authoritative_time_conflict")
    submit_dt = parsed_submits.pop()
    assert submit_dt is not None
    risk_issue = submit_datetime_revision_risk_issue(row, submit_dt=submit_dt)
    if risk_issue:
        return DocumentCompletionTimeResolution(None, "", risk_issue)
    return DocumentCompletionTimeResolution(submit_dt, "submit", "")


def parse_explicit_body_round_times(row: Mapping[str, Any]) -> set[datetime]:
    """解析查房记录正文明确记载的查房/记录时间（如「查房时间：YYYY-MM-DD HH:MM」或行首查房时间戳）。"""
    body = str(row.get("record_content") or row.get("content") or "")
    if not body.strip():
        return set()
    parsed: set[datetime] = set()
    for match in _BODY_EXPLICIT_ROUND_TIME_PATTERN.finditer(body):
        raw_val = match.group("labeled") or match.group("leading")
        if not raw_val:
            continue
        dt = _parse_cn_or_iso_datetime(raw_val)
        if dt is not None:
            parsed.add(dt)
    return parsed


def resolve_ward_round_time(row: Mapping[str, Any]) -> WardRoundTimeResolution:
    """查房专用时间解析器（#07 B）：权威查房时间 -> 正文明确查房时间 -> 期内 submit_datetime 辅助。

    注意：当 time_basis == 'submit'（is_submit_fallback=True）时，调用方只能将其用于期内合规辅助，
    绝不得在 submit_datetime > deadline 时据此判定查房超时违规。
    """
    event_raws = [
        row[key]
        for key in _WARD_ROUND_EVENT_TIME_FIELDS
        if row.get(key) is not None and str(row[key]).strip()
    ]
    if event_raws:
        parsed_events = {parse_authoritative_datetime(val) for val in event_raws}
        if None in parsed_events:
            return WardRoundTimeResolution(None, "", conflict=False, is_submit_fallback=False)
        if len(parsed_events) > 1:
            return WardRoundTimeResolution(None, "", conflict=True, is_submit_fallback=False)
        return WardRoundTimeResolution(parsed_events.pop(), "event", conflict=False, is_submit_fallback=False)

    body_times = parse_explicit_body_round_times(row)
    if len(body_times) > 1:
        return WardRoundTimeResolution(None, "", conflict=True, is_submit_fallback=False)
    if len(body_times) == 1:
        return WardRoundTimeResolution(body_times.pop(), "body", conflict=False, is_submit_fallback=False)

    submit_raws = [
        row[key]
        for key in ("submit_time", "submit_datetime")
        if row.get(key) is not None and str(row[key]).strip()
    ]
    if not submit_raws:
        return WardRoundTimeResolution(None, "", conflict=False, is_submit_fallback=False)
    parsed_submits = {parse_authoritative_datetime(val) for val in submit_raws}
    if None in parsed_submits:
        return WardRoundTimeResolution(None, "", conflict=False, is_submit_fallback=False)
    if len(parsed_submits) > 1:
        return WardRoundTimeResolution(None, "", conflict=True, is_submit_fallback=False)
    submit_dt = parsed_submits.pop()
    assert submit_dt is not None
    if submit_datetime_revision_risk_issue(row, submit_dt=submit_dt):
        return WardRoundTimeResolution(None, "", conflict=False, is_submit_fallback=False)
    return WardRoundTimeResolution(submit_dt, "submit", conflict=False, is_submit_fallback=True)


def _body_pattern_unnegated_match(pattern: re.Pattern[str], body: str) -> bool:
    for match in pattern.finditer(body):
        prefix = body[max(0, match.start() - 24) : match.start()]
        if _PLANNED_OR_NEGATED_ROUND_PREFIX_RE.search(prefix):
            continue
        return True
    return False


def classify_course_round_role_detail(
    row: Mapping[str, Any],
    *,
    source_key: str = "",
    staff_roster: Mapping[str, str] | None = None,
) -> CourseRoundRoleDetail:
    """细粒度解析查房医师职称（落实 #07 B）：
    - 依次核实文书标题、正式职称字段、人员名册（如有）、正文及签名中的明确副高/主任或主治资质；
    - 通用“上级医师查房记录”缺少具体职称时，标记 is_generic_upper_without_title=True，
      可用于 02-01-01（主治及以上）但绝不得直接判满足 02-01-02（72h 副高/主任及以上）。
    """
    document_titles = tuple(
        re.sub(r"\s+", "", str(row.get(field) or "").strip())
        for field in ("document_title", "title")
    )
    structured_titles = tuple(
        str(row.get(field) or "").strip()
        for field in _STRUCTURED_TITLE_FIELDS
        if str(row.get(field) or "").strip()
    )
    roster_titles: list[str] = []
    if staff_roster:
        for id_field in _STAFF_IDENTITY_FIELDS:
            key = str(row.get(id_field) or "").strip()
            if key and key in staff_roster and str(staff_roster[key]).strip():
                roster_titles.append(str(staff_roster[key]).strip())

    header_and_structured = " ".join((*document_titles, *structured_titles, *roster_titles))
    if any(marker in header_and_structured for marker in _SENIOR_MARKERS):
        return CourseRoundRoleDetail(
            role=CourseRoundRole.SENIOR,
            is_generic_upper_without_title=False,
            is_confirmed_attending_only=False,
            title_source="structured_or_title",
        )

    body = str(row.get("record_content") or row.get("content") or "").strip()
    if body and _body_pattern_unnegated_match(_EXPLICIT_SENIOR_ROUND_BODY_PATTERN, body):
        return CourseRoundRoleDetail(
            role=CourseRoundRole.SENIOR,
            is_generic_upper_without_title=False,
            is_confirmed_attending_only=False,
            title_source="body",
        )

    if any(marker in header_and_structured for marker in _ATTENDING_MARKERS):
        return CourseRoundRoleDetail(
            role=CourseRoundRole.ATTENDING_OR_ABOVE,
            is_generic_upper_without_title=False,
            is_confirmed_attending_only=True,
            title_source="structured_or_title",
        )
    if body and _body_pattern_unnegated_match(_EXPLICIT_ATTENDING_ROUND_BODY_PATTERN, body):
        return CourseRoundRoleDetail(
            role=CourseRoundRole.ATTENDING_OR_ABOVE,
            is_generic_upper_without_title=False,
            is_confirmed_attending_only=True,
            title_source="body",
        )

    if any(marker in header_and_structured for marker in _RESIDENT_ONLY_MARKERS):
        return CourseRoundRoleDetail(
            role=CourseRoundRole.NONE,
            is_generic_upper_without_title=False,
            is_confirmed_attending_only=False,
            title_source="resident",
        )

    if is_generic_upper_physician_round(row, source_key=source_key):
        return CourseRoundRoleDetail(
            role=CourseRoundRole.ATTENDING_OR_ABOVE,
            is_generic_upper_without_title=True,
            is_confirmed_attending_only=False,
            title_source="generic_upper_title",
        )
    if "查房" in " ".join(document_titles):
        return CourseRoundRoleDetail(
            role=CourseRoundRole.AMBIGUOUS,
            is_generic_upper_without_title=False,
            is_confirmed_attending_only=False,
            title_source="ambiguous_title",
        )
    return CourseRoundRoleDetail(role=CourseRoundRole.NONE)


def classify_course_round_role(
    row: Mapping[str, Any],
    *,
    source_key: str = "",
    staff_roster: Mapping[str, str] | None = None,
) -> CourseRoundRole:
    return classify_course_round_role_detail(
        row,
        source_key=source_key,
        staff_roster=staff_roster,
    ).role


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
    "CourseRoundRoleDetail",
    "DocumentCompletionTimeResolution",
    "DocumentEvent",
    "RescueEvent",
    "TimelinessAssociation",
    "WardRoundTimeResolution",
    "associate_timeliness_event",
    "classify_course_round_role",
    "classify_course_round_role_detail",
    "is_generic_upper_physician_round",
    "extract_admission_anchor",
    "extract_document_events",
    "extract_rescue_events",
    "parse_authoritative_date",
    "parse_authoritative_datetime",
    "parse_explicit_body_round_times",
    "parse_initial_admission_body_record_time",
    "parse_rescue_end_time",
    "resolve_admission_record_completion_time",
    "resolve_document_completion_time_scheme_b",
    "resolve_ward_round_time",
    "submit_datetime_revision_risk_issue",
]
