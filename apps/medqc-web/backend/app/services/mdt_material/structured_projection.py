"""MDT 确定性结构化直出投影层（第一阶段）。

职责严格单一：
1. 将冻结后的结构化检验、影像/病理报告与会诊原文预聚合为带精确 fact_ids 的只读候选卡（LT/XT/PC）；
2. 检验趋势卡严格按同指标、同单位分组，完整保留真实极值（谷值/峰值）及中间异常点，
   同日多点精确到 HH:MM，杜绝自由文本“只写起止值掩盖中间低氧/异常”的失真；
3. 提供纯确定性投影校验 matches_structured_card_projection，仅当句块文本与所引结构化行的
   标准投影逐字一致时才认可为 structured 来源；任何篡改数值/单位/时间立即失配并交由核验器红灯拦截。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from typing import Iterable

from .snapshot import parse_time
from .validation import clean_text

_NUM_VALUE_RE = re.compile(r"^[<>≤≥]?\s*([-+]?\d+(?:\.\d+)?)$")
# 与院方权威危急值字典（luxian_0609/course_quality/rules_008_009.py、extended_document_critical_value.py）保持一致，
# 完整覆盖 PH/PL 危急高/危急低标志。
_CRITICAL_INDICATORS = frozenset({"HH", "LL", "PH", "PL"})
_ABNORMAL_INDICATORS = frozenset(
    {"H", "HH", "PH", "L", "LL", "PL", "↑", "↓", "偏高", "偏低", "高", "低", "阳性", "异常", "A", "+", "++", "+++"}
)
_ABNORMAL_TEXT_RE = re.compile(r"阳性|弱阳性|\+{1,4}|检出|查见|异常|危急")
_KEY_CLINICAL_METRIC_RE = re.compile(
    r"血红蛋白|HGB|Hb|白细胞|WBC|血小板|PLT|中性粒|NEUT|C反应蛋白|CRP|降钙素原|PCT|"
    r"肌酐|Cr|eGFR|肾小球滤过|钾|钠|氯|钙|BNP|proBNP|肌钙蛋白|cTn|乳酸|Lac|"
    r"氧分压|pO2|二氧化碳分压|pCO2|氧饱和度|SpO2|pH|白蛋白|Alb|总胆红素|TBIL|ALT|AST|"
    r"D-?二聚体|D-?Dimer|FDP|纤维蛋白原|PT|APTT|INR|隐血|潜血|培养|涂片",
    re.I,
)
_UNIT_NORM_MAP = {
    "pg/ml": "pg/ml",
    "ng/ml": "ng/ml",
    "ug/ml": "μg/ml",
    "μg/ml": "μg/ml",
    "µg/ml": "μg/ml",
    "ug/l": "μg/l",
    "μg/l": "μg/l",
    "mg/l": "mg/l",
    "g/l": "g/l",
    "mmol/l": "mmol/l",
    "umol/l": "μmol/l",
    "μmol/l": "μmol/l",
    "µmol/l": "μmol/l",
    "u/l": "u/l",
    "iu/l": "iu/l",
    "mmhg": "mmhg",
    "kpa": "kpa",
    "%": "%",
    "％": "%",
    "s": "s",
    "秒": "s",
}


def _norm_space(text: str) -> str:
    return "".join(str(text or "").split())


def _clean_item_display(row: dict) -> str:
    raw = str(row.get("item_name") or row.get("item_code") or "").strip()
    cleaned = raw.lstrip("*＊ ").strip()
    return cleaned or raw


_CULTURE_OR_MICRO_RE = re.compile(r"培养|细菌|真菌|涂片|药敏|微生物|革兰|抗酸")
_NEGATIVE_CULTURE_VAL_RE = re.compile(r"^(?:未见|未检出|未培养出|无细菌生长|无真菌生长|阴性|正常|-|—|无)")


_SPECIMEN_CONFLICT_LABEL = "来源冲突（待核）"


def _clean_specimen_display(row: dict) -> str:
    if str(row.get("specimen_status") or "").strip().lower() == "conflict":
        return _SPECIMEN_CONFLICT_LABEL
    return str(row.get("specimen") or "").strip()


def _metric_group_key(row: dict) -> tuple[str, str, str]:
    """按规范化项目名 + 规范化单位 + 规范化标本分组；单位或标本不同绝不强行合并。"""
    name = _clean_item_display(row)
    key_name = re.sub(r"(?:测定|检查|检测|定量|定性)$", "", name).strip().lower() or name.lower()
    raw_unit = _norm_space(str(row.get("unit") or "")).lower()
    unit_key = _UNIT_NORM_MAP.get(raw_unit, raw_unit)
    spec_key = _norm_space(_clean_specimen_display(row)).lower()
    return key_name, unit_key, spec_key


def _parse_numeric(value: object) -> Decimal | None:
    text = str(value or "").strip()
    m = _NUM_VALUE_RE.fullmatch(text)
    if not m:
        return None
    try:
        return Decimal(m.group(1))
    except InvalidOperation:
        return None


def _row_time(row: dict) -> datetime | None:
    for key in ("report_time", "available_at"):
        val = row.get(key)
        if val:
            dt = parse_time(val)
            if dt is not None:
                return dt
    return None


def _is_abnormal_lab(row: dict) -> bool:
    ind = str(row.get("abnormal_indicator") or "").strip().upper()
    if ind in _ABNORMAL_INDICATORS:
        return True
    val = str(row.get("value") or "").strip()
    if val and _ABNORMAL_TEXT_RE.search(val):
        return True
    return False


_LEADING_EM_DASH_REF_RE = re.compile(r"^[—–\s]+-(?=\d+(?:\.\d+)?\s*[-~～–—至]\s*\d)")
_HIS_TEN_POW_UNIT_RE = re.compile(r"[×*xX]?\*10(\d+)/")


def _clean_unit_display(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return _HIS_TEN_POW_UNIT_RE.sub(r"×10^\1/", text)


def _clean_ref_range(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"^\s*参考(?:范围|值)?\s*[:：]?\s*", "", text).strip()
    text = _LEADING_EM_DASH_REF_RE.sub("", text).strip()
    # 过长多段参考说明不塞进单句趋势卡，避免超出合理阅读篇幅。
    if len(text) > 24 or "\n" in text:
        return ""
    return text


_MAX_TREND_DISPLAY_POINTS = 6


def _select_trend_points(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """按时间顺序挑选趋势展示点位与全量可追溯引用点位。

    原则：
    1. 强制保留首点、末点、全局极值（谷/峰）及所有明确标识的异常点（数值与非数值一视同仁），绝不因存在更极端值而静默丢弃中间异常；
    2. 候选点数 <= 6 时全量展示；超出 6 点时保留首/末/谷/峰及首尾额外异常以保留反复波动特征，并在引用集合中保留全部异常 fact_ids 供追溯。
    """
    if len(rows) <= 3:
        return list(rows), list(rows)

    selected_idx: set[int] = {0, len(rows) - 1}
    numeric_pts: list[tuple[int, Decimal]] = []
    abn_indices: list[int] = []
    for i, r in enumerate(rows):
        num = _parse_numeric(r.get("value"))
        if num is not None:
            numeric_pts.append((i, num))
        if _is_abnormal_lab(r):
            selected_idx.add(i)
            abn_indices.append(i)

    min_idx: int | None = None
    max_idx: int | None = None
    if numeric_pts:
        min_idx = min(numeric_pts, key=lambda pair: (pair[1], pair[0]))[0]
        max_idx = max(numeric_pts, key=lambda pair: (pair[1], -pair[0]))[0]
        selected_idx.add(min_idx)
        selected_idx.add(max_idx)

    all_selected_sorted = sorted(selected_idx)
    if len(all_selected_sorted) <= _MAX_TREND_DISPLAY_POINTS:
        chosen = [rows[i] for i in all_selected_sorted]
        return chosen, chosen

    # 点数超限（>6）时，先锁定首点、末点、全局谷值、全局峰值，再用最早与最晚的其他异常点补齐至 6 点，
    # 同时返回全量可追溯引用（展示点 + 全部异常点），绝不静默遗漏异常事实。
    core_idx: set[int] = {0, len(rows) - 1}
    if min_idx is not None:
        core_idx.add(min_idx)
    if max_idx is not None:
        core_idx.add(max_idx)
    extra_abn = [i for i in abn_indices if i not in core_idx]
    if extra_abn:
        slots = _MAX_TREND_DISPLAY_POINTS - len(core_idx)
        if slots == 1:
            core_idx.add(extra_abn[0])
        elif slots >= 2:
            # 均匀覆盖首尾及中间波动异常点
            picked_pos = [0, len(extra_abn) - 1]
            if slots > 2 and len(extra_abn) > 2:
                step = (len(extra_abn) - 1) / (slots - 1)
                for k in range(1, slots - 1):
                    picked_pos.append(round(k * step))
            for pos in dict.fromkeys(picked_pos):
                if len(core_idx) >= _MAX_TREND_DISPLAY_POINTS:
                    break
                core_idx.add(extra_abn[pos])

    displayed = [rows[i] for i in sorted(core_idx)]
    # 超限摘要时保留该指标全部去重检测点作为可追溯证据引用，严格区分实际检测总次数、实际异常次数、页面展示次数与引用次数。
    trace_rows = list(rows)
    return displayed, trace_rows


def _format_point_time(dt: datetime | None, *, include_hm: bool) -> str:
    if dt is None:
        return ""
    if include_hm and (dt.hour or dt.minute):
        return dt.strftime("%Y-%m-%d %H:%M")
    return dt.strftime("%Y-%m-%d")


def render_lab_trend_text(
    rows: list[dict],
    *,
    total_count: int | None = None,
    total_abnormal_count: int | None = None,
) -> str:
    """将同一指标按时间排序的点位渲染为确定性标准句块文本；存在省略时显式声明总次数与异常次数。"""
    if not rows:
        return ""
    item_name = _clean_item_display(rows[-1])
    specimen = _clean_specimen_display(rows[-1])
    if specimen and specimen not in item_name:
        display_name = f"{item_name}[{specimen}]"
    elif not specimen and _CULTURE_OR_MICRO_RE.search(item_name):
        display_name = f"{item_name}[标本未注明]"
    else:
        display_name = item_name
    dts = [_row_time(r) for r in rows]
    date_keys = [dt.strftime("%Y-%m-%d") for dt in dts if dt is not None]
    same_day_multi = len(date_keys) != len(set(date_keys))

    parts: list[str] = []
    for idx, (row, dt) in enumerate(zip(rows, dts)):
        t_str = _format_point_time(dt, include_hm=same_day_multi)
        val = str(row.get("value") or "").strip()
        unit = _clean_unit_display(row.get("unit"))
        val_unit = f"{val}{unit}" if (unit and not val.endswith(unit)) else val
        if idx == 0:
            head = f"{t_str} {display_name} {val_unit}".strip()
        else:
            head = f"{t_str} {val_unit}".strip() if t_str else val_unit
        if head:
            parts.append(head)

    text = "，".join(parts)
    notes: list[str] = []
    shown_abn = sum(1 for r in rows if _is_abnormal_lab(r))
    if total_abnormal_count is not None and total_abnormal_count > shown_abn:
        omitted_abn = total_abnormal_count - shown_abn
        if total_count is not None and total_count > len(rows):
            notes.append(f"共{total_count}次检测、{total_abnormal_count}次异常，略去{omitted_abn}次异常，完整依据见引用")
        else:
            notes.append(f"共{total_abnormal_count}次异常，略去{omitted_abn}次异常，完整依据见引用")
    ref_range = _clean_ref_range(rows[-1].get("reference_range"))
    if ref_range and _parse_numeric(rows[-1].get("value")) is not None:
        notes.append(f"参考{ref_range}")
    if notes:
        text = f"{text}（{'；'.join(notes)}）"
    return clean_text(text)


def _dedupe_metric_rows(rows: list[dict]) -> list[dict]:
    """按时间与 fact_id 升序稳定排序，仅剔除同时间同值的精确重复行；同时间不同值全部保留。"""
    ordered = sorted(
        rows,
        key=lambda r: (
            _row_time(r) or datetime.min,
            str(r.get("fact_id") or ""),
        ),
    )
    deduped: list[dict] = []
    seen_tv: set[tuple[str, str]] = set()
    for r in ordered:
        dt = _row_time(r)
        tv = (dt.isoformat() if dt else "", str(r.get("value") or "").strip())
        if tv in seen_tv:
            continue
        seen_tv.add(tv)
        deduped.append(r)
    return deduped


def build_lab_trend_cards(labs: list[dict], *, max_cards: int = 20) -> list[dict]:
    """按同指标同单位聚合结构化检验为 LT01..LTnn 趋势候选卡。"""
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for row in labs or ():
        if not isinstance(row, dict):
            continue
        fid = str(row.get("fact_id") or "").strip()
        val = str(row.get("value") or "").strip()
        name = _clean_item_display(row)
        if not fid or not val or not name:
            continue
        groups[_metric_group_key(row)].append(row)

    scored: list[tuple[tuple[int, int, int, str], list[dict], list[dict], int, int, str]] = []
    for (metric_key, _, _), raw_rows in groups.items():
        deduped = _dedupe_metric_rows(raw_rows)

        displayed, trace_rows = _select_trend_points(deduped)
        total_tests = len(deduped)
        total_abn = sum(1 for r in deduped if _is_abnormal_lab(r))
        has_abn = total_abn > 0
        distinct_vals = {str(r.get("value") or "").strip() for r in deduped}
        is_dynamic = len(distinct_vals) >= 2
        item_disp = _clean_item_display(deduped[-1])
        is_positive_micro = bool(
            _CULTURE_OR_MICRO_RE.search(item_disp)
            and any(
                str(r.get("value") or "").strip()
                and not _NEGATIVE_CULTURE_VAL_RE.search(str(r.get("value") or "").strip())
                for r in deduped
            )
        )
        is_key_metric = bool(_KEY_CLINICAL_METRIC_RE.search(item_disp)) or is_positive_micro
        if not (has_abn or is_dynamic or is_key_metric):
            continue

        shown_abn = sum(1 for r in displayed if _is_abnormal_lab(r))
        text = render_lab_trend_text(
            displayed,
            total_count=total_tests if total_abn > shown_abn else None,
            total_abnormal_count=total_abn if total_abn > shown_abn else None,
        )
        if not text:
            continue
        has_critical = any(
            str(r.get("abnormal_indicator") or "").strip().upper() in _CRITICAL_INDICATORS
            or "危急" in str(r.get("abnormal_indicator") or "")
            or "危急" in str(r.get("value") or "")
            for r in deduped
        )
        # 优先排：危急/阳性微生物异常 > 异常关键临床指标 > 异常动态指标 > 异常单点 > 正常动态 > 正常关键指标，
        # 确保长病历（如 24 天 ICU）截断时绝不因次要常规动态指标挤掉危急低值或关键临床指标。
        priority = (
            1 if has_abn else 0,
            1 if (has_abn and (has_critical or is_positive_micro)) else 0,
            1 if (has_abn and is_key_metric) else 0,
            1 if is_dynamic else 0,
            1 if is_key_metric else 0,
            str(displayed[-1].get("report_time") or displayed[-1].get("available_at") or ""),
        )
        scored.append((priority, displayed, trace_rows, total_tests, total_abn, text))

    scored.sort(key=lambda item: item[0], reverse=True)
    cards: list[dict] = []
    for idx, (_, displayed, trace_rows, total_tests, total_abn, text) in enumerate(scored[:max_cards], 1):
        cards.append(
            {
                "card_id": f"LT{idx:02d}",
                "kind": "lab_trend",
                "metric": _clean_item_display(displayed[-1]),
                "text": text,
                "fact_ids": [str(r["fact_id"]) for r in trace_rows],
                "total_test_count": total_tests,
                "total_abnormal_count": total_abn,
                "displayed_count": len(displayed),
                "citation_count": len(trace_rows),
            }
        )
    return cards


def _trim_exam_conclusion(text: str, max_len: int = 120) -> str:
    cleaned = clean_text(text)
    if len(cleaned) <= max_len:
        return cleaned
    # 尽量在完整句末边界截断，不生硬腰斩词语或数字。
    cut = cleaned[:max_len]
    for sep in ("。", "；", ";", "，", ","):
        pos = cut.rfind(sep)
        if pos >= max_len // 2:
            return cut[: pos + 1]
    return cut


def render_exam_card_text(row: dict) -> str:
    exam_name = clean_text(str(row.get("exam_name") or ""))
    conclusion = _trim_exam_conclusion(str(row.get("conclusion") or ""))
    if not exam_name or not conclusion:
        return ""
    dt = _row_time(row)
    date_str = dt.strftime("%Y-%m-%d") if dt else ""
    body = f"{exam_name}：{conclusion}"
    return f"{date_str} {body}".strip() if date_str else body


def build_exam_cards(exams: list[dict], *, max_cards: int = 12) -> list[dict]:
    """将结构化检查/病理报告投影为 XT01..XTnn 直出候选卡。"""
    ordered = sorted(
        [r for r in (exams or ()) if isinstance(r, dict) and r.get("fact_id") and r.get("conclusion")],
        key=lambda r: (_row_time(r) or datetime.min, str(r.get("fact_id") or "")),
    )
    cards: list[dict] = []
    for idx, row in enumerate(ordered[:max_cards], 1):
        text = render_exam_card_text(row)
        if not text:
            continue
        cards.append(
            {
                "card_id": f"XT{idx:02d}",
                "kind": "exam_report",
                "metric": clean_text(str(row.get("exam_name") or "")),
                "text": text,
                "fact_ids": [str(row["fact_id"])],
            }
        )
    return cards


def build_key_finding_cards(tables: dict, *, max_lab_cards: int = 20) -> tuple[list[dict], dict[str, dict]]:
    """构造供模型选题的 key_finding_cards 清单及服务端只读查找表。"""
    cards = [
        *build_lab_trend_cards(tables.get("labs") or [], max_cards=max_lab_cards),
        *build_exam_cards(tables.get("exams") or []),
    ]
    return cards, {card["card_id"]: card for card in cards}


_CONSULT_DEPT_GENERIC = frozenset(
    {"贵科", "我科", "本科", "他科", "相关科", "多学科", "临床科", "各科", "全科", "该科", "本病区", "申请科", "邀请科"}
)
_CONSULT_DEPT_ATOM = r"[\u4e00-\u9fff]{1,12}(?:医学科|内科|外科|科|病区|中心|室)"
# 结构化标签行：仅认明确表示实际会诊科室的键值（排除“申请科室/邀请科室”）。
_CONSULT_LABEL_FIELD_RE = re.compile(
    rf"(?:^|[\n。；;！!])\s*(?:实际)?会诊科室\s*[:：]\s*({_CONSULT_DEPT_ATOM})(?=$|[\n\s，,。；;！!）)])"
)
# 文书抬头/标题级实际出具会诊归属：必须位于文书或独立句首，且紧跟“会诊记录/会诊查房/会诊意见”并到达句末或冒号。
# 严格排除正文转述（“会诊意见：...”之后不再扫描抬头）与单纯邀请（“请/拟请XX会诊”不含实际会诊医师查房记录）。
_CONSULT_AUTHOR_RECORD_RE = re.compile(
    rf"(?:^|[\n。；;！!\[【])\s*({_CONSULT_DEPT_ATOM})"
    rf"(?:会诊)?(?:[\u4e00-\u9fff]{{0,6}}?(?:副主任医师|主任医师|主治医师|住院医师|医师))?"
    rf"[\]】]?\s*会诊(?:后指示|记录|查房|意见|建议)?(?=\s*[:：]|$)"
)
# 院端常见正式会诊记录内含的“请<科室>会诊协助诊治...会诊意见：”抬头，仅当同文书确含正式会诊意见标题时才采信。
_CONSULT_SAME_DOC_INVITE_DEPT_RE = re.compile(
    rf"(?:故|遂|急|先|现|特)?请({_CONSULT_DEPT_ATOM})会诊(?:协助诊治|协诊)?"
)
# 院端模板“请<科室><医师姓名><职称>会诊查房/会诊意见[:：]”属实际已执行的会诊记录抬头（必须具备具体医师职称与冒号），
# 而纯“请呼吸内科会诊”或正文内“拟请呼吸内科会诊”不满足该结构，绝不被误认为实际会诊科室。
_CONSULT_EXECUTED_ROUND_RE = re.compile(
    rf"(?:^|[\n。；;！!，,）)])\s*请({_CONSULT_DEPT_ATOM})"
    rf"[\u4e00-\u9fff]{{1,6}}?(?:副主任医师|主任医师|主治医师|住院医师|医师)"
    rf"会诊(?:查房|意见|记录)(?=\s*[:：]|$)"
)
# 文末签署行：如“会诊医师：... 麻醉科”或独立末行“麻醉科 副主任医师”
_CONSULT_SIGNATURE_DEPT_RE = re.compile(
    rf"(?:^|\n)\s*(?:会诊(?:医师|医生|签名)\s*[:：]\s*[\u4e00-\u9fff]{{0,6}}\s*)?"
    rf"({_CONSULT_DEPT_ATOM})\s*(?:[\u4e00-\u9fff]{{0,6}}(?:副主任医师|主任医师|主治医师|住院医师|医师))?\s*$"
)
_CONSULT_OPINION_BODY_SPLIT_RE = re.compile(r"(?:^|[\n。；;！!\s])会诊意见\s*[:：]")
_CONSULT_DEPT_ALIASES = {
    "呼吸科": "呼吸内科",
    "呼吸与危重症医学科": "呼吸内科",
    "心内科": "心血管内科",
    "神内科": "神经内科",
    "肾内科": "肾病内科",
}


def _clean_consult_dept_candidate(raw: str) -> str:
    dept = str(raw or "").strip()
    if not dept or dept in _CONSULT_DEPT_GENERIC:
        return ""
    # 排除携带明显非科室动词前导的误匹配（如“遵呼吸内科”“请呼吸内科”“拟请呼吸内科”）
    if dept[0] in {"遵", "请", "拟", "邀", "同", "经", "由", "按", "据", "报", "送", "转"}:
        return ""
    return dept


def _consult_depts_compatible(a: str, b: str) -> bool:
    if a == b:
        return True
    return _CONSULT_DEPT_ALIASES.get(a, a) == _CONSULT_DEPT_ALIASES.get(b, b)


def _extract_header_consult_depts(doc: dict) -> list[str]:
    found: list[str] = []

    def _add(val: str) -> None:
        cleaned = _clean_consult_dept_candidate(val)
        if cleaned and all(not _consult_depts_compatible(cleaned, existing) for existing in found):
            found.append(cleaned)

    content = str(doc.get("content") or "")
    title = str(doc.get("title") or "").strip()

    # 1. 仅扫描“会诊意见：”之前的文书抬头（上限 360 字），绝不把意见正文中的“拟请他科/遵他科意见”当成本文书归属。
    m_body = _CONSULT_OPINION_BODY_SPLIT_RE.search(content)
    header_slice = content[: m_body.start()] if m_body else content[:360]
    header_slice = header_slice[:360].strip()

    # 2. 扫描抬头中的明确标签行、实际会诊记录/查房抬头，以及文末独立签署行。
    for text in (header_slice, title):
        if not text:
            continue
        for pat in (_CONSULT_LABEL_FIELD_RE, _CONSULT_AUTHOR_RECORD_RE, _CONSULT_EXECUTED_ROUND_RE):
            for m in pat.finditer(text):
                _add(m.group(1))

    # 2.1 若同一份会诊文书确实包含正式会诊意见/指示标题，且抬头仍未命中科室，允许读取其抬头区“请<科室>会诊协助诊治”中的受邀科室；
    #     无正式会诊意见标题的纯申请单绝不采信，避免把申请科/拟请他科误标为已回复科室。
    if not found and _CONSULT_OFFICIAL_HEADING_RE.search(content):
        for m in _CONSULT_SAME_DOC_INVITE_DEPT_RE.finditer(header_slice):
            _add(m.group(1))

    # 3. 若全文末尾存在独立签署行（仅末行 <= 60 字），纳入核验。
    tail_line = content.strip().rsplit("\n", 1)[-1].strip() if "\n" in content.strip() else ""
    if tail_line and len(tail_line) <= 60:
        for pat in (_CONSULT_LABEL_FIELD_RE, _CONSULT_SIGNATURE_DEPT_RE):
            for m in pat.finditer(tail_line):
                _add(m.group(1))

    return found


def extract_consultation_department(doc: dict) -> str:
    """严格从单份会诊文书自身结构字段或实际出具会诊的抬头/签署确认会诊科室。

    原则：
    - 区分实际会诊科室与正文中的申请/拟请/转述他科；
    - 结构化字段与文书抬头存在明确矛盾时，绝不静默选取其中一个，返回空串交由“会诊意见”中性展示；
    - 无法确认或存在多个互相矛盾的抬头科室时返回空串，绝不跨文书或跨 fact_id 借用。
    """
    if not isinstance(doc, dict):
        return ""
    if doc.get("document_type") != "consultation_record" and doc.get("category") != "consultation":
        return ""

    struct_depts: list[str] = []
    for field in ("consult_dept", "consultation_dept", "consult_dept_name"):
        cleaned = _clean_consult_dept_candidate(str(doc.get(field) or ""))
        if cleaned and all(not _consult_depts_compatible(cleaned, existing) for existing in struct_depts):
            struct_depts.append(cleaned)
    if len(struct_depts) > 1:
        return ""
    struct_dept = struct_depts[0] if struct_depts else ""

    header_depts = _extract_header_consult_depts(doc)
    if len(header_depts) > 1:
        return ""
    header_dept = header_depts[0] if header_depts else ""

    if struct_dept and header_dept:
        if not _consult_depts_compatible(struct_dept, header_dept):
            return ""
        return struct_dept
    return struct_dept or header_dept


_CONSULT_REQUEST_RE = re.compile(
    r"(?:拟|故|可|已|暂|建议|遂|急|先|再)?请[^。；;\n]{0,20}(?:会诊|协助诊治|协诊)"
    r"|申请[^。；;\n]{0,16}会诊"
    r"|邀[^。；;\n]{0,16}会诊"
    r"|会诊目的\s*[:：]"
    r"|申请理由\s*[:：]"
    r"|请贵科"
)
_CONSULT_JOINT_ROUND_RE = re.compile(r"联合[^。；;\n]{0,16}查房|随[^。；;\n]{0,16}查房|共同查房")
_CONSULT_BARE_REF_RE = re.compile(
    r"^(?:结合|遵|按|根据|依据)[^。；;\n]{0,16}会诊(?:意见|建议|结果)?(?:[，,](?:今日|今|现|暂)?(?:拟|计划|准备)行[^。；;\n]{0,24})?[，,。；;]?$"
)
_CONSULT_BARE_HEADER_RE = re.compile(
    r"^(?:请)?[\u4e00-\u9fff]{2,18}(?:主任医师|副主任医师|主治医师|住院医师)(?:会诊查房|会诊|查房)?$"
)
_CONSULT_OFFICIAL_HEADING_RE = re.compile(
    r"(?:"
    r"会诊(?:医师|医生)?(?:意见|建议|结论|后指示)"
    r"|会诊查房"
    r"|目前我科(?:意见|建议)"
    r"|我科(?:会诊)?(?:意见|建议)"
    r"|(?:副主任医师|主任医师|主治医师|住院医师|医师)[\]】]?会诊(?:后指示|意见|建议|查房)?"
    r")\s*[:：]"
)
_CONSULT_STUB_STRIP_RE = re.compile(r"(?:患者|医生签名|医师签名|签名|[:：\s])+")
_CONSULT_OPINION_STOP_RE = re.compile(
    r"(?:会诊(?:意见)?(?:执行|落实)(?:情况|记录)?|执行情况|处理情况|本科处理|"
    r"会诊医[师生]|邀请医[师生]|申请医[师生]|医生签名|医师签名|签名|记录时间|会诊时间|填写时间|申请时间)\s*[:：]"
)


def is_consult_request_or_non_opinion(text: str) -> bool:
    """识别会诊申请、拟请会诊、联合查房抬头、纯医师职称抬头及空泛残片，防止误作正式会诊意见。"""
    cleaned = str(text or "").strip().rstrip("。.;；，, ")
    if len(cleaned) < 4:
        return True
    if _CONSULT_BARE_REF_RE.fullmatch(cleaned) or _CONSULT_BARE_HEADER_RE.fullmatch(cleaned):
        return True
    if _CONSULT_JOINT_ROUND_RE.search(cleaned) and not _CONSULT_OFFICIAL_HEADING_RE.search(cleaned):
        return True
    if _CONSULT_REQUEST_RE.search(cleaned) and not _CONSULT_OFFICIAL_HEADING_RE.search(cleaned):
        return True
    return False


_CONSULT_PLACEHOLDER_REPLY_RE = re.compile(
    r"^(?:待.{0,12}(?:填写|完善|回复|会诊|审核|签字|补充)|暂未(?:填写|回复)|未(?:填写|回复)|无|暂无|[-—–_/]+)[。.;；]?$"
)
_CONSULT_PENDING_STATUS_TOKENS = frozenset(
    {"pending", "draft", "unfilled", "requested", "待会诊", "待回复", "待填写", "未回复", "已申请"}
)


def extract_official_consult_opinion(content: str, *, scrub_fn=None) -> str:
    """仅从明确会诊意见/建议/查房标题之后提取正式会诊回复，不把会诊申请、空白模板或病情摘要冒充正式意见。"""
    text = str(content or "").strip()
    if len(text) < 10:
        return ""
    m = _CONSULT_OFFICIAL_HEADING_RE.search(text)
    if not m:
        return ""
    tail = text[m.end() :].strip()
    body = _CONSULT_OPINION_STOP_RE.split(tail, maxsplit=1)[0].strip()
    body = re.sub(r"\s+", " ", body).strip("；;，, ")
    if scrub_fn:
        body = scrub_fn(body).strip()
    if (
        len(body) < 4
        or _CONSULT_REQUEST_RE.fullmatch(body)
        or _CONSULT_PLACEHOLDER_REPLY_RE.fullmatch(body)
    ):
        return ""
    return body


def build_raw_consultations(
    snapshot_docs: list[dict] | None,
    *,
    facts: list[dict] | None = None,
    scrub_fn=None,
) -> list[dict]:
    """程序直接从快照会诊文书构造原始会诊记录列表，严格区分正式回复意见与未分栏/申请记录。"""
    if not snapshot_docs:
        return []
    facts_by_doc: dict[str, list[str]] = defaultdict(list)
    for f in facts or ():
        if isinstance(f, dict) and f.get("document_id") and f.get("fact_id"):
            facts_by_doc[str(f["document_id"])].append(str(f["fact_id"]))

    records: list[dict] = []
    for doc in snapshot_docs:
        if not isinstance(doc, dict):
            continue
        if doc.get("category") != "consultation" and doc.get("document_type") != "consultation_record":
            continue
        raw_content = str(doc.get("content") or "").strip()
        # 跳过空占位/极短无效记录（如仅含 5 字符占位符或“患者 医生签名:”空壳记录）。
        if len(raw_content) < 10 or len(_CONSULT_STUB_STRIP_RE.sub("", raw_content)) < 4:
            continue
        doc_id = str(doc.get("document_id") or "").strip()
        dept = extract_consultation_department(doc)
        dt = doc.get("dt")
        time_str = dt.isoformat() if isinstance(dt, datetime) else str(dt or "")
        # 优先核对结构化回复状态与回复字段；若明确处于待回复/未填写状态则不得标作正式意见。
        reply_status = str(doc.get("reply_status") or doc.get("consult_status") or "").strip().lower()
        structured_reply = str(doc.get("reply_content") or doc.get("consultation_opinion") or "").strip()
        if reply_status in _CONSULT_PENDING_STATUS_TOKENS:
            opinion = ""
        elif structured_reply and not _CONSULT_PLACEHOLDER_REPLY_RE.fullmatch(structured_reply):
            opinion = scrub_fn(structured_reply).strip() if scrub_fn else structured_reply
        else:
            opinion = extract_official_consult_opinion(raw_content, scrub_fn=scrub_fn)
        if opinion:
            status = "official_opinion"
            summary_text = opinion
        elif _CONSULT_REQUEST_RE.search(raw_content):
            status = "request_only"
            excerpt = re.sub(r"\s+", " ", raw_content)[:180]
            summary_text = scrub_fn(excerpt) if scrub_fn else excerpt
        else:
            status = "unstructured_record"
            excerpt = re.sub(r"\s+", " ", raw_content)[:180]
            summary_text = scrub_fn(excerpt) if scrub_fn else excerpt
        records.append(
            {
                "document_id": doc_id,
                "department": dept or "未注明科室",
                "time": time_str,
                "status": status,
                "has_official_opinion": bool(opinion),
                "opinion": opinion,
                "excerpt": summary_text,
                "fact_ids": facts_by_doc.get(doc_id, []),
                "truncated": len(raw_content) > 180,
            }
        )
    records.sort(key=lambda item: (item["time"], item["document_id"]))
    for idx, item in enumerate(records, 1):
        item["doc_ref"] = f"C{idx:02d}"
    return records


def build_prior_consult_cards(
    facts: list[dict],
    *,
    scrub_fn=None,
    doc_depts: dict[str, str] | None = None,
    snapshot_docs: list[dict] | None = None,
    max_cards: int = 8,
) -> tuple[list[dict], dict[str, dict]]:
    """按会诊文书预聚合截止前正式会诊意见直出卡（PC01..PCnn），严禁将会诊申请、拟请会诊或联合查房抬头标作正式会诊意见。"""
    if snapshot_docs:
        raw_consults = build_raw_consultations(snapshot_docs, facts=facts, scrub_fn=scrub_fn)
        official = [item for item in raw_consults if item["has_official_opinion"] and item["fact_ids"]]
        cards: list[dict] = []
        for idx, item in enumerate(official[:max_cards], 1):
            date_part = item["time"][:10] if item["time"] else ""
            dept = "" if item["department"] == "未注明科室" else item["department"]
            prefix_label = f"{dept}会诊意见：" if dept else "会诊意见："
            opinion_text = _trim_exam_conclusion(item["opinion"], max_len=900)
            labeled = f"{prefix_label}{opinion_text}" if not opinion_text.startswith(prefix_label) else opinion_text
            text = f"{date_part} {labeled}".strip() if date_part else labeled
            cards.append(
                {
                    "card_id": f"PC{idx:02d}",
                    "kind": "prior_consult",
                    "text": text,
                    "fact_ids": list(item["fact_ids"]),
                }
            )
        if cards:
            return cards, {card["card_id"]: card for card in cards}

    by_doc: dict[str, list[dict]] = defaultdict(list)
    for f in facts or ():
        if isinstance(f, dict) and f.get("category") == "会诊意见" and f.get("fact_id"):
            doc_key = str(f.get("document_id") or f["fact_id"])
            by_doc[doc_key].append(f)

    entries: list[tuple[str, str, list[str]]] = []
    for doc_key, doc_facts in by_doc.items():
        doc_date = next((str(f.get("date") or "") for f in doc_facts if f.get("date")), "")
        dept = (doc_depts or {}).get(doc_key, "") or next(
            (str(f.get("consult_dept") or "").strip() for f in doc_facts if f.get("consult_dept")),
            "",
        )
        parts: list[str] = []
        used_ids: list[str] = []
        for f in doc_facts:
            raw_q = clean_text(str(f.get("quote") or ""))
            q = scrub_fn(raw_q) if scrub_fn else raw_q
            if not q or q in parts or is_consult_request_or_non_opinion(q):
                continue
            if parts and sum(len(p) for p in parts) + len(q) > 100:
                break
            parts.append(q)
            used_ids.append(str(f["fact_id"]))
        if not parts:
            continue
        body = "，".join(p.rstrip("，,；;。.") for p in parts[:-1] if p.rstrip("，,；;。."))
        tail = parts[-1].lstrip("，,；;。.") or parts[-1]
        joined = f"{body}，{tail}" if body else tail
        prefix_label = f"{dept}会诊意见：" if dept else "会诊意见："
        if dept and (joined.startswith(f"{dept}会诊") or f"{dept}会诊" in joined[:24]):
            labeled = joined
        elif not dept and joined.startswith("会诊意见"):
            labeled = joined
        else:
            labeled = f"{prefix_label}{joined}"
        text = f"{doc_date} {labeled}".strip() if doc_date and not labeled.startswith(doc_date) else labeled
        entries.append((doc_date or "9999-99-99", text, used_ids))

    entries.sort(key=lambda item: (item[0], item[1]))
    cards = []
    for idx, (_, text, used_ids) in enumerate(entries[:max_cards], 1):
        cards.append(
            {
                "card_id": f"PC{idx:02d}",
                "kind": "prior_consult",
                "text": text,
                "fact_ids": used_ids,
            }
        )
    return cards, {card["card_id"]: card for card in cards}


_DX_SPLIT_RE = re.compile(r"[；;\n]+|(?<=\S)(?<!\d)\s*(?=\d{1,2}[、.．]\s*[\u4e00-\u9fff])")
_DX_LEADING_NUM_RE = re.compile(r"^[（(]?\d{1,2}[）)、.．]\s*")
_DX_LABEL_PREFIX_RE = re.compile(r"^(?:(?:既有|初步|入院|出院|修正|补充|主要|其他|临床)?诊断[:：]?|[（(]?\d{1,2}[）).、．]\s*)+")
_DX_SUSPECTED_RE = re.compile(r"[?？]|待排|待查|待诊|拟诊|疑诊|可能|考虑|性质待定|待明确")
_DX_HISTORY_RE = re.compile(r"既往|病史|陈旧性")
_DX_NEGATED_RE = re.compile(r"^(?:患者)?(?:无|否认|排除|未见|未发现)")
_DX_DANGLING_RE = re.compile(r"(?:为|是|的|及|与|和|、|：|:|，|,|；|;)$")
_DX_CONNECTIVE_RE = re.compile(
    r"^(?:遂以|予以|加以|故以|并以|从而|因此|故拟|遂拟|拟行|拟予|考虑|建议|提示|以及|或者)$"
)
_DX_DIFFERENTIAL_OR_TEXTBOOK_RE = re.compile(
    r"鉴别诊断|需与[^。；;\n]{0,18}鉴别|常见于|多见于|好发于|典型表现为|临床表现为|主要表现为|"
    r"故暂不考虑|可基本排除|暂排除|排除[^。；;\n]{0,12}可能|不支持[^。；;\n]{0,12}诊断"
)
_DX_TCM_METHOD_RE = re.compile(r"^(?:治法|方用|方药|治则|处方|方选)\s*[:：]|汤加减|遂以|治宜")
_DX_PROCEDURE_ONLY_RE = re.compile(
    r"(?:^|(?:已|拟|遂|于\d{1,4}[-/年]\d{1,2}(?:[-/月]\d{1,2}日?)?))(?:在)?(?:全麻下|局麻下|硬膜外麻醉下|腰麻下)?行[^。；;\n]{0,28}(?:切除术|手术|活检术|穿刺术|置管术|造影术|引流术|吻合术)(?!后)"
)


_DX_CLINICAL_ASSESSMENT_RE = re.compile(
    r"^(?:患者)?(?:目前|现|今日)?(?:诊断[^，,。；;\n]{1,24}明确|考虑[^，,。；;\n]{1,24}(?:有|具备)手术指征)"
    r"|(?:有|具备|暂有)手术指征"
)
_DX_PUNCT_NORM = str.maketrans({"（": "(", "）": ")", "：": ":", "？": "?", "，": ",", "；": ";", "、": ","})


def is_noise_or_differential_diagnosis(text: str) -> bool:
    """过滤鉴别诊断教科书定义、阴性排除项、中医治法方药、纯手术操作名与阶段性查房判断句，防止污染诊断列表。"""
    cleaned = str(text or "").strip().rstrip("。.")
    if len(cleaned) < 2 or _DX_DANGLING_RE.search(cleaned) or _DX_CONNECTIVE_RE.fullmatch(cleaned):
        return True
    if _DX_DIFFERENTIAL_OR_TEXTBOOK_RE.search(cleaned):
        return True
    if _DX_NEGATED_RE.search(cleaned):
        return True
    if _DX_TCM_METHOD_RE.search(cleaned):
        return True
    if _DX_CLINICAL_ASSESSMENT_RE.search(cleaned):
        return True
    if _DX_PROCEDURE_ONLY_RE.search(cleaned) and "术后" not in cleaned:
        return True
    return False


def dx_semantic_key(text: str) -> tuple[str, str, str, str]:
    """提取诊断语义签名：(规范化主体含限定词, 确定性[confirmed/suspected], 时态[current/history], 极性[affirmed/negated])。

    严格区分已确诊与待排、现病与既往、肯定与否定、无限定与带限定诊断，不以简单子串包含误吞诊断。
    """
    compact = "".join(str(text or "").split())
    body = _DX_LABEL_PREFIX_RE.sub("", compact).strip("。.;；，,、:：\"' ")
    polarity = "negated" if _DX_NEGATED_RE.search(body) else "affirmed"
    temporality = "history" if _DX_HISTORY_RE.search(body) else "current"
    certainty = "suspected" if _DX_SUSPECTED_RE.search(body) else "confirmed"
    core = body.translate(_DX_PUNCT_NORM).strip("。.;；，,、:：（）()\"' ").lower()
    return (core, certainty, temporality, polarity)


def build_diagnosis_cards(
    facts: list[dict],
    *,
    raw_diagnoses: list[dict] | None = None,
    max_cards: int = 30,
) -> tuple[list[dict], dict[str, dict]]:
    """构造诊断直出卡（DX01..DXnn），严格过滤鉴别诊断定义、排除性表述、中医治法及纯手术名称。"""
    cards: list[dict] = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    # 若存在结构化原始诊断记录，优先将非空、非排除项纳入语义去重基线，但不虚构无 fact_id 的引用。
    structured_names: set[str] = set()
    for rd in raw_diagnoses or ():
        name = str(rd.get("diagnosis_name") or "").strip()
        if name:
            structured_names.add(dx_semantic_key(name)[0])
    for fact in facts or ():
        if not isinstance(fact, dict) or fact.get("category") != "诊断" or not fact.get("fact_id"):
            continue
        raw_q = clean_text(str(fact.get("quote") or ""))
        if not raw_q or is_noise_or_differential_diagnosis(raw_q):
            continue
        parts = [p.strip() for p in _DX_SPLIT_RE.split(raw_q) if p.strip()]
        if not parts:
            continue
        for part in parts:
            clean_part = _DX_LEADING_NUM_RE.sub("", part).strip()
            if is_noise_or_differential_diagnosis(clean_part):
                continue
            sem_key = dx_semantic_key(clean_part)
            if len(sem_key[0]) < 2 or sem_key in seen_keys:
                continue
            seen_keys.add(sem_key)
            cards.append(
                {
                    "card_id": f"DX{len(cards) + 1:02d}",
                    "kind": "diagnosis",
                    "text": clean_part,
                    "fact_ids": [str(fact["fact_id"])],
                }
            )
            if len(cards) >= max_cards:
                return cards, {c["card_id"]: c for c in cards}
    return cards, {c["card_id"]: c for c in cards}


def matches_structured_card_projection(
    text: str,
    refs: Iterable[object],
    *,
    all_lab_rows: Iterable[dict] | None = None,
) -> bool:
    """确定性核对句块文本是否与所引结构化行的标准趋势/检查直出模板逐字一致。

    若文本被模型或外部篡改任意数值、单位、日期、总检测次数、异常次数或结论，或超限摘要缺少全量去重检测引用，必然返回 False（绝不放行篡改）。
    """
    ref_list = [r for r in refs if getattr(r, "row", None)]
    if not ref_list:
        return False
    norm_text = _norm_space(clean_text(text)).strip("。.;；，, ")
    if not norm_text:
        return False

    # 1. 多点/单点同指标检验趋势直出投影校验（兼容 <=6 全量展示与 >6 显式省略摘要）
    if all("value" in r.row for r in ref_list):
        rows = [
            {
                **r.row,
                "fact_id": r.row.get("fact_id") or getattr(r, "fact_id", ""),
                "available_at": r.row.get("available_at") or getattr(r, "available_at", None),
            }
            for r in ref_list
        ]
        keys = {_metric_group_key(row) for row in rows}
        if len(keys) == 1:
            group_key = next(iter(keys))
            ordered_refs = _dedupe_metric_rows(rows)
            ref_ids = {str(r.get("fact_id") or "") for r in rows if r.get("fact_id")}

            if all_lab_rows is not None:
                case_metric_rows = [
                    row for row in all_lab_rows if isinstance(row, dict) and "value" in row and _metric_group_key(row) == group_key
                ]
                full_series = _dedupe_metric_rows(case_metric_rows) if case_metric_rows else ordered_refs
            else:
                full_series = ordered_refs

            full_abn_ids = {str(r.get("fact_id") or "") for r in full_series if _is_abnormal_lab(r) and r.get("fact_id")}
            # 绝不允许省略任何异常点而不纳入引用
            if full_abn_ids and not full_abn_ids.issubset(ref_ids):
                return False

            displayed_full, _ = _select_trend_points(full_series)
            actual_total = len(full_series)
            actual_abn = sum(1 for r in full_series if _is_abnormal_lab(r))
            shown_abn = sum(1 for r in displayed_full if _is_abnormal_lab(r))

            if actual_abn > shown_abn:
                # 超限摘要声称“共N次检测、完整依据见引用”，必须完整携带全部去重检测点引用（含未展示正常点）
                full_ids = {str(r.get("fact_id") or "") for r in full_series if r.get("fact_id")}
                if not full_ids.issubset(ref_ids):
                    return False
                rendered_sum = _norm_space(
                    render_lab_trend_text(
                        displayed_full,
                        total_count=actual_total,
                        total_abnormal_count=actual_abn,
                    )
                ).strip("。.;；，, ")
                if rendered_sum and norm_text == rendered_sum:
                    return True
                return False

            rendered = _norm_space(render_lab_trend_text(ordered_refs)).strip("。.;；，, ")
            if rendered and norm_text == rendered:
                return True

    # 2. 单条检查报告标准直出投影校验
    if len(ref_list) == 1 and "conclusion" in ref_list[0].row:
        row0 = {
            **ref_list[0].row,
            "available_at": ref_list[0].row.get("available_at") or getattr(ref_list[0], "available_at", None),
        }
        rendered = _norm_space(render_exam_card_text(row0)).strip("。.;；，, ")
        if rendered and norm_text == rendered:
            return True

    return False
