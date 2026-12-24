"""公共检验趋势计算、六维强校验、三层语义判定与否定语义保护模块。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from .formatter import (
    format_numeric_change,
    format_reference_shift,
    format_signed_decimal,
    format_trend_insertion,
)
from .normalizer import (
    NormalizedLabItem,
    is_remark_item,
    normalize_lab_item,
    normalize_specimen,
    normalize_unit,
)

_HOSPITAL_TZ = ZoneInfo("Asia/Shanghai")

_LAB_DOC_TYPES: frozenset[str] = frozenset(
    {
        "labtest_item_report",
        "lab_item_report",
        "lab_report",
        "labtest_report",
    }
)
_MASTER_DOC_TYPES: frozenset[str] = frozenset({"labtest_master"})

_INVALID_STATUSES: frozenset[str] = frozenset(
    {
        "作废",
        "已作废",
        "作废报告",
        "作废重发",
        "撤销",
        "已撤销",
        "取消",
        "已取消",
        "草稿",
        "未审核",
        "待审核",
        "未发布",
        "未复核",
        "已退回",
        "退回",
        "删除",
        "已删除",
        "无效",
        "旧版",
        "已替代",
        "invalid",
        "void",
        "cancelled",
        "canceled",
        "draft",
        "unaudited",
        "unverified",
        "deleted",
        "revoked",
        "superseded",
    }
)
_TRUE_STRINGS: frozenset[str] = frozenset({"1", "true", "yes", "y", "是"})

_HIGH_FLAGS: frozenset[str] = frozenset(
    {"H", "HH", "HIGH", "高", "偏高", "↑", "↑↑", "危急高", "极高", "高于参考值"}
)
_LOW_FLAGS: frozenset[str] = frozenset(
    {"L", "LL", "LOW", "低", "偏低", "↓", "↓↓", "危急低", "极低", "低于参考值"}
)
_ABNORMAL_OTHER_FLAGS: frozenset[str] = frozenset(
    {"A", "ABNORMAL", "异常", "阳性", "+", "++", "+++", "++++", "危急", "危急值", "P", "POS", "POSITIVE"}
)
_NORMAL_FLAGS: frozenset[str] = frozenset(
    {"N", "NORMAL", "正常", "阴性", "-", "NEG", "NEGATIVE", "未见异常"}
)

_INEQUALITY_RE = re.compile(r"^\s*(?:<=|>=|≤|≥|<|>|＜|＞)\s*[-+]?\d")
_PURE_NUMERIC_RE = re.compile(r"^\s*([-+]?\d+(?:\.\d+)?)\s*(?:[%％])?\s*$")
_QUAL_POSITIVE_RE = re.compile(r"(?<![未非无])阳性|(?<![未无不])(?:检出|查见)|^\+{1,4}$")
_QUAL_NEGATIVE_RE = re.compile(r"^(?:阴性|未检出|未见|未查见|正常|-+)$")

_REF_INTERVAL_RE = re.compile(
    r"([-+]?\d+(?:\.\d+)?)\s*(?:[-~～—–]|至)\s*([-+]?\d+(?:\.\d+)?)"
)
_REF_UPPER_RE = re.compile(r"^\s*(?:<=|≤|<|＜)\s*([-+]?\d+(?:\.\d+)?)")
_REF_LOWER_RE = re.compile(r"^\s*(?:>=|≥|>|＞)\s*([-+]?\d+(?:\.\d+)?)")
_TZ_SHORT_OFFSET_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)([+-]\d{2})$"
)
_DATETIME_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d %H:%M:%S",
    "%Y.%m.%d",
)


@dataclass(frozen=True)
class _ParsedPoint:
    item: NormalizedLabItem
    raw_name: str
    specimen: str
    unit: str
    value_raw: str
    value_num: Decimal | None
    value_kind: str  # "numeric" | "inequality" | "qualitative"
    dt: datetime
    time_str: str
    reference_range: str
    abnormal_indicator: str
    status: str  # "low" | "high" | "normal" | "abnormal" | "unknown"
    is_abnormal: bool
    document_id: str
    source_title: str
    test_id: str
    version_rank: tuple[int, str, int]
    specimen_status: str = "confirmed"  # "confirmed" | "unspecified" | "conflict"
    detail_specimen: str = ""
    master_specimens: tuple[str, ...] = ()


def _pick(doc: Mapping[str, Any], raw: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in raw and raw.get(key) is not None and str(raw.get(key)).strip() != "":
            return raw.get(key)
        if key in doc and doc.get(key) is not None and str(doc.get(key)).strip() != "":
            return doc.get(key)
    return None


def _pick_str(doc: Mapping[str, Any], raw: Mapping[str, Any], *keys: str) -> str:
    val = _pick(doc, raw, *keys)
    return str(val).strip() if val is not None else ""


def _parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(_HOSPITAL_TZ).replace(tzinfo=None)
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("年", "-").replace("月", "-").replace("日", "")
    short_offset = _TZ_SHORT_OFFSET_RE.match(text)
    if short_offset:
        text = f"{short_offset.group(1)}{short_offset.group(2)}:00"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(_HOSPITAL_TZ).replace(tzinfo=None)
        return parsed
    except ValueError:
        pass
    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _format_time(dt: datetime, raw_value: Any) -> str:
    if isinstance(raw_value, date) and not isinstance(raw_value, datetime):
        return dt.strftime("%Y-%m-%d")
    raw_str = str(raw_value or "").strip()
    if len(raw_str) == 10 and dt.hour == 0 and dt.minute == 0 and dt.second == 0:
        return dt.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _is_valid_audited_record(doc: Mapping[str, Any], raw: Mapping[str, Any]) -> bool:
    """排除作废、删除、未审核、被替代或不可用记录。"""
    for src in (doc, raw):
        if src.get("material_selected") is False or src.get("material_rule_usable") is False:
            return False
        if src.get("is_valid") is False or src.get("valid") is False:
            return False
        for flag_key in ("is_deleted", "deleted", "is_superseded", "superseded", "is_void"):
            val = src.get(flag_key)
            if val is True or str(val or "").strip().lower() in _TRUE_STRINGS:
                return False
        for status_key in (
            "report_status",
            "document_status",
            "documentstatus",
            "exam_result_status",
            "audit_status",
            "review_status",
            "status",
        ):
            status_val = str(src.get(status_key) or "").strip()
            if not status_val:
                continue
            if status_val in _INVALID_STATUSES or status_val.lower() in _INVALID_STATUSES:
                return False
    return True


def _is_lab_document(doc: Mapping[str, Any], raw: Mapping[str, Any]) -> bool:
    doc_type = _pick_str(doc, raw, "document_type", "doc_type", "type", "source_table").lower()
    if doc_type in _MASTER_DOC_TYPES:
        return False
    if doc_type:
        return doc_type in _LAB_DOC_TYPES
    # 允许无 doc_type 的扁平检验行直接进入，只要具备检验项目与结果字段
    has_item = bool(_pick_str(doc, raw, "item_name", "test_item_name", "item_cn_name", "item_abbreviation", "item_code"))
    has_result = bool(_pick_str(doc, raw, "result", "value", "value_raw", "item_value", "lab_result", "test_result"))
    return has_item and has_result


def _parse_value(value_raw: str) -> tuple[Decimal | None, str]:
    text = value_raw.strip()
    if not text:
        return None, "qualitative"
    if _INEQUALITY_RE.match(text):
        return None, "inequality"
    match = _PURE_NUMERIC_RE.fullmatch(text)
    if match:
        try:
            return Decimal(match.group(1)), "numeric"
        except InvalidOperation:
            return None, "qualitative"
    return None, "qualitative"


def _parse_reference_bounds(ref_range: str) -> tuple[Decimal | None, Decimal | None]:
    text = str(ref_range or "").strip()
    if not text:
        return None, None
    interval = _REF_INTERVAL_RE.search(text)
    if interval:
        try:
            lo = Decimal(interval.group(1))
            hi = Decimal(interval.group(2))
            return (lo, hi) if lo <= hi else (hi, lo)
        except InvalidOperation:
            return None, None
    upper = _REF_UPPER_RE.match(text)
    if upper:
        try:
            return None, Decimal(upper.group(1))
        except InvalidOperation:
            return None, None
    lower = _REF_LOWER_RE.match(text)
    if lower:
        try:
            return Decimal(lower.group(1)), None
        except InvalidOperation:
            return None, None
    return None, None


def _normalize_reference_signature(ref_range: str) -> str:
    text = str(ref_range or "").strip()
    if not text:
        return ""
    lo, hi = _parse_reference_bounds(text)
    if lo is not None or hi is not None:
        lo_s = str(lo.normalize()) if lo is not None else ""
        hi_s = str(hi.normalize()) if hi is not None else ""
        return f"BOUNDS:{lo_s}..{hi_s}"
    normalized = (
        re.sub(r"\s+", "", text)
        .replace("~", "-")
        .replace("～", "-")
        .replace("—", "-")
        .replace("–", "-")
        .replace("＜", "<")
        .replace("＞", ">")
        .replace("≤", "<=")
        .replace("≥", ">=")
    )
    return normalized


def _classify_point_status(
    abnormal_indicator: str,
    value_num: Decimal | None,
    value_raw: str,
    reference_range: str,
) -> str:
    flag = abnormal_indicator.strip()
    flag_upper = flag.upper()
    if flag in _HIGH_FLAGS or flag_upper in _HIGH_FLAGS:
        return "high"
    if flag in _LOW_FLAGS or flag_upper in _LOW_FLAGS:
        return "low"
    if flag in _ABNORMAL_OTHER_FLAGS or flag_upper in _ABNORMAL_OTHER_FLAGS:
        return "abnormal"
    if flag in _NORMAL_FLAGS or flag_upper in _NORMAL_FLAGS:
        return "normal"

    if value_num is not None and reference_range:
        lo, hi = _parse_reference_bounds(reference_range)
        if lo is not None and value_num < lo:
            return "low"
        if hi is not None and value_num > hi:
            return "high"
        if lo is not None or hi is not None:
            return "normal"

    if value_num is None and value_raw:
        if _QUAL_POSITIVE_RE.search(value_raw.strip()):
            return "abnormal"
        if _QUAL_NEGATIVE_RE.fullmatch(value_raw.strip()):
            return "normal"

    return "unknown"


def _extract_version_rank(doc: Mapping[str, Any], raw: Mapping[str, Any], seq_idx: int) -> tuple[int, str, int]:
    """构建同报告/同时间版本排序键（显式版本号 > 审核/更新时间 > 出现顺序）。"""
    ver_num = 0
    for key in ("version", "report_version", "revision", "version_no"):
        val = _pick(doc, raw, key)
        if val is not None:
            match = re.search(r"\d+", str(val))
            if match:
                ver_num = int(match.group(0))
                break
    audit_ts = ""
    for key in ("review_datetime", "audit_time", "verify_time", "last_modified_datetime", "update_time", "submit_datetime"):
        dt = _parse_datetime(_pick(doc, raw, key))
        if dt is not None:
            audit_ts = dt.isoformat(timespec="seconds")
            break
    return (ver_num, audit_ts, seq_idx)


def _determine_clinical_direction(
    first_pt: _ParsedPoint,
    last_pt: _ParsedPoint,
    *,
    point_count: int,
    has_same_time_conflict: bool,
) -> str:
    """综合参考区间状态与数值方向判定临床方向，严格杜绝极性误标。"""
    if point_count <= 1 or has_same_time_conflict:
        return "仅展示原值"
    if first_pt.value_kind != "numeric" or last_pt.value_kind != "numeric":
        return "仅展示原值"
    if first_pt.value_num is None or last_pt.value_num is None or first_pt.value_num == 0:
        return "仅展示原值"

    s1, s2 = first_pt.status, last_pt.status
    delta = last_pt.value_num - first_pt.value_num

    # 异常 -> 正常
    if s1 == "low" and s2 == "normal":
        return "回升至正常"
    if s1 == "high" and s2 == "normal":
        return "下降至正常"
    if s1 == "abnormal" and s2 == "normal":
        return "改善"

    # 正常 -> 异常 / 正常 -> 正常
    if s1 == "normal" and s2 in ("low", "high", "abnormal"):
        return "新发异常"
    if s1 == "normal" and s2 == "normal":
        return "稳定"

    # 持续偏低：数值升高向正常靠拢为改善，继续降低为加重
    if s1 == "low" and s2 == "low":
        if delta > 0:
            return "改善"
        if delta < 0:
            return "加重"
        return "持续异常"

    # 持续偏高：数值下降向正常靠拢为改善，继续升高为加重
    if s1 == "high" and s2 == "high":
        if delta < 0:
            return "改善"
        if delta > 0:
            return "加重"
        return "持续异常"

    # 偏低 <-> 偏高极性翻转或一般持续异常
    if s1 in ("low", "high", "abnormal") and s2 in ("low", "high", "abnormal"):
        return "持续异常"

    # 参考状态未知
    if delta == 0:
        return "稳定"
    return "仅展示原值"


def _resolve_version_conflicts(points: list[_ParsedPoint]) -> tuple[list[_ParsedPoint], bool]:
    """按 test_id 或同刻版本元数据保留最新有效审核版本，无法区分的同刻不同值标记冲突。"""
    # 1) 同 test_id + 同项目不同版本，保留 version_rank 最高者
    by_test_id: dict[str, list[_ParsedPoint]] = defaultdict(list)
    without_test_id: list[_ParsedPoint] = []
    for pt in points:
        if pt.test_id:
            by_test_id[pt.test_id].append(pt)
        else:
            without_test_id.append(pt)

    deduped: list[_ParsedPoint] = list(without_test_id)
    for group in by_test_id.values():
        if len(group) == 1:
            deduped.append(group[0])
        else:
            best = max(group, key=lambda p: (p.version_rank[0], p.version_rank[1], p.dt, p.version_rank[2]))
            deduped.append(best)

    # 2) 按时间分组处理同时间点多条记录
    by_time: dict[datetime, list[_ParsedPoint]] = defaultdict(list)
    for pt in deduped:
        by_time[pt.dt].append(pt)

    resolved: list[_ParsedPoint] = []
    has_unresolved_same_time_conflict = False
    for dt in sorted(by_time.keys()):
        same_time = by_time[dt]
        if len(same_time) == 1:
            resolved.append(same_time[0])
            continue
        unique_values = {p.value_raw for p in same_time}
        if len(unique_values) == 1:
            best = max(same_time, key=lambda p: p.version_rank)
            resolved.append(best)
            continue
        # 存在同时间点不同结果：仅当有显式版本号或审核/更新时间区分时取最新版
        explicit_meta = {(p.version_rank[0], p.version_rank[1]) for p in same_time}
        has_ordering_meta = any(ver > 0 or bool(ts) for ver, ts in explicit_meta) and len(explicit_meta) > 1
        if has_ordering_meta:
            best = max(same_time, key=lambda p: (p.version_rank[0], p.version_rank[1], p.version_rank[2]))
            resolved.append(best)
        else:
            has_unresolved_same_time_conflict = True
            resolved.extend(sorted(same_time, key=lambda p: (p.value_raw, p.document_id)))

    return resolved, has_unresolved_same_time_conflict


def _evaluate_pair_comparison(
    first_pt: _ParsedPoint,
    last_pt: _ParsedPoint,
    *,
    unit: str,
    point_count: int,
    specimen_conflict: bool,
    missing_comparability: bool,
    has_same_time_conflict: bool,
) -> dict[str, Any]:
    """统一评估任意两点（住院全程首尾或相邻最近两次）的可比性、数值变化、参考状态与临床方向。"""
    blocked_reason = ""
    if specimen_conflict:
        blocked_reason = "specimen_conflict"
    elif missing_comparability:
        blocked_reason = "missing_comparability"
    elif point_count <= 1:
        blocked_reason = "single_point"
    elif has_same_time_conflict:
        blocked_reason = "same_time_conflict"
    elif first_pt.value_kind == "inequality" or last_pt.value_kind == "inequality":
        blocked_reason = "inequality"
    elif first_pt.value_num is None or last_pt.value_num is None:
        blocked_reason = "non_numeric"
    elif first_pt.value_num == 0:
        blocked_reason = "zero_baseline"

    is_comparable = not blocked_reason
    delta = (
        format_signed_decimal(last_pt.value_num - first_pt.value_num)
        if is_comparable and first_pt.value_num is not None and last_pt.value_num is not None
        else ""
    )
    numeric_change = format_numeric_change(
        first_pt.value_raw,
        last_pt.value_raw,
        first_pt.value_num,
        last_pt.value_num,
        unit,
        point_count=point_count,
        first_kind=first_pt.value_kind,
        last_kind=last_pt.value_kind,
        has_same_time_conflict=has_same_time_conflict,
        blocked_reason=blocked_reason if blocked_reason in ("specimen_conflict", "missing_comparability") else "",
    )
    if specimen_conflict:
        reference_shift = "待核对（标本冲突）"
        clinical_direction = "仅展示原值"
    elif missing_comparability:
        reference_shift = "仅展示原值（缺标本/单位）"
        clinical_direction = "仅展示原值"
    else:
        reference_shift = format_reference_shift(first_pt.status, last_pt.status, point_count=point_count)
        clinical_direction = _determine_clinical_direction(
            first_pt,
            last_pt,
            point_count=point_count,
            has_same_time_conflict=has_same_time_conflict,
        )
    return {
        "previous": first_pt.value_raw if point_count >= 2 else "",
        "current": last_pt.value_raw,
        "previous_time": first_pt.time_str if point_count >= 2 else "",
        "current_time": last_pt.time_str,
        "delta": delta,
        "numeric_change": numeric_change,
        "reference_shift": reference_shift,
        "clinical_direction": clinical_direction,
        "is_comparable": is_comparable,
        "blocked_reason": blocked_reason,
    }


def build_lab_trends(
    documents: Sequence[Mapping[str, Any]],
    *,
    admitted_at: Any = None,
    only_abnormal: bool = False,
) -> dict[str, Any]:
    """从检验文书集合构建经六维强校验的结构化检验趋势。

    返回：
        {
            "items": [...],
            "unmerged_notes": [...],
            "total_count": int,
            "abnormal_count": int,
        }
    """
    admitted_dt = _parse_datetime(admitted_at)
    admitted_date = admitted_dt.date() if admitted_dt is not None else None

    # 预提取有效 labtest_master 标本集合（按 test_id 顺序无关聚合，防止多主表或主从矛盾时受输入顺序影响）
    _CONFLICT_SPECIMEN = "来源冲突（待核）"
    master_specimens_by_tid: dict[str, set[str]] = defaultdict(set)
    for doc in documents or ():
        if not isinstance(doc, Mapping):
            continue
        raw = doc.get("raw") if isinstance(doc.get("raw"), Mapping) else {}
        doc_type = _pick_str(doc, raw, "document_type", "doc_type", "type", "source_table").lower()
        if doc_type in _MASTER_DOC_TYPES:
            if not _is_valid_audited_record(doc, raw):
                continue
            tid = _pick_str(doc, raw, "test_id", "report_no")
            spec = normalize_specimen(_pick_str(doc, raw, "specimen", "specimen_name", "sample_type", "sample_name"))
            if tid and spec:
                master_specimens_by_tid[tid].add(spec)

    parsed_points: list[_ParsedPoint] = []
    for idx, doc in enumerate(documents or ()):
        if not isinstance(doc, Mapping):
            continue
        raw = doc.get("raw") if isinstance(doc.get("raw"), Mapping) else {}
        if not _is_lab_document(doc, raw):
            continue
        if not _is_valid_audited_record(doc, raw):
            continue

        raw_name = _pick_str(doc, raw, "item_name", "test_item_name", "item_cn_name", "name", "item_abbreviation")
        item_code = _pick_str(doc, raw, "item_code", "test_item_code", "code")
        if is_remark_item(raw_name):
            continue

        value_raw = _pick_str(doc, raw, "result", "value", "value_raw", "item_value", "lab_result", "test_result")
        if not value_raw:
            continue

        raw_time = _pick(
            doc,
            raw,
            "report_time",
            "report_datetime",
            "record_time",
            "sample_time",
            "collect_time",
            "collection_time",
            "event_time",
            "document_time",
            "time",
            "dt",
        )
        dt = _parse_datetime(raw_time)
        if dt is None:
            continue
        if admitted_date is not None and dt.date() < admitted_date:
            continue

        raw_unit = _pick_str(doc, raw, "unit", "result_unit", "item_unit", "units")
        norm_unit = normalize_unit(raw_unit)
        item = normalize_lab_item(raw_name, item_code, unit=norm_unit)
        if item is None:
            continue

        test_id = _pick_str(doc, raw, "test_id", "report_no")
        raw_specimen = _pick_str(doc, raw, "specimen", "specimen_name", "sample_type", "sample_name")
        detail_specimen = normalize_specimen(raw_specimen)
        master_specs = master_specimens_by_tid.get(test_id, set()) if test_id else set()
        explicit_conflict = _pick_str(doc, raw, "specimen_status").lower() == "conflict"
        has_specimen_conflict = (
            explicit_conflict
            or len(master_specs) > 1
            or (bool(detail_specimen) and len(master_specs) == 1 and detail_specimen not in master_specs)
        )
        if has_specimen_conflict:
            norm_specimen = _CONFLICT_SPECIMEN
            specimen_status = "conflict"
        elif detail_specimen:
            norm_specimen = detail_specimen
            specimen_status = "confirmed"
        elif len(master_specs) == 1:
            norm_specimen = next(iter(master_specs))
            specimen_status = "confirmed"
        else:
            norm_specimen = ""
            specimen_status = "unspecified"

        ref_range = _pick_str(doc, raw, "reference_range", "ref_range", "reference", "normal_range")
        abnormal_indicator = _pick_str(doc, raw, "abnormal_indicator", "abnormal_flag", "flag", "result_flag", "prompt")
        doc_id = _pick_str(doc, raw, "document_id", "record_id", "report_id", "id")
        source_title = _pick_str(doc, raw, "source_title", "document_title", "title", "labtest_subject", "report_name") or "检验报告"

        value_num, value_kind = _parse_value(value_raw)
        status = _classify_point_status(abnormal_indicator, value_num, value_raw, ref_range)
        is_abnormal = status in ("low", "high", "abnormal")

        parsed_points.append(
            _ParsedPoint(
                item=item,
                raw_name=raw_name or item_code,
                specimen=norm_specimen,
                unit=norm_unit,
                value_raw=value_raw,
                value_num=value_num,
                value_kind=value_kind,
                dt=dt,
                time_str=_format_time(dt, raw_time),
                reference_range=ref_range,
                abnormal_indicator=abnormal_indicator,
                status=status,
                is_abnormal=is_abnormal,
                document_id=doc_id,
                source_title=source_title,
                test_id=test_id,
                version_rank=_extract_version_rank(doc, raw, idx),
                specimen_status=specimen_status,
                detail_specimen=detail_specimen,
                master_specimens=tuple(sorted(master_specs)),
            )
        )

    # 按（项目归一ID, 标本, 单位）严格分组；标本来源冲突的检验单绝不跨单合并成趋势
    grouped: dict[tuple[str, str, str, str], list[_ParsedPoint]] = defaultdict(list)
    by_canonical: dict[str, list[_ParsedPoint]] = defaultdict(list)
    for pt in parsed_points:
        conflict_scope = (
            pt.test_id or pt.document_id or f"conflict-{pt.time_str}-{pt.value_raw}"
            if pt.specimen == _CONFLICT_SPECIMEN
            else ""
        )
        key = (pt.item.canonical_id, pt.specimen, pt.unit, conflict_scope)
        grouped[key].append(pt)
        by_canonical[pt.item.canonical_id].append(pt)

    # 识别同名异单位、同名异标本未合并说明
    unmerged_notes: list[str] = []
    for canonical_id in sorted(by_canonical.keys()):
        pts = by_canonical[canonical_id]
        canonical_name = pts[0].item.canonical_name
        units = list(dict.fromkeys(p.unit for p in pts))
        specimens = list(dict.fromkeys(p.specimen for p in pts))
        if len(units) > 1:
            unit_labels = [u if u else "无单位" for u in units]
            unmerged_notes.append(
                f"{canonical_name}存在不同单位（{'、'.join(unit_labels)}），无显式安全换算规则，未合并计算趋势"
            )
        if len(specimens) > 1:
            spec_labels = [s if s else "未注明标本" for s in specimens]
            unmerged_notes.append(
                f"{canonical_name}存在不同标本类型（{'、'.join(spec_labels)}），已按标本分序列展示，未合并计算趋势"
            )

    all_items: list[dict[str, Any]] = []
    for (canonical_id, specimen, unit, conflict_scope), raw_pts in grouped.items():
        pts, same_time_conflict = _resolve_version_conflicts(raw_pts)
        if not pts:
            continue
        first_pt = pts[0]
        last_pt = pts[-1]
        point_count = len(pts)
        canonical_name = first_pt.item.canonical_name
        is_specimen_conflict = specimen == _CONFLICT_SPECIMEN

        raw_names = list(dict.fromkeys(p.raw_name for p in pts if p.raw_name))
        source_document_ids = list(dict.fromkeys(p.document_id for p in pts if p.document_id))
        is_abnormal_series = any(p.is_abnormal for p in pts)

        warnings: list[str] = []
        is_specimen_conflict = specimen == _CONFLICT_SPECIMEN
        missing_comparability = not specimen and not unit
        if is_specimen_conflict:
            if point_count >= 2:
                warnings.append("同检验单主从标本存在冲突，已按“来源冲突（待核）”独立归组，多条冲突记录不互相计算涨跌或改善加重")
            else:
                warnings.append("同检验单主从标本存在冲突，已按“来源冲突（待核）”独立归组，未合并至单一标本趋势")
        if missing_comparability and point_count >= 2:
            warnings.append("缺少标本类型与计量单位，不具备可比条件，仅展示原值且不计算涨跌比例或临床方向")
        # 参考区间变化检测
        ref_sigs: list[tuple[str, str]] = []
        seen_ref_sigs: set[str] = set()
        for p in pts:
            if p.reference_range:
                sig = _normalize_reference_signature(p.reference_range)
                if sig and sig not in seen_ref_sigs:
                    seen_ref_sigs.add(sig)
                    ref_sigs.append((sig, p.reference_range))
        if len(ref_sigs) > 1:
            ranges_str = " -> ".join(raw_r for _, raw_r in ref_sigs)
            warnings.append(f"参考区间在序列内发生变化（{ranges_str}），请核对检测方法或参考标准变更")

        if same_time_conflict:
            warnings.append("同一时间点存在无版本区分的冲突结果，已保留原值且不计算涨跌比例")

        if point_count >= 2 and not is_specimen_conflict and not missing_comparability:
            if first_pt.value_kind == "inequality" or last_pt.value_kind == "inequality":
                warnings.append("结果含不等号，严禁计算倍数或百分比，仅展示原值")
            elif first_pt.value_num is None or last_pt.value_num is None:
                warnings.append("结果含非纯数值项，严禁计算倍数或百分比，仅展示原值")
            elif first_pt.value_num == 0:
                warnings.append("基数前值为0，严禁计算倍数或百分比，仅展示原值")

        single_timestamp_conflict = same_time_conflict and len({p.dt for p in pts}) == 1
        course_comparison = _evaluate_pair_comparison(
            first_pt,
            last_pt,
            unit=unit,
            point_count=point_count,
            specimen_conflict=is_specimen_conflict,
            missing_comparability=missing_comparability,
            has_same_time_conflict=single_timestamp_conflict,
        )
        if point_count >= 2:
            prev_pt = pts[-2]
            latest_same_time_conflict = same_time_conflict and prev_pt.dt == last_pt.dt
            latest_comparison = _evaluate_pair_comparison(
                prev_pt,
                last_pt,
                unit=unit,
                point_count=2,
                specimen_conflict=is_specimen_conflict,
                missing_comparability=missing_comparability,
                has_same_time_conflict=latest_same_time_conflict,
            )
        else:
            latest_comparison = dict(course_comparison)

        numeric_change = course_comparison["numeric_change"]
        reference_shift = course_comparison["reference_shift"]
        clinical_direction = course_comparison["clinical_direction"]

        serialized_points = [
            {
                "value_raw": p.value_raw,
                "value_num": float(p.value_num) if p.value_num is not None else None,
                "unit": p.unit,
                "time": p.time_str,
                "reference_range": p.reference_range,
                "abnormal_indicator": p.abnormal_indicator,
                "status": p.status,
                "is_abnormal": p.is_abnormal,
                "document_id": p.document_id,
                "source_title": p.source_title,
                "raw_name": p.raw_name,
                **(
                    {
                        "specimen_status": p.specimen_status,
                        "detail_specimen": p.detail_specimen,
                        "master_specimens": list(p.master_specimens),
                    }
                    if p.specimen_status == "conflict"
                    else {}
                ),
            }
            for p in pts
        ]

        trend_key = (
            f"{canonical_id}|{specimen or 'UNSPECIFIED'}|{unit or 'UNITLESS'}|{conflict_scope}"
            if conflict_scope
            else f"{canonical_id}|{specimen or 'UNSPECIFIED'}|{unit or 'UNITLESS'}"
        )
        item_obj: dict[str, Any] = {
            "trend_key": trend_key,
            "canonical_id": canonical_id,
            "canonical_name": canonical_name,
            "raw_names": raw_names,
            "specimen": specimen,
            **({"specimen_status": "conflict"} if is_specimen_conflict else {}),
            "unit": unit,
            "is_abnormal_series": is_abnormal_series,
            "is_comparable": course_comparison["is_comparable"],
            "comparability_blocked_reason": course_comparison["blocked_reason"],
            "point_count": point_count,
            "points": serialized_points,
            "numeric_change": numeric_change,
            "reference_shift": reference_shift,
            "clinical_direction": clinical_direction,
            "latest_comparison": latest_comparison,
            "insert_text": "",
            "source_document_ids": source_document_ids,
            "warnings": warnings,
            "_sort_is_core": first_pt.item.is_core,
            "_sort_latest_ts": last_pt.dt.timestamp(),
        }
        item_obj["insert_text"] = "" if is_specimen_conflict else format_trend_insertion(item_obj)
        all_items.append(item_obj)

    all_items.sort(
        key=lambda x: (
            not x["is_abnormal_series"],
            x["point_count"] < 2,
            not x["_sort_is_core"],
            -x["_sort_latest_ts"],
            x["canonical_name"],
            x["specimen"],
            x["unit"],
            x["trend_key"],
        )
    )

    for item in all_items:
        item.pop("_sort_is_core", None)
        item.pop("_sort_latest_ts", None)

    total_count = len(all_items)
    abnormal_count = sum(1 for item in all_items if item["is_abnormal_series"])
    filtered_items = [item for item in all_items if item["is_abnormal_series"]] if only_abnormal else all_items

    return {
        "items": filtered_items,
        "unmerged_notes": unmerged_notes,
        "total_count": total_count,
        "abnormal_count": abnormal_count,
    }


def _project_as_flat_rows(documents: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """模拟查房要点/MDT 常见的扁平检验行输入口径。"""
    projected: list[dict[str, Any]] = []
    for doc in documents or ():
        if not isinstance(doc, Mapping):
            continue
        raw = doc.get("raw") if isinstance(doc.get("raw"), Mapping) else {}
        merged = dict(doc)
        merged.pop("raw", None)
        merged.update(raw)
        projected.append(merged)
    return projected


def _project_as_wrapped_docs(documents: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """模拟出院记录常见的 raw 子字典封装文书输入口径。"""
    projected: list[dict[str, Any]] = []
    for idx, doc in enumerate(documents or ()):
        if not isinstance(doc, Mapping):
            continue
        raw = dict(doc.get("raw")) if isinstance(doc.get("raw"), Mapping) else dict(doc)
        doc_type = _pick_str(doc, raw, "document_type", "doc_type", "type", "source_table") or "labtest_item_report"
        projected.append(
            {
                "document_id": _pick_str(doc, raw, "document_id", "record_id", "id") or f"doc_{idx}",
                "document_type": doc_type,
                "title": _pick_str(doc, raw, "source_title", "document_title", "title") or "检验报告",
                "time": _pick(doc, raw, "report_time", "report_datetime", "record_time", "time"),
                "raw": raw,
            }
        )
    return projected


def _trends_canonical_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "total_count": result.get("total_count", 0),
        "abnormal_count": result.get("abnormal_count", 0),
        "unmerged_notes": list(result.get("unmerged_notes") or ()),
        "items": [
            {
                "trend_key": item["trend_key"],
                "canonical_name": item["canonical_name"],
                "specimen": item["specimen"],
                "specimen_status": item.get("specimen_status", ""),
                "unit": item["unit"],
                "is_abnormal_series": item["is_abnormal_series"],
                "is_comparable": item["is_comparable"],
                "point_count": item["point_count"],
                "numeric_change": item["numeric_change"],
                "reference_shift": item["reference_shift"],
                "clinical_direction": item["clinical_direction"],
                "latest_comparison": item.get("latest_comparison"),
                "warnings": item["warnings"],
            }
            for item in (result.get("items") or ())
        ],
    }


def _digest_payload(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def compare_trends_for_modules(
    documents: Sequence[Mapping[str, Any]],
    *,
    admitted_at: Any = None,
    module_documents: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """供查房要点、MDT 与出院记录进行同输入口径一致性对照。"""
    if module_documents is not None:
        inputs = dict(module_documents)
    else:
        inputs = {
            "ward_round": _project_as_flat_rows(documents),
            "mdt": list(documents or ()),
            "discharge_record": _project_as_wrapped_docs(documents),
        }

    results: dict[str, dict[str, Any]] = {}
    payloads: dict[str, dict[str, Any]] = {}
    digests: dict[str, str] = {}
    for module_name, docs in inputs.items():
        res = build_lab_trends(docs, admitted_at=admitted_at, only_abnormal=False)
        results[module_name] = res
        canonical = _trends_canonical_payload(res)
        payloads[module_name] = canonical
        digests[module_name] = _digest_payload(canonical)

    baseline_name = next(iter(results.keys()), "discharge_record")
    baseline_payload = payloads.get(baseline_name, {"items": [], "unmerged_notes": []})
    baseline_by_key = {item["trend_key"]: item for item in baseline_payload.get("items", ())}

    differences: list[dict[str, Any]] = []
    for module_name, payload in payloads.items():
        if module_name == baseline_name:
            continue
        if digests[module_name] == digests[baseline_name]:
            continue
        current_by_key = {item["trend_key"]: item for item in payload.get("items", ())}
        for key in sorted(set(baseline_by_key) | set(current_by_key)):
            if baseline_by_key.get(key) != current_by_key.get(key):
                differences.append(
                    {
                        "module": module_name,
                        "baseline_module": baseline_name,
                        "trend_key": key,
                        "baseline": baseline_by_key.get(key),
                        "actual": current_by_key.get(key),
                    }
                )
        if payload.get("unmerged_notes") != baseline_payload.get("unmerged_notes"):
            differences.append(
                {
                    "module": module_name,
                    "baseline_module": baseline_name,
                    "field": "unmerged_notes",
                    "baseline": baseline_payload.get("unmerged_notes"),
                    "actual": payload.get("unmerged_notes"),
                }
            )

    canonical_result = results.get("discharge_record") or results.get(baseline_name) or build_lab_trends(
        documents, admitted_at=admitted_at, only_abnormal=False
    )
    return {
        "consistent": len(set(digests.values())) <= 1 and not differences,
        "module_digests": digests,
        "differences": differences,
        "summary": {
            "total_count": canonical_result["total_count"],
            "abnormal_count": canonical_result["abnormal_count"],
            "unmerged_count": len(canonical_result["unmerged_notes"]),
        },
        "trends": canonical_result,
    }


# ---- 否定趋势语义保护 ----
_CLAUSE_SPLIT_RE = re.compile(r"[，,；;。！？\n]+")
_NEGATION_PREFIX = r"(?:未见|未达|并未|尚未|并没有|没有|未曾|不曾|不再|不足|不到|绝非|未|无|不|非)"
_TREND_PREDICATE_FAMILIES: dict[str, re.Pattern[str]] = {
    "doubling": re.compile(r"(?:翻倍|加倍|增倍|(?:达|超过|超|约|至)?(?:2|两|二)倍)"),
    "increase": re.compile(r"(?:明显|显著|持续|进行性|进一步)?(?:升高|上升|增高|增长|上涨|攀升|增加)"),
    "decrease": re.compile(r"(?:明显|显著|持续|进行性|进一步)?(?:下降|降低|减低|减少|回落|下跌)"),
    "worsen": re.compile(r"(?:明显|显著|进一步)?(?:加重|恶化|进展)"),
    "abnormal": re.compile(r"(?:明显|显著)?(?:异常|超标|偏高|偏低|阳性)"),
    "change": re.compile(r"(?:明显|显著)?(?:变化|波动)"),
    "normalize": re.compile(r"(?:(?:恢复|回升|下降)至正常|恢复正常|达正常)"),
}
_NEGATED_WINDOW_RE = re.compile(rf"{_NEGATION_PREFIX}[^，,；;。！？\n]{{0,6}}$")


def _extract_clause_subject(clause: str, match_start: int) -> str:
    prefix = clause[:match_start].strip()
    prefix = re.sub(rf"{_NEGATION_PREFIX}[^，,；;。！？\n]{{0,6}}$", "", prefix).strip()
    prefix = re.sub(r"(?:较前|较入院时|目前|当前|复查|仍|均|仍呈|但|且|而|提示|显示|可见)+$", "", prefix).strip()
    # 取最靠近谓词的中文/英文指标名片段
    tokens = re.findall(r"[A-Za-z0-9\-\+%_]+|[\u4e00-\u9fff]{2,12}", prefix)
    return tokens[-1].upper() if tokens else ""


def _analyze_trend_polarity(text: str) -> tuple[set[str], set[str], set[tuple[str, str]], set[tuple[str, str]]]:
    """解析文本中各趋势谓词族的否定/肯定出现情况。"""
    neg_families: set[str] = set()
    aff_families: set[str] = set()
    neg_subj_families: set[tuple[str, str]] = set()
    aff_subj_families: set[tuple[str, str]] = set()

    for clause in _CLAUSE_SPLIT_RE.split(str(text or "")):
        clause = clause.strip()
        if not clause:
            continue
        for family, pattern in _TREND_PREDICATE_FAMILIES.items():
            for match in pattern.finditer(clause):
                before = clause[: match.start()]
                is_negated = bool(_NEGATED_WINDOW_RE.search(before))
                subj = _extract_clause_subject(clause, match.start())
                if is_negated:
                    neg_families.add(family)
                    if subj:
                        neg_subj_families.add((subj, family))
                else:
                    aff_families.add(family)
                    if subj:
                        aff_subj_families.add((subj, family))
    return neg_families, aff_families, neg_subj_families, aff_subj_families


def preserves_negated_trend_semantics(original_text: str, candidate_text: str) -> bool:
    """校验候选文本是否保留了原文中的否定趋势语义（防止“未翻倍/未见明显升高”被改写为肯定）。"""
    orig = str(original_text or "").strip()
    cand = str(candidate_text or "").strip()
    if not orig or not cand:
        return True

    orig_neg, orig_aff, orig_neg_subj, _ = _analyze_trend_polarity(orig)
    if not orig_neg:
        return True

    _, cand_aff, _, cand_aff_subj = _analyze_trend_polarity(cand)

    # 1) 原文仅以否定态出现、从未以肯定态出现的谓词族，在候选文本中绝不可转为肯定态
    for family in orig_neg:
        if family not in orig_aff and family in cand_aff:
            return False

    # 2) 多指标句中，原文对特定指标显式否定的谓词族，候选文本不得对该同一指标转为肯定态
    for subj, family in orig_neg_subj:
        if (subj, family) in cand_aff_subj:
            return False

    return True
