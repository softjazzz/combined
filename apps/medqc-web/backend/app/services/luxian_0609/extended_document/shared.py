"""扩展文书规则共用的基础值与权威时间读取。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import re
from typing import Any, Literal, Mapping
from zoneinfo import ZoneInfo

from ..source_evidence_reader import authoritative_document_time_value
from app.services.document_assembly.signatures import course_physician_signatures


_LX0609_HOSPITAL_TIMEZONE = ZoneInfo("Asia/Shanghai")
_ISO_DATE_068_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SENIOR_ROUND_BUSINESS_TIME_FIELDS = (
    "record_time",
    "record_datetime",
    "round_time",
    "round_datetime",
)
_DAILY_COURSE_BUSINESS_TIME_FIELDS = (
    "record_time",
    "record_datetime",
)
_SENIOR_ROUND_SUBMIT_TIME_PROXY_FIELDS_068 = (
    "submit_datetime",
    "submit_time",
)
_PURE_SIGNATURE_OR_SHELL_LINE_068_RE = re.compile(
    r"^(?:"
    r"(?:(?:首次|日常|日常查房|术后首次|术后|出院前)?病程记录|"
    r"(?:(?:上级|主治|住院|副主任|主任)(?:医师|医生)?)?查房记录|"
    r"查房内容|记录内容|记录时间|查房时间)[:：]?"
    r"(?:\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?)?"
    r"|(?:(?:上级|主治|住院|副主任|主任|查房)?(?:医生|医师)|记录人)签名[:：]?"
    r"(?:[\u4e00-\u9fff·]{1,6}(?:(?:副主任|主任|主治|住院)?(?:医师|医生))?)?"
    r"|[:：\-—/\\]+"
    r")$"
)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(_LX0609_HOSPITAL_TIMEZONE).replace(tzinfo=None)
        return value
    text = _clean(value)
    if not text:
        return None
    normalized = text.replace("T", " ").replace("Z", "+00:00")
    # Python 3.10 fromisoformat 不接受两位数 (+00/+08) 或紧凑四位数 (+0800) 时区偏移。
    normalized = re.sub(r"([+-]\d{2})$", r"\1:00", normalized)
    normalized = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", normalized)
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(_LX0609_HOSPITAL_TIMEZONE).replace(tzinfo=None)
    return parsed


def _parse_strict_business_datetime_068(value: Any) -> datetime | None:
    """068 专用：仅接受精确到时分的权威业务时间，并统一转换至 Asia/Shanghai 无时区时间。"""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(_LX0609_HOSPITAL_TIMEZONE).replace(tzinfo=None)
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or not re.search(r"\d{1,2}:\d{2}", text):
        return None
    return _parse_datetime(text)


def expected_068_window_dates(discharge_dt: Any) -> tuple[str, str] | None:
    """严格基于权威出院时间（Asia/Shanghai）生成 D-1、D0 两自然日窗口。"""
    if isinstance(discharge_dt, date) and not isinstance(discharge_dt, datetime):
        d0 = discharge_dt
    else:
        parsed = _parse_datetime(discharge_dt)
        if parsed is not None:
            d0 = parsed.date()
        else:
            raw = _clean(discharge_dt)
            if not _ISO_DATE_068_RE.fullmatch(raw):
                return None
            try:
                d0 = date.fromisoformat(raw)
            except ValueError:
                return None
    return ((d0 - timedelta(days=1)).isoformat(), d0.isoformat())


def resolve_senior_round_event_time_strict(row: Mapping[str, Any]) -> datetime | None:
    """068 上级医师查房权威业务时间解析（Asia/Shanghai）：
    仅接受 record_time / record_datetime / round_time / round_datetime；
    严禁将 submit_time / submit_datetime / last_modified_datetime / update_time 等技术时间冒充实际查房时间；
    若高优先级业务时间字段非空但格式非法，直接返回 None，不静默回退。
    """
    for field in _SENIOR_ROUND_BUSINESS_TIME_FIELDS:
        raw = row.get(field)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        return _parse_strict_business_datetime_068(raw)
    return None


def resolve_predischarge_course_business_time_068(
    source_key: str,
    row: Mapping[str, Any],
) -> datetime | None:
    """068 统一病程业务时间解析（Asia/Shanghai）：
    - senior_course_record：仅接受权威查房业务时间，绝不回退 submit/update/last_modified；
    - daily_course_record：仅接受 record_time / record_datetime，绝不回退 submit/update/last_modified。
    """
    if source_key == "senior_course_record":
        return resolve_senior_round_event_time_strict(row)
    for field in _DAILY_COURSE_BUSINESS_TIME_FIELDS:
        raw = row.get(field)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        return _parse_strict_business_datetime_068(raw)
    return None


def resolve_predischarge_course_evaluation_time_068(
    source_key: str,
    row: Mapping[str, Any],
) -> tuple[datetime | None, Literal["business_time", "submit_time_proxy", "missing"]]:
    """068 专用评估时间解析（方案 B，仅限 LX0609-08-02-02）：
    1. 真实业务时间字段始终优先；任一真实业务时间字段非空时，合法即返回 ("business_time")，
       非法/格式缺失（如纯日期无时分）直接返回 (None, "missing")，绝不静默回退 submit_datetime；
    2. 仅当 source_key == "senior_course_record" 且全部真实业务时间字段均为空时，
       才按院方确认方案 B 使用 submit_datetime（次选 submit_time）作为评估代理时间，
       返回 (dt, "submit_time_proxy")，绝不使用 last_modified_datetime / update_time；
    3. daily_course_record 严禁使用 submit_datetime 代理。
    """
    business_fields = (
        _SENIOR_ROUND_BUSINESS_TIME_FIELDS
        if source_key == "senior_course_record"
        else _DAILY_COURSE_BUSINESS_TIME_FIELDS
    )
    for field in business_fields:
        raw = row.get(field)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        parsed = _parse_strict_business_datetime_068(raw)
        if parsed is not None:
            return parsed, "business_time"
        return None, "missing"

    if source_key == "senior_course_record":
        for field in _SENIOR_ROUND_SUBMIT_TIME_PROXY_FIELDS_068:
            raw = row.get(field)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                continue
            parsed = _parse_strict_business_datetime_068(raw)
            if parsed is not None:
                return parsed, "submit_time_proxy"
            return None, "missing"

    return None, "missing"


def has_substantive_course_body_068(row: Mapping[str, Any]) -> bool:
    """068 专用实质正文检查：排除空正文、纯标题、纯时间头与纯签名行（含上级医师签名）。"""
    body = _clean(row.get("record_content"))
    if not body:
        return False
    for line in body.splitlines():
        compact = "".join(line.split())
        if not compact:
            continue
        if _PURE_SIGNATURE_OR_SHELL_LINE_068_RE.fullmatch(compact):
            continue
        return True
    return False


def _row_time(row: Mapping[str, Any]) -> datetime | None:
    value = authoritative_document_time_value(row)
    return _parse_datetime(
        value
        or row.get("death_datetime")
        or row.get("death_time")
        or row.get("discharge_datetime")
        or row.get("discharge_time")
    )


def course_record_signer(row: Mapping[str, Any]) -> str:
    """结构化签名优先，否则读取正文末尾唯一、明确的医师签名。

    提交人可能是代录人员，不是签名成立的前置条件。只接受独立签名栏的
    单一姓名，不能从正文提及、上级签名或多人未分角色的签名中猜测记录医师。
    """

    names = course_physician_signatures(row)
    return names[0] if len(names) == 1 else ""


def row_time_upper_bound(row: Mapping[str, Any]) -> datetime | None:
    """无权威记录时间时，以最后修改时间作为记录时间的上限（记录不晚于最后修改）。

    只用于证明文书“不可能落在某窗口内”，不能当作记录时间参与时效判断。
    """

    if _row_time(row) is not None:
        return None
    return _parse_datetime(row.get("last_modified_datetime"))


# 院方确认（2026-10-22）：长临标识 0=临时、1=长期；本地历史数据多以中文存储。
_TEMPORARY_ORDER_MARKERS = frozenset({"0", "临时"})
_LONG_TERM_ORDER_MARKERS = frozenset({"1", "长期"})


def order_repeat_kind(row: Mapping[str, Any]) -> str | None:
    """医嘱长临类型：temporary / long_term；标识缺失或无法识别返回 None。"""

    value = _clean(row.get("repeat_indicator"))
    if value in _TEMPORARY_ORDER_MARKERS:
        return "temporary"
    if value in _LONG_TERM_ORDER_MARKERS:
        return "long_term"
    return None
