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
_ABNORMAL_INDICATORS = frozenset({"H", "HH", "L", "LL", "↑", "↓", "偏高", "偏低", "高", "低", "阳性", "异常", "A", "+", "++", "+++"})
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


def _metric_group_key(row: dict) -> tuple[str, str]:
    """按规范化项目名 + 规范化单位分组；单位不同绝不强行合并。"""
    name = _clean_item_display(row)
    key_name = re.sub(r"(?:测定|检查|检测|定量|定性)$", "", name).strip().lower() or name.lower()
    raw_unit = _norm_space(str(row.get("unit") or "")).lower()
    unit_key = _UNIT_NORM_MAP.get(raw_unit, raw_unit)
    return key_name, unit_key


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


def _select_trend_points(rows: list[dict]) -> list[dict]:
    """按时间顺序挑选趋势点位：<=3 点全保留；>=4 点强制保留首点、谷值、峰值、中间异常及末点。"""
    if len(rows) <= 3:
        return list(rows)

    selected_idx: set[int] = {0, len(rows) - 1}
    numeric_pts: list[tuple[int, Decimal]] = []
    for i, r in enumerate(rows):
        num = _parse_numeric(r.get("value"))
        if num is not None:
            numeric_pts.append((i, num))
        elif _is_abnormal_lab(r):
            selected_idx.add(i)

    if numeric_pts:
        min_idx = min(numeric_pts, key=lambda pair: (pair[1], pair[0]))[0]
        max_idx = max(numeric_pts, key=lambda pair: (pair[1], -pair[0]))[0]
        selected_idx.add(min_idx)
        selected_idx.add(max_idx)

    ordered = [rows[i] for i in sorted(selected_idx)]
    # 极端非数值多点时仍保首、末与关键异常，上限 5 点保持单句可读。
    if len(ordered) > 5:
        keep = [ordered[0]]
        middle = [r for r in ordered[1:-1] if _is_abnormal_lab(r)][:3]
        keep.extend(middle)
        keep.append(ordered[-1])
        ordered = keep
    return ordered


def _format_point_time(dt: datetime | None, *, include_hm: bool) -> str:
    if dt is None:
        return ""
    if include_hm and (dt.hour or dt.minute):
        return dt.strftime("%Y-%m-%d %H:%M")
    return dt.strftime("%Y-%m-%d")


def render_lab_trend_text(rows: list[dict]) -> str:
    """将同一指标按时间排序的点位渲染为确定性标准句块文本（兼容核验器逐点核对）。"""
    if not rows:
        return ""
    item_name = _clean_item_display(rows[-1])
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
            head = f"{t_str} {item_name} {val_unit}".strip()
        else:
            head = f"{t_str} {val_unit}".strip() if t_str else val_unit
        if head:
            parts.append(head)

    text = "，".join(parts)
    ref_range = _clean_ref_range(rows[-1].get("reference_range"))
    if ref_range and _parse_numeric(rows[-1].get("value")) is not None:
        text = f"{text}（参考{ref_range}）"
    return clean_text(text)


