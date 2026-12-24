"""检验趋势三层展示文案与出院记录插入摘要格式化模块。"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping

STATUS_LABELS: dict[str, str] = {
    "low": "偏低(L)",
    "high": "偏高(H)",
    "normal": "正常",
    "abnormal": "异常",
    "unknown": "参考状态未明",
}


def format_decimal(value: Decimal) -> str:
    """稳定格式化 Decimal，避免浮点尾数噪声与科学计数法。"""
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in ("-0", ""):
        return "0"
    return text


def format_signed_decimal(value: Decimal) -> str:
    text = format_decimal(value)
    if value > 0:
        return f"+{text}"
    return text


def _format_value_with_unit(value_raw: str, unit: str) -> str:
    raw = str(value_raw or "").strip()
    u = str(unit or "").strip()
    if not u:
        return raw
    if u == "%":
        if raw.endswith("%") or raw.endswith("％"):
            return raw.replace("％", "%")
        return f"{raw}%"
    if raw.endswith(u):
        return raw
    return f"{raw} {u}"


def format_numeric_change(
    first_raw: str,
    last_raw: str,
    first_num: Decimal | None,
    last_num: Decimal | None,
    unit: str,
    *,
    point_count: int,
    first_kind: str,
    last_kind: str,
    has_same_time_conflict: bool = False,
    blocked_reason: str = "",
) -> str:
    """生成纯客观数值升降描述；遇标本冲突/缺可比条件/不等号/零基数/非纯数值严禁生成倍数或百分比。"""
    if blocked_reason == "specimen_conflict":
        if point_count <= 1:
            single = _format_value_with_unit(last_raw or first_raw, unit)
            return f"{single}（标本来源冲突，仅展示原值）"
        left = _format_value_with_unit(first_raw, unit)
        right = _format_value_with_unit(last_raw, unit)
        return f"{left} / {right}（标本来源冲突，仅展示原值，不计算变化）"

    if blocked_reason == "missing_comparability":
        if point_count <= 1:
            single = _format_value_with_unit(last_raw or first_raw, unit)
            return f"{single}（缺少标本及单位，仅展示原值）"
        left = _format_value_with_unit(first_raw, unit)
        right = _format_value_with_unit(last_raw, unit)
        return f"{left} -> {right}（缺少标本及单位，仅展示原值，不计算变化）"

    if point_count <= 1:
        single = _format_value_with_unit(last_raw or first_raw, unit)
        return f"{single}（单次检测）"

    if has_same_time_conflict:
        left = _format_value_with_unit(first_raw, unit)
        right = _format_value_with_unit(last_raw, unit)
        return f"{left} / {right}（同时间点存在冲突结果，仅展示原值）"

    if first_kind == "inequality" or last_kind == "inequality":
        left = _format_value_with_unit(first_raw, unit)
        right = _format_value_with_unit(last_raw, unit)
        return f"{left} -> {right}（含不等号结果，仅展示原值，不计算倍数或百分比）"

    if first_num is None or last_num is None:
        left = _format_value_with_unit(first_raw, unit)
        right = _format_value_with_unit(last_raw, unit)
        return f"{left} -> {right}（非纯数值结果，仅展示原值，不计算倍数或百分比）"

    if first_num == 0:
        left = _format_value_with_unit(first_raw, unit)
        right = _format_value_with_unit(last_raw, unit)
        return f"{left} -> {right}（基数为0，仅展示原值，不计算倍数或百分比）"

    delta = last_num - first_num
    delta_str = format_signed_decimal(delta)
    if unit == "%":
        first_disp = _format_value_with_unit(first_raw, "%")
        last_disp = _format_value_with_unit(last_raw, "%")
        return f"{first_disp} -> {last_disp} ({delta_str}%)"

    pct = (delta / abs(first_num)) * Decimal("100")
    pct_rounded = pct.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    pct_str = format_signed_decimal(pct_rounded)
    first_clean = str(first_raw).strip()
    last_clean = str(last_raw).strip()
    if unit:
        return f"{first_clean} -> {last_clean} {unit} ({delta_str} {unit}, {pct_str}%)"
    return f"{first_clean} -> {last_clean} ({delta_str}, {pct_str}%)"


def format_reference_shift(first_status: str, last_status: str, *, point_count: int) -> str:
    """生成参考区间状态变化描述（如 偏低(L) -> 正常、持续偏高(H)、正常 -> 正常）。"""
    last_label = STATUS_LABELS.get(last_status, STATUS_LABELS["unknown"])
    if point_count <= 1:
        return last_label
    first_label = STATUS_LABELS.get(first_status, STATUS_LABELS["unknown"])
    if first_status == last_status:
        if last_status == "high":
            return "持续偏高(H)"
        if last_status == "low":
            return "持续偏低(L)"
        if last_status == "abnormal":
            return "持续异常"
        if last_status == "normal":
            return "正常 -> 正常"
        return last_label
    return f"{first_label} -> {last_label}"


def _short_date(time_str: str) -> str:
    text = str(time_str or "").strip()
    if len(text) >= 10:
        return text[:10]
    return text


def _flag_suffix(point: Mapping[str, Any]) -> str:
    flag = str(point.get("abnormal_indicator") or "").strip()
    if flag:
        return f"({flag})"
    status = str(point.get("status") or "")
    if status == "high":
        return "(H)"
    if status == "low":
        return "(L)"
    if status == "abnormal":
        return "(异常)"
    return ""


def format_trend_insertion(item: Mapping[str, Any]) -> str:
    """生成带日期与来源、可直接插入出院记录的规范中文检验趋势摘要。"""
    name = str(item.get("canonical_name") or "").strip() or "检验项目"
    specimen = str(item.get("specimen") or "").strip()
    unit = str(item.get("unit") or "").strip()
    points = item.get("points") or []
    reference_shift = str(item.get("reference_shift") or "").strip()
    clinical_direction = str(item.get("clinical_direction") or "").strip()
    numeric_change = str(item.get("numeric_change") or "").strip()
    warnings = [str(w).strip() for w in (item.get("warnings") or ()) if str(w).strip()]

    header = f"{name}（{specimen}）" if specimen else name

    if not points:
        details = [part for part in (numeric_change, reference_shift, clinical_direction) if part]
        return f"{header}：{'；'.join(details)}" if details else header

    first_pt = points[0]
    last_pt = points[-1]
    first_date = _short_date(str(first_pt.get("time") or ""))
    last_date = _short_date(str(last_pt.get("time") or ""))

    source_titles: list[str] = []
    for pt in points:
        title = str(pt.get("source_title") or "").strip()
        if title and title not in source_titles:
            source_titles.append(title)
    source_label = "、".join(source_titles[:2]) if source_titles else "检验报告"

    if len(points) == 1:
        val_disp = _format_value_with_unit(str(first_pt.get("value_raw") or ""), unit)
        flag_s = _flag_suffix(first_pt)
        date_prefix = f"{first_date} " if first_date else ""
        meta_parts = []
        if reference_shift:
            meta_parts.append(f"参考状态：{reference_shift}")
        meta_parts.append(f"来源：{source_label}")
        return f"{header}：{date_prefix}{val_disp}{flag_s}（{'；'.join(meta_parts)}）"

    first_val = _format_value_with_unit(str(first_pt.get("value_raw") or ""), unit)
    last_val = _format_value_with_unit(str(last_pt.get("value_raw") or ""), unit)
    first_part = f"{first_date} {first_val}{_flag_suffix(first_pt)}".strip()
    last_part = f"{last_date} {last_val}{_flag_suffix(last_pt)}".strip()

    meta_parts: list[str] = []
    if len(points) > 2:
        meta_parts.append(f"共{len(points)}次检测")
    # 仅保留括号中的客观说明或涨跌摘要，不重复拼装数值或引入未经计算的倍数
    if "(" in numeric_change and numeric_change.endswith(")"):
        paren_content = numeric_change[numeric_change.rfind("(") + 1 : -1].strip()
        if paren_content:
            meta_parts.append(f"变化：{paren_content}")
    elif "（" in numeric_change and numeric_change.endswith("）"):
        paren_content = numeric_change[numeric_change.rfind("（") + 1 : -1].strip()
        if paren_content:
            meta_parts.append(paren_content)

    if reference_shift:
        meta_parts.append(f"参考状态：{reference_shift}")
    if clinical_direction and clinical_direction != "仅展示原值":
        meta_parts.append(f"临床方向：{clinical_direction}")
    elif clinical_direction == "仅展示原值" and not any("仅展示原值" in m for m in meta_parts):
        meta_parts.append("临床方向：仅展示原值")

    if first_date and last_date:
        date_span = first_date if first_date == last_date else f"{first_date}至{last_date}"
        meta_parts.append(f"来源：{source_label}，{date_span}")
    else:
        meta_parts.append(f"来源：{source_label}")

    if any("参考区间" in w for w in warnings):
        meta_parts.append("注：参考区间有变更")

    return f"{header}：{first_part} -> {last_part}（{'；'.join(meta_parts)}）"