def build_lab_trend_cards(labs: list[dict], *, max_cards: int = 20) -> list[dict]:
    """按同指标同单位聚合结构化检验为 LT01..LTnn 趋势候选卡。"""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in labs or ():
        if not isinstance(row, dict):
            continue
        fid = str(row.get("fact_id") or "").strip()
        val = str(row.get("value") or "").strip()
        name = _clean_item_display(row)
        if not fid or not val or not name:
            continue
        groups[_metric_group_key(row)].append(row)

    scored: list[tuple[tuple[int, int, int, str], list[dict], str]] = []
    for (metric_key, _), raw_rows in groups.items():
        # 按时间升序稳定排序
        ordered = sorted(
            raw_rows,
            key=lambda r: (
                _row_time(r) or datetime.min,
                str(r.get("fact_id") or ""),
            ),
        )
        # 剔除同时间同值的精确重复行
        deduped: list[dict] = []
        seen_tv: set[tuple[str, str]] = set()
        for r in ordered:
            dt = _row_time(r)
            tv = (dt.isoformat() if dt else "", str(r.get("value") or "").strip())
            if tv in seen_tv:
                continue
            seen_tv.add(tv)
            deduped.append(r)

        selected = _select_trend_points(deduped)
        has_abn = any(_is_abnormal_lab(r) for r in deduped)
        distinct_vals = {str(r.get("value") or "").strip() for r in deduped}
        is_dynamic = len(distinct_vals) >= 2
        is_key_metric = bool(_KEY_CLINICAL_METRIC_RE.search(_clean_item_display(deduped[-1])))
        if not (has_abn or is_dynamic or is_key_metric):
            continue

        text = render_lab_trend_text(selected)
        if not text:
            continue
        # 优先排：异常且动态变化 > 异常关键指标 > 异常单点 > 动态变化 > 关键常规指标
        priority = (
            1 if has_abn else 0,
            1 if is_dynamic else 0,
            1 if is_key_metric else 0,
            str(selected[-1].get("report_time") or selected[-1].get("available_at") or ""),
        )
        scored.append((priority, selected, text))

    scored.sort(key=lambda item: item[0], reverse=True)
    cards: list[dict] = []
    for idx, (_, selected, text) in enumerate(scored[:max_cards], 1):
        cards.append(
            {
                "card_id": f"LT{idx:02d}",
                "kind": "lab_trend",
                "metric": _clean_item_display(selected[-1]),
                "text": text,
                "fact_ids": [str(r["fact_id"]) for r in selected],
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


def build_key_finding_cards(tables: dict) -> tuple[list[dict], dict[str, dict]]:
    """构造供模型选题的 key_finding_cards 清单及服务端只读查找表。"""
    cards = [
        *build_lab_trend_cards(tables.get("labs") or []),
        *build_exam_cards(tables.get("exams") or []),
    ]
    return cards, {card["card_id"]: card for card in cards}


_CONSULT_DEPT_GENERIC = frozenset(
    {"贵科", "我科", "本科", "他科", "相关科", "多学科", "临床科", "各科", "全科", "该科", "本病区"}
)
_CONSULT_SPECIALIST_HEADER_RE = re.compile(
    r"(?:^|[。；;，,\s：:!！])"
    r"(?:拟?请|邀请|经|由)?"
    r"([\u4e00-\u9fff]{2,12}(?:医学科|内科|外科|科|病区|中心|室))"
    r"(?:[\u4e00-\u9fff]{0,8}?(?:主任医师|副主任医师|主治医师|住院医师|医师))?"
    r"会诊(?:查房|意见|记录)"
)
_CONSULT_INVITE_HEADER_RE = re.compile(
    r"(?:拟?请|邀请)([\u4e00-\u9fff]{2,12}(?:医学科|内科|外科|科|病区|中心|室))会诊"
)


def extract_consultation_department(doc: dict) -> str:
    """严格从单份会诊文书自身结构字段或文书抬头提取会诊科室；无法确认时返回空串，绝不从相邻会诊猜测。"""
    if not isinstance(doc, dict):
        return ""
    if doc.get("document_type") != "consultation_record" and doc.get("category") != "consultation":
        return ""
    for field in ("consult_dept", "consultation_dept", "consult_dept_name"):
        val = str(doc.get(field) or "").strip()
        if val and val not in _CONSULT_DEPT_GENERIC:
            return val
    # 仅检索该篇会诊文书自身标题与开头 220 字抬头，避免受正文中“遵他科会诊意见”干扰。
    header_parts = [str(doc.get("title") or "").strip(), str(doc.get("content") or "")[:220]]
    for text in header_parts:
        if not text:
            continue
        for pat in (_CONSULT_SPECIALIST_HEADER_RE, _CONSULT_INVITE_HEADER_RE):
            m = pat.search(text)
            if m:
                dept = m.group(1).strip()
                if dept and dept not in _CONSULT_DEPT_GENERIC:
                    return dept
    return ""


def build_prior_consult_cards(
    facts: list[dict],
    *,
    scrub_fn=None,
    doc_depts: dict[str, str] | None = None,
    max_cards: int = 8,
) -> tuple[list[dict], dict[str, dict]]:
    """按会诊文书预聚合截止前会诊原文直出卡（PC01..PCnn），保留明确会诊科室与时间，避免改写会诊建议或错归科室。"""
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
            if not q or q in parts:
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
    cards: list[dict] = []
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
_DX_PREFIX_RE = re.compile(
    r"^(?:(?:既有|初步|入院|出院|修正|补充|主要|其他|待排|拟|临床)?诊断[:：]?|"
    r"(?:已确诊|确诊|拟诊|疑诊|待排|考虑)[:：]?|[（(]?\d+[）).、．]\s*)+"
)
_DX_DANGLING_RE = re.compile(r"(?:为|是|的|及|与|和|、|：|:|，|,|；|;)$")
_DX_CONNECTIVE_RE = re.compile(
    r"^(?:遂以|予以|加以|故以|并以|从而|因此|故拟|遂拟|拟行|拟予|考虑|建议|提示|以及|或者)$"
)


def _dx_norm_key(text: str) -> str:
    compact = "".join(str(text or "").split())
    compact = _DX_PREFIX_RE.sub("", compact)
    return compact.strip("。.;；，,、:：（）()\"' ").lower()


def build_diagnosis_cards(facts: list[dict], *, max_cards: int = 30) -> tuple[list[dict], dict[str, dict]]:
    """将 category=='诊断' 的病历事实拆分为原子诊断直出卡（DX01..DXnn），逐子项去重且不吞并复合诊断。"""
    cards: list[dict] = []
    seen_norms: list[str] = []
    for fact in facts or ():
        if not isinstance(fact, dict) or fact.get("category") != "诊断" or not fact.get("fact_id"):
            continue
        raw_q = clean_text(str(fact.get("quote") or ""))
        if not raw_q:
            continue
        parts = [p.strip() for p in _DX_SPLIT_RE.split(raw_q) if p.strip()]
        if not parts:
            continue
        for part in parts:
            clean_part = _DX_LEADING_NUM_RE.sub("", part).strip()
            stripped = clean_part.rstrip("。.")
            if len(stripped) < 2 or _DX_DANGLING_RE.search(stripped) or _DX_CONNECTIVE_RE.fullmatch(stripped):
                continue
            norm = _dx_norm_key(clean_part)
            if len(norm) < 2:
                continue
            # 仅当已有诊断完整包含当前候选时视为重复，绝不反向吞并较长诊断。
            if norm in seen_norms or (len(norm) >= 3 and any(norm in ex for ex in seen_norms)):
                continue
            seen_norms.append(norm)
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


def matches_structured_card_projection(text: str, refs: Iterable[object]) -> bool:
    """确定性核对句块文本是否与所引结构化行的标准趋势/检查直出模板逐字一致。

    若文本被模型或外部篡改任意数值、单位、日期或结论，必然返回 False（绝不放行篡改）。
    """
    ref_list = [r for r in refs if getattr(r, "row", None)]
    if not ref_list:
        return False
    norm_text = _norm_space(clean_text(text)).strip("。.;；，, ")
    if not norm_text:
        return False

    # 1. 多点/单点同指标检验趋势直出投影校验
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
            ordered = sorted(
                rows,
                key=lambda r: (
                    _row_time(r) or datetime.min,
                    str(r.get("fact_id") or ""),
                ),
            )
            rendered = _norm_space(render_lab_trend_text(ordered)).strip("。.;；，, ")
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
