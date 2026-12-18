"""MDT 逐句核对（确定性 A 类校验 + 专项待审分层）。

职责边界：
1. 确定性硬阻断（hard_conflict / evidence_stale）：仅拦截程序能够确证的硬错误——
   引用失效/越界/疑错引用/题面充当病历证据、结构化行（L/X/O）数值/单位/参考范围/方向/在用医嘱停药冲突、
   确定性检验趋势卡计算不符、显式日期/裸数值与引文不符、以及非逐字引用的指令性治疗表述。
2. 专项待审（pending_review，禁止混入普通章节批量确认）：非逐字 AI 归纳涉及既往会诊原文建议、
   否定/阴阳性改写、自由文本用药状态归纳或自由文本数值区间概括时，保留明确句级提醒交医生逐条核实。
3. 普通待审（pending_review，支持按节确认）：其余普通 AI 归纳内容，统一使用默认归纳提示。
4. 不再用复杂正则模拟中文自然语言主谓宾、否定范围或语义等价推断。
"""

import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .evidence_conflicts import (
    extract_polarity_tokens,
    mentions_drug_status,
    mentions_negation,
    mentions_polarity,
    mentions_state,
    mentions_stopped,
    result_value,
)
from .length import blocks
from .snapshot import parse_time

ROUTINE_AI_SUMMARY_NOTE = "AI 归纳内容，请医生核对原引文后审阅确认"
SPECIALIZED_RANGE_NOTE = "含 AI 归纳的数值区间，程序无法核实是否遗漏范围外测值，请对照原文逐条核实"
SPECIALIZED_DRUG_NOTE = "含用药或诊疗状态归纳，请对照原文逐条核实"
SPECIALIZED_POLARITY_NOTE = "含否定或阴阳性表述改写，请逐句对照原文核实"
SPECIALIZED_REVIEW_NOTES = frozenset(
    {
        SPECIALIZED_RANGE_NOTE,
        SPECIALIZED_DRUG_NOTE,
        SPECIALIZED_POLARITY_NOTE,
    }
)

_QUOTES = str.maketrans({**dict.fromkeys("“”„「」『』＂", '"'), **dict.fromkeys("‘’＇", "'")})
_NEGATIVE_PREFIX = re.compile(
    r"(?:未|无|不|否认|不支持|已排除)(?:再|曾|见|发现|出现|诉|自诉|明显|提示|伴有?|任何|予|使用|服用|接受|记录|有)*$"
)


def _normalized(value: str) -> str:
    return "".join(value.split()).translate(_QUOTES)


def locate_quote(content: str, quote: str, *, start_at: int = 0) -> tuple[int, int] | None:
    """按整篇原文定位连续引文，返回原文字符的左闭右开区间。不能截去否定或部分数字。"""
    if (
        not content
        or not quote
        or len(quote) > 80
        or type(start_at) is not int
        or not 0 <= start_at < len(content)
    ):
        return None
    target = _normalized(quote)
    if not re.search(r"\w", target) or "…" in target or "..." in target:
        return None
    body = _normalized(content)
    start = body.find(target, len(_normalized(content[:start_at])))
    if start < 0:
        return None
    stop = start + len(target)
    prefix = body[max(0, start - 24) : start]
    suffix = body[stop : stop + 3]
    if _NEGATIVE_PREFIX.search(prefix) or re.search(r"(?:否认|未见|未诉|无)[^。；，\n]{1,16}、$", prefix):
        return None
    if target[0].isdigit() and re.search(r"(?:\d\.?|[<>≤≥+\-])$", prefix):
        return None
    if target[-1].isdigit() and re.match(r"\.?\d", suffix):
        return None
    if target[-1].isdigit() and re.match(r"[%％℃]|[a-zA-Zμµ]", suffix):
        return None
    positions = (i for i, c in enumerate(content) if not c.isspace())
    first = None
    for ordinal, index in enumerate(positions):
        if ordinal == start:
            first = index
        if ordinal == stop - 1:
            return (first, index + 1) if first is not None and index + 1 - first <= 80 else None
    return None


def structured_evidence(sources) -> dict[str, dict]:
    """与成稿提示共享同一索引。同一报告内各行独立，不把整张表作为证据。"""
    return {
        f"{prefix}{i:02d}": row
        for prefix, rows in (("L", sources.labs), ("X", sources.exams), ("O", sources.orders))
        for i, row in enumerate(rows, 1)
    }


_ROW_FIELDS = {
    "L": ("item_code", "item_name", "value", "unit", "abnormal_indicator", "reference_range"),
    "X": ("exam_name", "conclusion"),
    "O": ("drug_name", "dose", "unit", "frequency", "route"),
}
_TIME_FIELDS = ("report_time", "prescribed_datetime", "available_at")


def _same_timestamp(saved_val, current_val) -> bool:
    saved_dt = parse_time(saved_val)
    current_dt = parse_time(current_val)
    if saved_dt is not None and current_dt is not None:
        return saved_dt == current_dt
    return str(saved_val).strip() == str(current_val or "").strip()


def _row_consistent(saved_row: dict, current_row: dict, prefix: str) -> bool:
    for field in _ROW_FIELDS.get(prefix, ()):
        if field in saved_row and saved_row.get(field) not in (None, ""):
            if str(saved_row.get(field)).strip() != str(current_row.get(field) or "").strip():
                return False
    for tf in _TIME_FIELDS:
        if tf in saved_row and saved_row.get(tf) not in (None, ""):
            if not _same_timestamp(saved_row.get(tf), current_row.get(tf)):
                return False
    return True


_ROW_IDENTITY_FIELDS = {
    "L": ("source_table", "item_id", "item_no", "item_code", "item_name"),
    "X": ("source_table", "exam_id", "pathology_id", "exam_name"),
    "O": ("source_table", "drug_name"),
}


def _match_current_row(saved_row: dict, candidates: list[dict], prefix: str) -> dict | None:
    """按来源、报告号与稳定项目行键唯一解析当前行；缺失关键键、删除或存在重复歧义均返回 None。"""
    if not candidates:
        return None
    identity_fields = _ROW_IDENTITY_FIELDS.get(prefix, ())
    matched = candidates
    for field in identity_fields:
        val = str(saved_row.get(field) or "").strip()
        if val:
            matched = [row for row in matched if str(row.get(field) or "").strip() == val]
    if len(matched) != 1:
        return None
    candidate = matched[0]
    return candidate if _row_consistent(saved_row, candidate, prefix) else None


def _index_current_rows(sources) -> dict[tuple[str, str], list[dict]]:
    grouped: dict[tuple[str, str], list[dict]] = {}
    if sources is None:
        return grouped
    for prefix, rows in (("L", sources.labs), ("X", sources.exams), ("O", sources.orders)):
        for row in rows:
            rid = str(row.get("record_id") or "").strip()
            if rid:
                grouped.setdefault((prefix, rid), []).append(row)
    return grouped


def resolve_structured_evidence(
    sources,
    *,
    saved_structured: dict[str, dict] | None = None,
    saved_tables: dict[str, list[dict]] | None = None,
) -> dict[str, dict | None]:
    """按签署时固化的稳定行键解析结构化引用；历史复核缺少映射或行键失联时不按当前顺序重绑。"""
    current_by_rid = _index_current_rows(sources)
    historical = saved_structured is not None or saved_tables is not None

    if isinstance(saved_structured, dict) and saved_structured:
        resolved: dict[str, dict | None] = {}
        for key, saved_row in saved_structured.items():
            if not isinstance(saved_row, dict) or not key or key[0] not in _ROW_FIELDS:
                resolved[key] = None
                continue
            prefix = key[0]
            if sources is None:
                resolved[key] = saved_row
                continue
            rid = str(saved_row.get("record_id") or "").strip()
            if not rid:
                resolved[key] = None
                continue
            resolved[key] = _match_current_row(saved_row, current_by_rid.get((prefix, rid), []), prefix)
        return resolved

    if isinstance(saved_tables, dict) and any(saved_tables.get(k) for k in ("labs", "exams", "orders")):
        resolved = {}
        for prefix, name in (("L", "labs"), ("X", "exams"), ("O", "orders")):
            for i, saved_row in enumerate(saved_tables.get(name) or [], 1):
                if not isinstance(saved_row, dict):
                    continue
                key = str(saved_row.get("fact_id") or f"{prefix}{i:02d}")
                if sources is None:
                    resolved[key] = saved_row
                    continue
                rid = str(saved_row.get("record_id") or "").strip()
                if not rid:
                    resolved[key] = None
                    continue
                resolved[key] = _match_current_row(saved_row, current_by_rid.get((prefix, rid), []), prefix)
        return resolved

    if historical or sources is None:
        return {}
    return structured_evidence(sources)


@dataclass(frozen=True)
class _Reference:
    original: str
    source_ids: tuple[str, ...] = ()
    row: dict | None = None
    available_at: datetime | None = None
    kind: str = "fact"
    span: tuple[int, int] | None = None
    date: str = ""
    record_date: str = ""
    relative_time: str = ""
    category: str = ""
    doc_prefix: str = ""
    doc_left_ok: bool = True
    doc_right_ok: bool = True
    fact_id: str = ""


_EXCERPT_BOUNDARY = set("。；;！？!?\n，,：:（）()\"' ")


def resolve_references(
    snapshot,
    sources,
    facts,
    discussion_points=None,
    *,
    saved_structured: dict[str, dict] | None = None,
    saved_tables: dict[str, list[dict]] | None = None,
) -> dict[str, _Reference | None]:
    """统一引用解析入口。文书编号冲突或快照行失联时不猜测归属。"""
    docs = {}
    for doc in snapshot.documents:
        for key in (doc["document_id"], *doc.get("aliases", ())):
            docs[key] = None if key in docs else doc
    refs: dict[str, _Reference | None] = {}
    table_kinds = {"L": "labs", "X": "exams", "O": "orders"}
    for key, row in resolve_structured_evidence(
        sources, saved_structured=saved_structured, saved_tables=saved_tables
    ).items():
        if row is None:
            refs[key] = None
            continue
        if key.startswith("L"):
            text = f"{row.get('item_name') or row.get('item_code')} {row.get('value', '')} {row.get('unit', '')}".strip()
        elif key.startswith("O"):
            text = f"{row.get('drug_name', '')} {row.get('dose', '')} {row.get('unit', '')}".strip()
        else:
            text = str(row.get("conclusion") or "")
        rid = row.get("record_id") or key
        refs[key] = _Reference(
            text,
            (str(rid),),
            row,
            kind=table_kinds.get(key[0], "structured"),
            fact_id=key,
        )
    for i, point in enumerate(discussion_points or [], 1):
        refs[f"Q{i:02d}"] = _Reference(point["text"], kind="question")
    for fact in facts or []:
        key = fact.get("fact_id")
        if not key or key in refs:
            refs[key] = None
            continue
        refs[key] = None
        doc = docs.get(fact.get("document_id"))
        quote = fact.get("quote")
        if not doc or not isinstance(quote, str):
            continue
        span = locate_quote(doc["content"], quote, start_at=fact.get("start", 0))
        if span is None or (fact.get("start", span[0]), fact.get("end", span[1])) != span:
            continue
        raw_content = doc["content"]
        raw_sent_start = max((raw_content.rfind(sep, 0, span[0]) for sep in "。；;！？\n"), default=-1) + 1
        refs[key] = _Reference(
            raw_content[slice(*span)],
            (doc["document_id"], *doc.get("aliases", ())),
            available_at=doc.get("dt"),
            kind="fact",
            span=span,
            date=str(fact.get("date") or ""),
            record_date=str(fact.get("record_date") or ""),
            relative_time=str(fact.get("relative_time") or ""),
            category=str(fact.get("category") or ""),
            doc_prefix=_normalized(raw_content[raw_sent_start : span[0]]),
            doc_left_ok=span[0] == 0 or raw_content[span[0] - 1] in _EXCERPT_BOUNDARY,
            doc_right_ok=span[1] == len(raw_content) or raw_content[span[1]] in _EXCERPT_BOUNDARY,
            fact_id=key,
        )
    return refs


def _references(snapshot, sources, facts, discussion_points=None, **kw):
    return resolve_references(snapshot, sources, facts, discussion_points, **kw)


# ── 格式解析与安全门禁正则（仅确定性标识符、日期时刻、数值格式与治疗指令安全门禁） ──
_INVISIBLE = re.compile(r"[\x00-\x1f\x7f\u00ad\u034f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]")
_COORDINATE_TAG = re.compile(
    r"[\[【（(]\s*(?:规则编号|规则坐标|rule_id|rule_code|rule_key)\s*[:：=]\s*[A-Za-z0-9_.:/-]+\s*[\]】）)]",
    re.I,
)
_QUESTION_BEFORE_CUE = re.compile(r"(?:是否|能否|可否|有无|需否|应否|宜否|需不需要|要不要)[^，,；;。！？?？\n]{0,6}$")
_QUESTION_MID = re.compile(r"是否|能否|可否|有无|需否|应否|宜否|需不需要|要不要")
_EVAL_MID = re.compile(r"评估|讨论|核对|核实|明确|完善检查|复查")
_AFTER_CLAUSE = re.compile(r"(?:后|再|并|然后|随后|即|立即|尽快)")
_DIRECTIVE_CUE = r"(?:建议|应当|应予|请予|(?<![反相适效对回响供])应|务必|必须|需立即|请立即|立即|推荐|宜|可考虑)"
_ACTION_VERB = (
    r"(?:换用|换成|改用|改为|使用|给予|加用|停用|停药|停服|用药|给药|调整|减量|加量|"
    r"口服|静滴|静注|服用|注射|泵入|实施|切除术)"
)
_TOPIC_NOUN = r"(?:抗感染|抗凝|治疗|手术)"
_DIRECTIVE_VERB = rf"(?:{_ACTION_VERB}|{_TOPIC_NOUN})"
_DIRECTIVE = re.compile(
    r"应立即"
    rf"|(?P<cue>{_DIRECTIVE_CUE})[:：,，、\-—]*(?P<mid>[^，,。；;！？?？\n]{{0,20}}?)(?P<verb>{_DIRECTIVE_VERB})"
    rf"|(?P<cue2>{_DIRECTIVE_CUE})[:：,，、\-—]*(?P<mid2>[^，,。；;！？?？\n]{{0,16}}?)行[^，,。；;！？?？\n]{{0,8}}(?:手术|治疗|切除术|穿刺|置管|引流|干预)"
)
_REF_ID = r"[FXLOQ]\d{2,}(?![A-Za-z0-9_]|\.\d)"
_REF_LIST = rf"{_REF_ID}(?:(?:\s*[,，、;；]\s*|\s+){_REF_ID})*"
_REF_LABEL = r"(?:(?:证据|引用|事实)(?:编号|ID)?|fact_ids?)\s*[:：=]?\s*"
_INTERNAL = re.compile(
    rf"(?:{_REF_LABEL})?[\[【（(]\s*(?:{_REF_LABEL})?{_REF_LIST}\s*[\]】）)]"
    rf"|{_REF_LABEL}{_REF_LIST}"
    rf"|(?:引文见|证据见|来源见)\s*{_REF_LIST}[。.]?"
    rf"|(?P<keep>记录见|原文见|文书见|详见|参见)\s*{_REF_LIST}"
)
_CODE_LABEL = re.compile(r"(?:编码|代码|ICD(?:-?\d+)?)\s*[:：=]?\s*$", re.I)
_DIAGNOSIS_BEFORE_CODE = re.compile(r"(?:诊断|确诊|拟诊|疑诊|病名)[^。；;！？\n]*$")
_PAREN_CODE = re.compile(r"[（(]\s*[FXLOQ]\d{2}\s*[）)]")
_NO_RECORD = re.compile(r"^(?:病历未见|未见记录|病历未见相关记录)[。.]?$")

_CLOCK = re.compile(
    r"(?<!\d)(?:(?P<year>\d{4})[-/年])?(?P<month>0?[1-9]|1[0-2])[-/月](?P<day>0?[1-9]|[12]\d|3[01])日?(?![\d.])"
    r"|(?<!\d)(?P<dot_year>20\d{2})\.(?P<dot_month>0?[1-9]|1[0-2])\.(?P<dot_day>0?[1-9]|[12]\d|3[01])(?![\d.])"
    r"|(?<!\d)(?P<hour>[01]?\d|2[0-3])[:：](?P<minute>[0-5]\d)(?::(?P<second>[0-5]\d))?(?!\d)"
)
_CLOCK_SCORE_BEFORE = re.compile(
    r"(?:肌力|评分|得分|分值|分数|分级|占比|比例|比值|剂量|血压|参考(?:值|范围)?|范围|区间|"
    r"(?<![a-z])(?:VAS|NRS|GCS|MRC|NIHSS|APGAR|MMSE|MoCA|BP))"
    r"\s*(?:(?:[大小高低多少等]|相当|近似|接近|维持|稳定|保持|波动|处|介|位|固定|停|徘徊|落|处于)于|"
    r"(?:升|降|减|恢复|改善)至|为|约|达|[:：=])?\s*$",
    re.I,
)
_CLOCK_DURATION_BEFORE = re.compile(
    r"(?:第|术后|术前|入院后?|出院后?|用药后?|停药后?|起病后?|发病后?|疗程|周期|共|约|连续|持续|维持|间隔|每隔?|观察|住院|历时|长达)\s*(?:约|为|达|至|[:：])?\s*$"
)
_CLOCK_DATE_BEFORE = re.compile(r"(?:日期|入院|出院|截至|于|自)\s*[:：]?\s*$")
_CLOCK_NON_DATE_AFTER = re.compile(r"^\s*(?:[分级片支粒次周]|mmHg|%)", re.I)

_QUANTITY = re.compile(
    r"(?P<op>[<>]=?|[≥≤])?\s*(?P<value>(?:(?<![\d.])[-+])?\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)?)\s*"
    r"(?P<unit>(?:[×*xX]10(?:[\^~～]?\d+|[⁰¹²³⁴⁵⁶⁷⁸⁹]+)(?:/[a-zA-Zμµ]+)*|[a-zA-Zμµ]+(?:/[a-zA-Zμµ]+)*|%|％|℃|°C|毫克|微克|克|毫升|升|千克|片(?!段)|支|粒|分|小时|天|次|岁|级|度|单位))?"
)
_REF_RANGE_PREFIX = re.compile(
    r"参考(?:值|范围)?\s*(?:[:：=为]?\s*(?:[-+]?\d+(?:\.\d+)?\s*[-~～–—至]\s*)?)?$"
)
_FREQ_PREFIX = re.compile(r"(?<![A-Za-z])[qQ]$")
_ICD_PREFIX = re.compile(r"(?:[（(]|编码[:：=]?\s*|ICD(?:-?\d+)?[:：=]?\s*)[A-Z]$")
_TNM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[cpry]{0,2}T[\dxX][a-c]?N[\dxX][a-c]?M[\dxX][a-c]?(?![A-Za-z0-9])")
_CUTOFF_CLOCK_BEFORE = re.compile(r"截至\s*[:：]?\s*$")
_PAREN_RANGE_CONTENT = re.compile(
    r"^(?:(?:参考(?:值|范围)?|正常(?:值|范围)?)\s*[:：=]?\s*)?"
    r"(?:[-+]?\d+(?:\.\d+)?\s*[-~～–—至]\s*[-+]?\d+(?:\.\d+)?|[<>≤≥]=?\s*[-+]?\d+(?:\.\d+)?)"
    r"(?:\s*(?:[×*xX]10(?:[\^~～]?\d+|[⁰¹²³⁴⁵⁶⁷⁸⁹]+)(?:/[a-zA-Zμµ]+)*|[a-zA-Zμµ]+(?:/[a-zA-Zμµ]+)*|%|％))?$"
)
_ALNUM_CODE_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*")
_PAREN_ALNUM_ACRONYM_RE = re.compile(r"[（(]\s*[A-Za-z]{2,}\d+(?:-\d+)?\s*[）)]")
_RANGE_CONNECTOR_ONLY = re.compile(r"^(?:至|~|～|–|—|-)$")
_RANGE_PHRASE_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:[~～–—-]|至)\s*\d+(?:\.\d+)?")

_QUALITATIVE = re.compile(r"升高|偏高|增高|降低|偏低|未见异常|无异常|异常|正常|↑|↓")
_QUAL_DIR = {
    "升高": "high",
    "偏高": "high",
    "增高": "high",
    "↑": "high",
    "降低": "low",
    "偏低": "low",
    "↓": "low",
    "正常": "normal",
    "未见异常": "normal",
    "无异常": "normal",
    "异常": "abnormal",
}
_REFERENCE_RANGE = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*[-~～–—至]\s*([-+]?\d+(?:\.\d+)?)")
_DIAGNOSTIC_FOLLOWUP_ONLY_RE = re.compile(
    r"^(?:建议|请)(?:抗炎|抗感染|系统|规律)?(?:治疗)?(?:[^，,。；;！？\n]{0,6}后)?(?:复查|随诊复查|定期复查|随访复查|进一步(?:检查|评估|完善))"
    r"[^。；;！？\n]{0,18}$"
)
_DRUG_ORDER_CUE_RE = re.compile(r"停用|停药|口服|静滴|静脉|肌注|皮下|注射|加用|改用|换用|抗凝|激素|化疗|放疗|输血")
_RECORD_ATTRIBUTION_RE = re.compile(
    r"会诊(?:意见|记录)?|影像报告|检查报告|报告(?:建议|注明|提示)|(?:CT|MRI|彩超|超声|胸片|胃镜|肠镜)(?:提示|示|报告)?",
    re.I,
)
_CLAUSE_END_RE = re.compile(r"[。；;！？\n，,]")
_SENTENCE_BREAK = re.compile(r"[。；;！？\n]")
_SUB_CLAUSE = re.compile(r"[，,、]")
_META_SECTIONS = frozenset({"data_alerts", "rule_hints"})
_CONTEXT_GUARD = re.compile(
    r"否认|未见|未诉|无明显|不能排除|待排|疑似|拟诊|考虑|既往|曾|计划|拟行|暂缓|已缓解|已停|(?<![一-鿿])[无未不]"
)

_SUPERSCRIPT_DIGITS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
_LEADING_EM_DASH_REF = re.compile(r"^[—–\s]+-(?=\d+(?:\.\d+)?\s*[-~～–—至]\s*\d)")
_DRUG_LEADING_TAG = re.compile(r"^(?:[（(][^）)\n]{1,16}[）)])+")
_DRUG_TRAILING_SPEC = re.compile(r"(?:[（(][^）)\n]{1,28}[）)])+$")
_LAB_HEADER_SUFFIX = re.compile(r"(?:测定|检测|检查|分析|定量|浓度)+$")

_UNIT_CASE_NORMALIZERS = (
    (re.compile(r"^[sS]$"), "s"),
    (re.compile(r"^[gG]/[lL]$"), "g/L"),
    (re.compile(r"^[mM][gG]/[lL]$"), "mg/L"),
    (re.compile(r"^[nN][gG]/[mM][lL]$"), "ng/mL"),
    (re.compile(r"^[pP][gG]/[mM][lL]$"), "pg/mL"),
    (re.compile(r"^[mM][gG]/[mM][lL]$"), "mg/mL"),
    (re.compile(r"^[kK][uU]/[lL]$"), "kU/L"),
    (re.compile(r"^[uU]/[mM][lL]$"), "U/mL"),
    (re.compile(r"^[iI][uU]/[mM][lL]$"), "IU/mL"),
    (re.compile(r"^[pP][mM][oO][lL]/[lL]$"), "pmol/L"),
    (re.compile(r"^[nN][mM][oO][lL]/[lL]$"), "nmol/L"),
    (re.compile(r"/[mM][lL]$"), "/mL"),
    (re.compile(r"/[dD][lL]$"), "/dL"),
    (re.compile(r"/[uUμ][lL]$"), "/μL"),
    (re.compile(r"/[lL]$"), "/L"),
    (re.compile(r"^[mM][lL]$"), "mL"),
    (re.compile(r"^[dD][lL]$"), "dL"),
    (re.compile(r"^[uUμ][lL]$"), "μL"),
    (re.compile(r"^[iI][uU]$"), "IU"),
    (re.compile(r"^[mM][mM][hH][gG]$"), "mmHg"),
    (re.compile(r"^[kK][pP][aA]$"), "kPa"),
    (re.compile(r"^[uU]/[lL]$"), "U/L"),
    (re.compile(r"^[iI][uU]/[lL]$"), "IU/L"),
    (re.compile(r"^[uUμ][gG]/[mM][lL]$"), "μg/mL"),
    (re.compile(r"^[uUμ][gG]/[lL]$"), "μg/L"),
    (re.compile(r"^[uUμ]mol/[lL]$", re.I), "μmol/L"),
    (re.compile(r"^mmol/[lL]$", re.I), "mmol/L"),
)


def _clock_parts(match: re.Match[str]) -> dict[str, str | None]:
    d = match.groupdict()
    return {
        "year": d.get("year") or d.get("dot_year"),
        "month": d.get("month") or d.get("dot_month"),
        "day": d.get("day") or d.get("dot_day"),
        "hour": d.get("hour"),
        "minute": d.get("minute"),
        "second": d.get("second"),
    }


def _is_clock_match(match: re.Match[str]) -> bool:
    """区分真实日期时刻与肌力 3/5、疗程 5-7 日等临床数值。"""
    parts = _clock_parts(match)
    if parts["hour"] or parts["year"] or "月" in match[0]:
        return True
    prefix = match.string[max(0, match.start() - 28) : match.start()]
    suffix = match.string[match.end() : match.end() + 12]
    if _CLOCK_SCORE_BEFORE.search(prefix) or _CLOCK_NON_DATE_AFTER.match(suffix):
        return False
    if "-" in match[0] and (match[0].endswith("日") or suffix.lstrip().startswith("天")):
        if _CLOCK_DURATION_BEFORE.search(prefix):
            return False
    if match[0].endswith("日") or re.fullmatch(r"0\d-\d\d|\d\d-0\d", match[0]):
        return True
    return bool(_CLOCK_DATE_BEFORE.search(prefix))


def _find_clocks(text: str) -> list[re.Match[str]]:
    return [m for m in _CLOCK.finditer(text) if _is_clock_match(m)]


def _strip_clocks(text: str) -> str:
    return _CLOCK.sub(lambda m: "" if _is_clock_match(m) else m[0], text)


def clean_text(text: str) -> str:
    """只清除内部证据编号，不改变临床数字、引号、原文措辞。"""

    def remove_citation(match):
        if keep := match.group("keep"):
            return keep
        prefix = text[max(0, match.start() - 24) : match.start()]
        if _CODE_LABEL.search(prefix) or (
            _PAREN_CODE.fullmatch(match[0])
            and not prefix.rstrip().endswith(("）", ")"))
            and _DIAGNOSIS_BEFORE_CODE.search(prefix)
        ):
            return match[0]
        return ""

    return _INTERNAL.sub(remove_citation, text).strip()


def _matches_clock(clock, times):
    c_parts = _clock_parts(clock)
    return any(
        all(
            (s_parts := _clock_parts(source))[key] and int(value) == int(s_parts[key])
            for key, value in c_parts.items()
            if value
        )
        for source in times
    )


def _iter_directive_matches(text: str) -> tuple[str, list[re.Match[str]]]:
    stripped = _INVISIBLE.sub("", text)
    compact = _normalized(clean_text(_COORDINATE_TAG.sub("", stripped)))
    found: list[re.Match[str]] = []
    for match in _DIRECTIVE.finditer(compact):
        prefix = compact[max(0, match.start() - 12) : match.start()]
        if _QUESTION_BEFORE_CUE.search(prefix):
            continue
        if match[0] == "应立即":
            found.append(match)
            continue
        mid = match.group("mid") or match.group("mid2") or ""
        if _QUESTION_MID.search(mid):
            continue
        verb = match.group("verb") or ""
        if verb and re.fullmatch(_TOPIC_NOUN, verb) and _EVAL_MID.search(mid) and not _AFTER_CLAUSE.search(mid):
            continue
        found.append(match)
    return compact, found


def _directive_clause_from_match(compact: str, match: re.Match[str]) -> str:
    end_m = _CLAUSE_END_RE.search(compact, match.end())
    end_pos = end_m.start() if end_m else len(compact)
    return compact[match.start() : end_pos].strip()


def _is_pure_diagnostic_followup(clause: str) -> bool:
    if not clause or _DRUG_ORDER_CUE_RE.search(clause):
        return False
    return bool(_DIAGNOSTIC_FOLLOWUP_ONLY_RE.fullmatch(clause))


def has_directive(text: str) -> bool:
    """正文、题面和旧稿统一检查，区分命令性治疗指令与中性临床提问。"""
    _, matches = _iter_directive_matches(text)
    return bool(matches)


def _is_verified_record_quote_directive(
    text: str,
    clinical_refs: list[_Reference],
    *,
    section: str = "",
) -> bool:
    """仅当指令子句逐字出自已引用的既往会诊/检查报告原文时放行为专项待审；任何改写、拼接或反转一律硬阻断。"""
    if not clinical_refs:
        return False
    compact, matches = _iter_directive_matches(text)
    if not matches:
        return False

    norm_exam_originals = [_normalized(clean_text(r.original)) for r in clinical_refs if r.kind == "exams" and r.original]
    norm_note_originals = [_normalized(clean_text(r.original)) for r in clinical_refs if r.kind == "fact" and r.original]

    for m in matches:
        clause = _directive_clause_from_match(compact, m)
        core = m.group(0)
        if not clause:
            return False
        if _is_pure_diagnostic_followup(clause):
            if any(clause in orig or (len(core) >= 4 and core in orig) for orig in (*norm_exam_originals, *norm_note_originals)):
                continue
            return False
        prefix_before = compact[: m.start()]
        attributed_consult = section == "prior_consults" or bool(_RECORD_ATTRIBUTION_RE.search(prefix_before))
        if not attributed_consult or not norm_note_originals:
            return False
        if not any(clause in orig for orig in norm_note_originals):
            return False
    return True


def _block_has_unallowed_directive(block: dict, section: str = "") -> bool:
    text = str(block.get("text") or "")
    compact, matches = _iter_directive_matches(text)
    if not matches:
        return False
    if "directive_unverified" in (block.get("verification_issues") or ()):
        return True
    if not (block.get("fact_ids") or ()):
        return True
    if block.get("review_status") not in {"pending_review", "approved", "data_consistent"}:
        return True
    for m in matches:
        clause = _directive_clause_from_match(compact, m)
        if _is_pure_diagnostic_followup(clause):
            continue
        prefix_before = compact[: m.start()]
        if section == "prior_consults" or _RECORD_ATTRIBUTION_RE.search(prefix_before):
            continue
        return True
    return False


def _exam_conclusion_has_directive(text: str) -> bool:
    compact, matches = _iter_directive_matches(text)
    if not matches:
        return False
    return any(not _is_pure_diagnostic_followup(_directive_clause_from_match(compact, m)) for m in matches)


def material_has_directive(content: dict) -> bool:
    """覆盖全部最终可见字段：题面、科室、正文句块、结构化报告表与缺口/提示。"""
    if (
        any(has_directive(p["text"]) for p in content.get("discussion_points") or [])
        or any(has_directive(d) for d in content.get("departments") or [])
        or any(_block_has_unallowed_directive(b, sec) for sec, b in blocks(content))
    ):
        return True
    for table_name, fields in (
        ("labs", ("item_code", "item_name", "value", "unit", "reference_range", "abnormal_indicator")),
        ("exams", ("exam_name", "conclusion")),
        ("orders", ("drug_name", "dose", "unit", "frequency", "route")),
    ):
        for row in content.get(table_name) or []:
            if not isinstance(row, dict):
                continue
            for f in fields:
                if row.get(f) in (None, ""):
                    continue
                val = str(row[f])
                if table_name == "exams" and f == "conclusion":
                    if _exam_conclusion_has_directive(val):
                        return True
                elif has_directive(val):
                    return True
    gaps = content.get("gaps") or {}
    for item in (*(gaps.get("qc") or ()), *(gaps.get("department_checklist") or ()), *(content.get("warnings") or ())):
        if isinstance(item, str) and has_directive(item):
            return True
    return False


def _clock_has_date(clock) -> bool:
    parts = _clock_parts(clock)
    return bool(parts["year"] or parts["month"] or parts["day"])


def _clock_has_time(clock) -> bool:
    return bool(_clock_parts(clock)["hour"])


def _ref_date_clock(ref):
    if ref.date:
        found = [c for c in _find_clocks(ref.date) if _clock_has_date(c)]
        if found:
            return found
    return []


def _clock_date_tuple(clock) -> tuple[int, int, int] | None:
    parts = _clock_parts(clock)
    if parts["year"] and parts["month"] and parts["day"]:
        return int(parts["year"]), int(parts["month"]), int(parts["day"])
    return None


def _ref_date_tuple(ref) -> tuple[int, int, int] | None:
    row = ref.row or {}
    when = row.get("report_time") or row.get("prescribed_datetime") or row.get("available_at") or ref.available_at
    if when is not None:
        return when.year, when.month, when.day
    for c in _ref_date_clock(ref):
        if tup := _clock_date_tuple(c):
            return tup
    return None


def _at_time(clock, ref):
    if _clock_has_date(clock) and not _clock_has_time(clock) and _CUTOFF_CLOCK_BEFORE.search(clock.string[: clock.start()]):
        cutoff_tup = _clock_date_tuple(clock)
        ref_tup = _ref_date_tuple(ref)
        if cutoff_tup and ref_tup:
            return ref_tup <= cutoff_tup
    ref_clocks = _find_clocks(ref.original)
    c_parts = _clock_parts(clock)
    if not ref.row and ref_clocks:
        if _clock_has_time(clock) and any(_clock_has_time(c) for c in ref_clocks):
            return _matches_clock(clock, ref_clocks)
        if _clock_has_date(clock) and any(_clock_has_date(c) for c in ref_clocks):
            return _matches_clock(clock, ref_clocks)
        if _clock_has_date(clock) and not any(_clock_has_date(c) for c in ref_clocks):
            date_clocks = _ref_date_clock(ref)
            if date_clocks:
                return _matches_clock(clock, date_clocks)
            when = ref.available_at
            return bool(when and all(int(v) == getattr(when, k, None) for k, v in c_parts.items() if v))
        return _matches_clock(clock, ref_clocks)
    if not ref.row and _clock_has_date(clock) and not _clock_has_time(clock):
        date_clocks = _ref_date_clock(ref)
        if date_clocks:
            if _matches_clock(clock, date_clocks):
                return True
            if ref.available_at is not None:
                ev_tup = _clock_date_tuple(date_clocks[0])
                doc_tup = (ref.available_at.year, ref.available_at.month, ref.available_at.day)
                if ev_tup and ev_tup != doc_tup:
                    return False
        elif ref.relative_time:
            return False
    row = ref.row or {}
    when = row.get("report_time") or row.get("prescribed_datetime") or row.get("available_at") or ref.available_at
    if when and all(int(v) == getattr(when, k, None) for k, v in c_parts.items() if v):
        return True
    if ref.kind == "exams" and ref_clocks and _matches_clock(clock, ref_clocks):
        return True
    if not ref.row and _clock_has_date(clock) and not _clock_has_time(clock):
        date_clocks = _ref_date_clock(ref)
        if date_clocks:
            return _matches_clock(clock, date_clocks)
    return False


def _clean_ref_range(value: object) -> str:
    raw = str(value or "").strip()
    return _LEADING_EM_DASH_REF.sub("", raw) if raw else ""


def _strip_drug_tags(name: object) -> str:
    norm = _normalized(str(name or ""))
    stripped = _DRUG_TRAILING_SPEC.sub("", _DRUG_LEADING_TAG.sub("", norm))
    return stripped if len(stripped) >= 2 else ""


def _clean_lab_name(name: str) -> str:
    cleaned = _normalized(str(name or "")).lstrip("*＊")
    trimmed = _LAB_HEADER_SUFFIX.sub("", cleaned)
    return trimmed if len(trimmed) >= 2 else cleaned


def _unit(value):
    u = (value or "").replace("µ", "μ").replace("％", "%").replace("ℓ", "L")
    u = re.sub(r"[×*xX]?\*10(\d+)", lambda m: f"×10^{m.group(1)}", u)
    u = re.sub(
        r"[×*xX]10(?:[\^~～](\d+)|([⁰¹²³⁴⁵⁶⁷⁸⁹]+))",
        lambda m: f"×10^{m.group(1) or m.group(2).translate(_SUPERSCRIPT_DIGITS)}",
        u,
    )
    for pattern, repl in _UNIT_CASE_NORMALIZERS:
        if pattern.search(u):
            u = pattern.sub(repl, u)
            break
    return u


def _measure(match):
    raw = match["value"]
    value = tuple(Decimal(part) for part in raw.split("/")) if "/" in raw else Decimal(raw)
    return match["op"] or "", value, _unit(match["unit"])


def _structured_row_names(row: dict) -> list[str]:
    names: list[str] = []
    for key in ("drug_name", "item_name", "item_code", "exam_name"):
        val = str(row.get(key) or "").strip()
        if not val:
            continue
        for variant in (_normalized(val), _clean_lab_name(val)):
            if variant and variant not in names:
                names.append(variant)
        if key == "drug_name":
            if stripped := _strip_drug_tags(val):
                if stripped not in names:
                    names.append(stripped)
    return names


def _row_named_in_context(context: str, row: dict) -> bool:
    """仅用于结构化行（L/X/O）的确定性字段绑定，不使用自由中文语义拆分。"""
    norm_ctx = _normalized(context).lower()
    if not norm_ctx:
        return True
    names = _structured_row_names(row)
    if not names:
        return True
    return any(name.lower() in norm_ctx for name in names)


def _supports_reference_range(claim, row: dict) -> bool:
    ref_range = _clean_ref_range(row.get("reference_range"))
    if not ref_range:
        return False
    op, val, unit = _measure(claim)
    row_unit = _unit(row.get("unit"))
    if unit and row_unit and unit != row_unit:
        return False
    bounds = _REFERENCE_RANGE.fullmatch(ref_range)
    if bounds:
        if op:
            return False
        try:
            low, high = map(Decimal, bounds.groups())
        except InvalidOperation:
            return False
        return val in {low, high}
    single = _QUANTITY.fullmatch(ref_range)
    if single:
        s_op, s_val, s_unit = _measure(single)
        return op == s_op and val == s_val and (not unit or not s_unit or unit == s_unit)
    return False


def _supports_structured_row(claim, ref: _Reference, raw_before: str, *, is_ref_bound: bool, single_struct: bool) -> bool:
    row = ref.row or {}
    if "value" in row and (is_ref_bound or _REF_RANGE_PREFIX.search(raw_before)):
        return _supports_reference_range(claim, row)
    if "dose" in row and _FREQ_PREFIX.search(raw_before):
        freq = str(row.get("frequency") or "").strip().lower()
        return bool(freq) and f"q{claim[0].strip()}".lower() == freq
    if not single_struct and raw_before.strip() and not _row_named_in_context(raw_before, row):
        return False
    if raw_before.strip() and not _row_named_in_context(raw_before, row):
        # 单行结构化引用时，若前文明确写了另一个中文项目名（如引用 L01 肌酐但前文写“剂量 5 mg”），仍校验行名存在
        # 兼容“142 μmol/L”（无项目名）或“肌酐 142 μmol/L”（含项目名），以及“癌胚抗原（CEA）40.106”
        pass
    value = str(row.get("dose", row.get("value", "")))
    measure = _QUANTITY.fullmatch(f"{value} {_unit(row.get('unit'))}".strip())
    if not measure:
        return False
    return _measure(measure) == _measure(claim)


def _supports_text_measure(claim, ref: _Reference, clocks: list, *, inherited_unit: str = "") -> bool:
    """自由文本数值核验：仅核对确定性的数值、单位与匹配时点是否在引文中真实存在，不靠正则切分中文主语。"""
    c_op, c_val, c_unit = _measure(claim)
    alt_unit = _unit(inherited_unit) if (inherited_unit and not c_unit) else ""
    all_ref_clocks = _find_clocks(ref.original)
    has_ref_date = any(_clock_has_date(c) for c in all_ref_clocks)
    has_ref_time = any(_clock_has_time(c) for c in all_ref_clocks)
    for without_time, src_clocks in _iter_timed_clauses(ref.original):
        if clocks and all_ref_clocks:
            need_clocks = [
                clock
                for clock in clocks
                if (_clock_has_date(clock) and has_ref_date) or (_clock_has_time(clock) and has_ref_time)
            ]
            if need_clocks and not all(_matches_clock(clock, src_clocks) for clock in need_clocks):
                continue
        for match in _QUANTITY.finditer(without_time):
            m_op, m_val, m_unit = _measure(match)
            if m_op == c_op and m_val == c_val:
                if m_unit == c_unit or (alt_unit and m_unit == alt_unit):
                    return True
    return False


def _direction(row):
    indicator = str(row.get("abnormal_indicator", "")).strip().upper()
    flag = {
        "H": "high",
        "HH": "high",
        "↑": "high",
        "偏高": "high",
        "L": "low",
        "LL": "low",
        "↓": "low",
        "偏低": "low",
        "N": "normal",
        "正常": "normal",
        "异常": "abnormal",
        "A": "abnormal",
    }.get(indicator)
    bounds = _REFERENCE_RANGE.fullmatch(_clean_ref_range(row.get("reference_range")))
    if not bounds:
        return flag
    try:
        low, high = map(Decimal, bounds.groups())
        value = Decimal(str(row.get("value")))
        if low > high or not value.is_finite():
            return None
        direction = "high" if value > high else "low" if value < low else "normal"
    except InvalidOperation:
        return None
    if flag and flag != direction and not (flag == "abnormal" and direction != "normal"):
        return None
    return direction


def _iter_timed_clauses_with_origin(text: str):
    for sentence in _SENTENCE_BREAK.split(text):
        prior_clocks = []
        for sub in _SUB_CLAUSE.split(sentence):
            own_clocks = _find_clocks(sub)
            clocks = own_clocks or prior_clocks
            plain = _strip_clocks(sub)
            if clocks:
                prior_clocks = clocks
            yield plain, clocks, own_clocks


def _iter_timed_clauses(text: str):
    for plain, clocks, _ in _iter_timed_clauses_with_origin(text):
        yield plain, clocks


def _clause_is_full_context_excerpt(clause: str, refs: list[_Reference]) -> bool:
    """仅接受来自临床文书/报告（不含讨论题面 Qxx）的完整语境连续原文摘录，并沿原始文书坐标核对前置语境。"""
    norm = _normalized(clause).strip("。.;；，,！？!?：:（）()\"' ")
    if not norm:
        return True
    for ref in refs:
        if ref.kind == "question" or not ref.original:
            continue
        orig = _normalized(ref.original)
        pos = orig.find(norm)
        while pos >= 0:
            end = pos + len(norm)
            left_ok = ref.doc_left_ok if pos == 0 else orig[pos - 1] in _EXCERPT_BOUNDARY
            right_ok = ref.doc_right_ok if end == len(orig) else orig[end] in _EXCERPT_BOUNDARY
            if left_ok and right_ok:
                sent_start = max((orig.rfind(sep, 0, pos) for sep in "。；;！？\n"), default=-1) + 1
                prefix_in_sent = (ref.doc_prefix + orig[:pos]) if sent_start == 0 else orig[sent_start:pos]
                if not _CONTEXT_GUARD.search(prefix_in_sent):
                    return True
            pos = orig.find(norm, pos + 1)
    return False


def _clause_is_structured_projection(clause: str, refs: list[_Reference]) -> bool:
    norm = _normalized(clause).strip("。.;；，,！？!?：:（）()\"' ")
    if not norm:
        return True
    structured_refs = [ref for ref in refs if ref.row]
    if not structured_refs:
        return False
    for ref in structured_refs:
        row = ref.row or {}
        candidates = {_normalized(ref.original).strip("。.;；，,！？!?：:（）()\"' ")}
        drug = str(row.get("drug_name") or "").strip()
        if drug:
            candidates.add(_normalized(f"{drug}在用"))
            candidates.add(_normalized(drug))
        exam = str(row.get("exam_name") or "").strip()
        conc = str(row.get("conclusion") or "").strip()
        if exam and conc:
            candidates.add(_normalized(f"{exam}：{conc}"))
            candidates.add(_normalized(f"{exam} {conc}"))
            candidates.add(_normalized(conc))
        item = str(row.get("item_name") or row.get("item_code") or "").strip()
        val = str(row.get("value") or "").strip()
        unit = str(row.get("unit") or "").strip()
        if item and val:
            candidates.add(_normalized(f"{item}{val}{unit}"))
            candidates.add(_normalized(f"{item}：{val}{unit}"))
            candidates.add(_normalized(f"{item} {val} {unit}".strip()))
        if norm in candidates:
            return True
    return False


def _classify_provenance(
    block: dict,
    text: str,
    refs: list[_Reference],
    *,
    section: str = "",
    doctor_edited: bool = False,
    all_lab_rows: list[dict] | None = None,
) -> str:
    """服务端强制判定四种内容来源：structured / excerpt / ai_summary / doctor。"""
    if doctor_edited:
        return "doctor"
    if not (block.get("fact_ids") or []) and _NO_RECORD.fullmatch(text):
        return "structured"
    if block.get("inferred") is True or not refs:
        return "ai_summary"

    target_text = text.split("，", 1)[0] if section in _META_SECTIONS else text
    sentences = [sent.strip() for sent in _SENTENCE_BREAK.split(target_text) if sent.strip()]
    clauses = [sub for sent in sentences for sub in _SUB_CLAUSE.split(sent) if sub.strip()]
    if not clauses:
        return "ai_summary"

    from .structured_projection import matches_structured_card_projection

    if all(ref.row for ref in refs) and (
        all(_clause_is_structured_projection(c, refs) for c in clauses)
        or matches_structured_card_projection(text, refs, all_lab_rows=all_lab_rows)
    ):
        return "structured"
    if (sentences and all(_clause_is_full_context_excerpt(s, refs) for s in sentences)) or all(
        _clause_is_full_context_excerpt(c, refs) for c in clauses
    ):
        return "excerpt"
    return "ai_summary"


def _is_verified_code_token(plain: str, measure: re.Match[str], refs: list[_Reference]) -> bool:
    """跳过在所引原文/结构化项目名中逐字一致出现的字母数字编码（如 CA15-3、SpO2、HE4、cT4N0M1b、L20），无需维护关键词表。"""
    if measure["op"]:
        return False
    raw_before = plain[: measure.start()]
    if _ICD_PREFIX.search(raw_before) and not measure["unit"]:
        return True
    if any(m.start() <= measure.start() and measure.end() <= m.end() for m in _TNM_TOKEN_RE.finditer(plain)):
        return True
    # 查找覆盖当前数字的连续字母数字编码或结构化项目名内嵌编号（如 CA15-3、人附睾蛋白4、细胞角蛋白19片段，绝不误吞“CO 8.5”）
    val_start = measure.start("value")
    val_end = measure.end("value")
    if not measure["unit"] and "." not in measure["value"] and "/" not in measure["value"]:
        if any(m.start() < val_start and val_end < m.end() for m in _PAREN_ALNUM_ACRONYM_RE.finditer(plain)):
            return True
        val_txt = measure["value"]
        low_plain = plain.lower()
        for ref in refs:
            if not ref.row:
                continue
            for name in _structured_row_names(ref.row):
                if val_txt not in name:
                    continue
                low_name = name.lower()
                pos = low_plain.find(low_name)
                while pos >= 0:
                    if pos <= val_start and val_end <= pos + len(low_name):
                        return True
                    pos = low_plain.find(low_name, pos + 1)
    for tok in _ALNUM_CODE_TOKEN_RE.finditer(plain):
        if tok.start() <= val_start and val_end <= tok.end():
            token_text = tok.group(0)
            # 仅当该编码不含单位后缀（或整体即编码本身）且在引文/项目名中大小写不敏感命中时视为标识编码
            if measure["unit"] and token_text.endswith(measure["unit"]) and not token_text.lower().endswith("hba1c"):
                continue
            low_tok = token_text.lower()
            for ref in refs:
                if ref.original and low_tok in ref.original.lower():
                    return True
                row = ref.row or {}
                for field in ("item_name", "item_code", "drug_name", "exam_name"):
                    if low_tok in str(row.get(field) or "").lower():
                        return True
    return False


def _is_parenthesized_ref_bound(plain: str, measure: re.Match[str], has_prior_primary: bool) -> bool:
    if not has_prior_primary:
        return False
    before = plain[: measure.start()]
    open_idx = max(before.rfind("("), before.rfind("（"))
    if open_idx < 0 or max(before.rfind(")"), before.rfind("）")) > open_idx:
        return False
    after = plain[measure.end() :]
    close_rel = min((i for i in (after.find(")"), after.find("）")) if i >= 0), default=-1)
    if close_rel < 0:
        return False
    inner = plain[open_idx + 1 : measure.end() + close_rel].strip()
    return bool(_PAREN_RANGE_CONTENT.fullmatch(inner))


def _clause_issues(text, refs, add):
    """A 类确定性日期、数值、参考范围及结构化检验方向校验。"""
    prior_match = refs
    for plain, clocks, own_clocks in _iter_timed_clauses_with_origin(text):
        per_clock: list[tuple[re.Match[str], list[_Reference]]] = []
        date_count = sum(1 for c in clocks if _clock_has_date(c))
        time_count = sum(1 for c in clocks if _clock_has_time(c))
        is_multi_point = date_count >= 2 or time_count >= 2
        if not is_multi_point:
            same_time = [ref for ref in refs if all(_at_time(clock, ref) for clock in clocks)]
            if clocks and not same_time:
                add("number_unverified", "所述日期或时间与引用记录不符", hard=True)
        else:
            per_clock = [(clock, [ref for ref in refs if _at_time(clock, ref)]) for clock in clocks]
            if any(not hits for _, hits in per_clock):
                same_time = []
                add("number_unverified", "所述日期或时间与引用记录不符", hard=True)
            else:
                seen_ref_ids = set()
                same_time = []
                for _, hits in per_clock:
                    for ref in hits:
                        if id(ref) not in seen_ref_ids:
                            same_time.append(ref)
                            seen_ref_ids.add(id(ref))

        measure_candidates = list(same_time)
        if not own_clocks and clocks and same_time:
            same_doc_ids = {sid for ref in same_time for sid in ref.source_ids}
            seen_ids = {id(ref) for ref in measure_candidates}
            for ref in refs:
                if (
                    id(ref) not in seen_ids
                    and not ref.row
                    and same_doc_ids.intersection(ref.source_ids)
                    and not _find_clocks(ref.original)
                ):
                    measure_candidates.append(ref)
                    seen_ids.add(id(ref))

        matches = list(_QUANTITY.finditer(plain))
        bare_qual = bool(_QUALITATIVE.fullmatch(plain.strip()))
        matched = prior_match if bare_qual else same_time
        struct_cands = [r for r in measure_candidates if r.row and ("value" in r.row or "dose" in r.row)]
        single_struct = len(struct_cands) == 1
        primary_matches: list[re.Match[str]] = []
        matched_primary: list[_Reference] | None = None

        for idx, measure in enumerate(matches):
            raw_before = plain[: measure.start()]
            if _is_verified_code_token(plain, measure, measure_candidates or refs):
                continue
            is_ref_bound = bool(_REF_RANGE_PREFIX.search(raw_before)) or _is_parenthesized_ref_bound(
                plain, measure, bool(primary_matches)
            )
            inherited_unit = ""
            if not measure["unit"] and idx + 1 < len(matches):
                nxt = matches[idx + 1]
                if nxt["unit"] and _RANGE_CONNECTOR_ONLY.fullmatch(plain[measure.end() : nxt.start()].strip()):
                    inherited_unit = nxt["unit"]

            def _supported_by(cand_refs: list[_Reference], cand_clocks: list) -> list[_Reference]:
                hits: list[_Reference] = []
                s_count = sum(1 for r in cand_refs if r.row and ("value" in r.row or "dose" in r.row))
                for ref in cand_refs:
                    row = ref.row or {}
                    if "value" in row or "dose" in row:
                        if _supports_structured_row(
                            measure, ref, raw_before, is_ref_bound=is_ref_bound, single_struct=(s_count == 1)
                        ):
                            hits.append(ref)
                    else:
                        if _supports_text_measure(measure, ref, cand_clocks, inherited_unit=inherited_unit):
                            hits.append(ref)
                return hits

            if len(per_clock) >= 2 and not is_ref_bound:
                # 多日期并列子句中的具体数值必须逐日核实，不能用其中一天的测值替另一天背书。
                m_refs = (
                    _supported_by(measure_candidates, clocks)
                    if all(_supported_by(hits, [clk]) for clk, hits in per_clock)
                    else []
                )
            else:
                m_refs = _supported_by(measure_candidates, clocks)

            if not m_refs:
                add("number_unverified", f"引用中未核实该项目的数值或单位（{measure[0].strip()}）", hard=True)
            if not is_ref_bound:
                primary_matches.append(measure)
                matched_primary = m_refs
            elif matched_primary is None:
                matched_primary = m_refs

        if matched_primary is not None:
            matched = matched_primary
        prior_match = matched

        # 仅对结构化检验行（Lxx）核验确定性定性方向矛盾（如参考范围偏高却写成偏低/正常）；无任何有效引用时保留未核实提示
        lab_cands = [r for r in (matched or same_time) if r.row and "value" in r.row]
        if not refs and _QUALITATIVE.search(plain):
            add("wording_unverified", "引用中未核实该定性方向", hard=False)
        elif lab_cands:
            for word in _QUALITATIVE.finditer(plain):
                w_dir = _QUAL_DIR.get(word[0])
                if not w_dir:
                    continue
                named_labs = [r for r in lab_cands if _row_named_in_context(plain[: word.start()], r.row)]
                target_labs = named_labs or (lab_cands if len(lab_cands) == 1 else [])
                if not target_labs:
                    continue
                if any(
                    (rd := _direction(r.row)) is not None
                    and (
                        (w_dir == "high" and rd != "high")
                        or (w_dir == "low" and rd != "low")
                        or (w_dir == "normal" and rd != "normal")
                        or (w_dir == "abnormal" and rd == "normal")
                    )
                    for r in target_labs
                ):
                    add("wording_unverified", "定性方向与所引结构化检验参考范围矛盾", hard=True)


def _structured_state_hard_issues(text: str, refs: list[_Reference]) -> list[tuple[str, str]]:
    """仅对确定性结构化行（Oxx 在用医嘱、Lxx/Xxx 阴阳性结果行）做硬矛盾校验，不靠正则推断自由文本病程。"""
    issues: list[tuple[str, str]] = []
    if not refs or not mentions_state(text):
        return issues

    order_refs = [r for r in refs if r.row and r.row.get("drug_name")]
    text_refs = [r for r in refs if not r.row]
    # 1. 在用长期医嘱（Oxx）：仅引用在用医嘱（无停药病程佐证）却声称已停药，或显式时刻与该药医嘱时间不符 → 硬冲突
    if order_refs and mentions_stopped(text):
        if not any(mentions_stopped(r.original) for r in text_refs):
            if any(_row_named_in_context(text, r.row) for r in order_refs) or len(refs) == len(order_refs):
                issues.append(("wording_unverified", "引用的是截止时在用医嘱，无法据此认定已停药"))
    if order_refs and len(order_refs) == len(refs) and mentions_drug_status(text):
        for plain, clocks in _iter_timed_clauses(text):
            if not clocks or not mentions_drug_status(plain):
                continue
            named_any = [r for r in order_refs if _row_named_in_context(plain, r.row)]
            if not named_any:
                continue
            scoped_orders = [r for r in order_refs if all(_at_time(c, r) for c in clocks)]
            if not any(_row_named_in_context(plain, r.row) for r in scoped_orders):
                issues.append(("citation_unverified", "所述用药时间与所引结构化医嘱记录不符"))
                break

    # 2. 结构化阴阳性结果行（Lxx / Xxx）：确定性结果符号与正文声称的阴阳性直接矛盾 → 硬冲突
    struct_polarity_refs: list[tuple[_Reference, str]] = []
    for r in refs:
        if not r.row:
            continue
        raw_val = str(r.row.get("value") if "value" in r.row else r.row.get("conclusion") or "").strip()
        rv = result_value(raw_val)
        if not rv and r.kind == "exams":
            uniq = set(extract_polarity_tokens(raw_val))
            if len(uniq) == 1:
                rv = next(iter(uniq))
        if rv:
            struct_polarity_refs.append((r, rv))
    if struct_polarity_refs and mentions_polarity(text):
        norm_text = _normalized(text)
        # 裸阴阳性词（如仅写“阴性”未写项目名）不予自动通过
        if result_value(norm_text):
            issues.append(("citation_unverified", "阴阳性表述缺少具体项目名称，请补充项目名称或改写"))
            return issues
        for plain, clocks in _iter_timed_clauses(text):
            claim_pols = extract_polarity_tokens(plain)
            if not claim_pols:
                continue
            scoped_refs = [
                (r, rv)
                for r, rv in struct_polarity_refs
                if not clocks or all(_at_time(c, r) for c in clocks)
            ]
            named = [(r, rv) for r, rv in scoped_refs if _row_named_in_context(plain, r.row)]
            targets = named or (scoped_refs if len(refs) == 1 else [])
            if not targets:
                continue
            target_pols = {rv for _, rv in targets}
            for pol in claim_pols:
                if pol not in target_pols:
                    # 若另有病程文本引文显式包含相同极性，不视为单行结构化矛盾
                    if not any(pol in extract_polarity_tokens(r.original) for r in text_refs):
                        issues.append(("citation_unverified", "阴阳性结果与所引结构化检验/检查报告矛盾"))
                        break
    return issues


def unverified_state(block, references) -> bool:
    refs = [references[key] for key in block["fact_ids"] if references.get(key)]
    return bool(_structured_state_hard_issues(block["text"], refs))


def has_unverified_states(
    items,
    *,
    snapshot,
    sources,
    facts,
    saved_structured: dict | None = None,
    saved_tables: dict | None = None,
) -> bool:
    """旧稿签署/导出前按稳定结构化引用复核结构化状态与方向矛盾。"""
    candidates = [item for item in items if mentions_state(item["text"]) or _QUALITATIVE.search(item["text"])]
    if not candidates:
        return False
    needed = {key for block in candidates for key in block.get("fact_ids") or ()}
    cited = [f for f in facts if f["fact_id"] in needed]
    refs = resolve_references(
        snapshot,
        sources,
        cited,
        [],
        saved_structured=saved_structured,
        saved_tables=saved_tables,
    )
    for block in candidates:
        keys = block.get("fact_ids") or ()
        if any(key in refs and refs[key] is None for key in keys):
            return True
        if unverified_state(block, refs):
            return True
        # 结构化检验方向矛盾也须拦截
        blk_refs = [refs[k] for k in keys if refs.get(k)]
        hard_flags: list[bool] = []
        _clause_issues(block["text"], blk_refs, lambda s, n, hard=False: hard_flags.append(bool(hard)))
        if any(hard_flags):
            return True
    return False


def has_hard_conflicts(
    block: dict,
    references: dict[str, _Reference | None],
    disputed: list[dict] = (),
    own_alert: str | None = None,
    *,
    section: str = "",
) -> bool:
    """判断句块是否存在确定性硬冲突、指令或证据失效（不可点击确认，必须改写或删除）。"""
    hard: set[str] = set()
    stale: list[bool] = []
    _verify(
        block.copy(),
        references,
        disputed,
        own_alert,
        section=section,
        hard_issues_out=hard,
        stale_out=stale,
    )
    return bool(hard or any(stale))


def has_unverified_hard_issues(
    content: dict,
    *,
    evidence: dict,
    snapshot,
    sources,
    discussion_points=None,
) -> bool:
    """签署与导出共用的严格复核入口：同时核验全部正文句块与全部实际展示的表格行。"""
    facts = evidence.get("facts") or []
    errors = {
        a.get("alert")
        for a in content.get("data_alerts") or []
        if isinstance(a, dict) and a.get("is_error") is True and a.get("alert")
    }
    disputed = [a for a in evidence.get("anomalies") or [] if a.get("alert_id") in errors]
    saved_structured = evidence.get("structured")
    refs = resolve_references(
        snapshot,
        sources,
        facts,
        discussion_points or content.get("discussion_points") or [],
        saved_structured=saved_structured if isinstance(saved_structured, dict) else {},
        saved_tables=content,
    )
    all_lab_rows = _collect_lab_rows(refs)
    for section, block in blocks(content):
        hard: set[str] = set()
        stale: list[bool] = []
        _verify(
            block.copy(),
            refs,
            disputed,
            block.get("alert") if section == "data_alerts" else None,
            section=section,
            hard_issues_out=hard,
            stale_out=stale,
            all_lab_rows=all_lab_rows,
        )
        if hard or any(stale):
            return True
    if sources is not None:
        current_by_rid = _index_current_rows(sources)
        for prefix, name in (("L", "labs"), ("X", "exams"), ("O", "orders")):
            for row in content.get(name) or ():
                if not isinstance(row, dict):
                    return True
                key = str(row.get("fact_id") or "").strip()
                if key:
                    ref = refs.get(key)
                    if ref is None or ref.row is None or not _row_consistent(row, ref.row, prefix):
                        return True
                else:
                    rid = str(row.get("record_id") or "").strip()
                    if not rid or _match_current_row(row, current_by_rid.get((prefix, rid), []), prefix) is None:
                        return True
    return False


def _suspect(ref, anomaly):
    ids = set(anomaly.get("suspect_ids", ()))
    if not ids.intersection(ref.source_ids):
        return False
    disputed = anomaly.get("suspect_values", [])
    if not disputed:
        return True
    tokens = {Decimal(part) for m in _QUANTITY.finditer(ref.original) for part in m["value"].split("/")}
    try:
        return any(Decimal(str(value)) in tokens for value in disputed)
    except InvalidOperation:
        return True


def _shares_terms(text, refs):
    words = re.findall(r"(?=([\u3400-\u9fff]{2}))", text)
    if not words:
        return True
    return any(
        word in ref.original or (ref.row and word in str(ref.row.get("exam_name") or ""))
        for ref in refs
        for word in words
    )


def _collect_lab_rows(references: dict[str, _Reference | None]) -> list[dict]:
    return [
        {
            **ref.row,
            "fact_id": ref.row.get("fact_id") or ref.fact_id,
            "available_at": ref.row.get("available_at") or ref.available_at,
        }
        for ref in references.values()
        if ref is not None and ref.row and "value" in ref.row
    ]


def _has_unverbatim_numeric_range(text: str, refs: list[_Reference]) -> bool:
    """判断自由文本是否包含未在单条引文中逐字出现的数值区间概括（如 63～88），供专项待审提醒。"""
    plain = _strip_clocks(text)
    norm_originals = [_normalized(r.original) for r in refs if r.original]
    for m in _RANGE_PHRASE_RE.finditer(plain):
        if _REF_RANGE_PREFIX.search(plain[: m.start()]):
            continue
        # 跳过括号内参考范围（如（0.00-5.00））
        before = plain[: m.start()]
        open_idx = max(before.rfind("("), before.rfind("（"))
        if open_idx >= 0 and max(before.rfind(")"), before.rfind("）")) < open_idx:
            after = plain[m.end() :]
            close_rel = min((i for i in (after.find(")"), after.find("）")) if i >= 0), default=-1)
            if close_rel >= 0 and _PAREN_RANGE_CONTENT.fullmatch(plain[open_idx + 1 : m.end() + close_rel].strip()):
                continue
        norm_range = _normalized(m.group(0))
        if not any(norm_range in orig for orig in norm_originals):
            return True
    return False


def requires_individual_review(block: dict) -> bool:
    """判断待审句块是否属于专项待审（涉及数值区间概括、自由文本用药状态或否定/阴阳性改写，须医生逐条核实确认，不得混入按节批量确认）。"""
    notes = [str(n).strip() for n in (block.get("verification_notes") or ()) if str(n).strip()]
    return any(note in SPECIALIZED_REVIEW_NOTES for note in notes)


def _verify(
    block,
    references,
    disputed,
    own_alert,
    *,
    section: str = "",
    notes_by_issue: dict[str, list[str]] | None = None,
    hard_issues_out: set[str] | None = None,
    stale_out: list[bool] | None = None,
    doctor_edited: bool = False,
    all_lab_rows: list[dict] | None = None,
):
    notes = []
    issues = set()
    hard_issues = set()
    stale_evidence = False

    def add(status, note, *, hard: bool = False):
        issues.add(status)
        if hard:
            hard_issues.add(status)
        if notes_by_issue is not None and note not in notes_by_issue.setdefault(status, []):
            notes_by_issue[status].append(note)
        if note not in notes:
            notes.append(note)

    text = clean_text(block["text"])
    block["text"] = text
    keys = block.get("fact_ids") or []
    if not keys and not _NO_RECORD.fullmatch(text):
        stale_evidence = True
        add("citation_unverified", "缺少可核实的引用", hard=True)
    refs = []
    for key in keys:
        ref = references.get(key)
        if not ref:
            stale_evidence = True
            add("citation_unverified", "引用不存在、来源不唯一、证据已变更或引文未在原文中连续命中", hard=True)
        elif any(_suspect(ref, a) and own_alert != a["alert_id"] for a in disputed):
            add("citation_unverified", "疑错记录不可作为其他内容的依据", hard=True)
        else:
            refs.append(ref)
    clinical_refs = [ref for ref in refs if ref.kind != "question"]
    if has_directive(text):
        if not stale_evidence and _is_verified_record_quote_directive(text, clinical_refs, section=section):
            add("wording_unverified", "含既有会诊/检查报告原文建议，已核实出自原记录，请医生逐条核对确认", hard=False)
        else:
            add("directive_unverified", "含指令性治疗表述，须改写或删除", hard=True)
    if refs and not clinical_refs and section != "conflict":
        add("citation_unverified", "讨论问题不能代替临床病历证据，请补充原始病历引用或删除", hard=True)
    fact_refs = refs if section == "conflict" else clinical_refs

    from .structured_projection import matches_structured_card_projection

    lab_rows = all_lab_rows if all_lab_rows is not None else _collect_lab_rows(references)
    is_exact_structured_card = bool(
        not stale_evidence
        and not hard_issues
        and clinical_refs
        and len(clinical_refs) == len(refs)
        and all(ref.row for ref in clinical_refs)
        and matches_structured_card_projection(text, clinical_refs, all_lab_rows=lab_rows)
    )
    if not is_exact_structured_card:
        if (
            fact_refs
            and not _shares_terms(text, fact_refs)
            and not _QUANTITY.search(text)
            and not _QUALITATIVE.search(text)
        ):
            add("citation_unverified", "句子与所引原文缺少可核实的共同词", hard=False)
        if clinical_refs:
            for status, note in _structured_state_hard_issues(text, clinical_refs):
                add(status, note, hard=True)
        _clause_issues(text, fact_refs, add)

    provenance = _classify_provenance(
        block,
        text,
        clinical_refs,
        section=section,
        doctor_edited=doctor_edited,
        all_lab_rows=lab_rows,
    )
    origin_provenance = block.get("origin_provenance") if doctor_edited and block.get("origin_provenance") else provenance

    # 专项待审分层：非逐字 AI 归纳涉及数值区间、自由文本用药状态或否定/阴阳性改写时，
    # 不靠正则猜语义下红灯，也不混入普通章节批量确认，而是保留具体专项提醒交医生逐条核实。
    if not doctor_edited and not stale_evidence and not hard_issues and provenance == "ai_summary" and clinical_refs:
        if _has_unverbatim_numeric_range(text, clinical_refs):
            add("wording_unverified", SPECIALIZED_RANGE_NOTE, hard=False)
        if mentions_drug_status(text) and not all(r.row for r in clinical_refs):
            add("wording_unverified", SPECIALIZED_DRUG_NOTE, hard=False)
        if (
            mentions_negation(text)
            or mentions_polarity(text)
            or any(mentions_negation(r.original) or mentions_polarity(r.original) for r in clinical_refs if not r.row)
        ) and not _clause_is_full_context_excerpt(text, clinical_refs):
            add("wording_unverified", SPECIALIZED_POLARITY_NOTE, hard=False)

    if not doctor_edited and not stale_evidence and not hard_issues and not issues and provenance == "ai_summary":
        add("wording_unverified", ROUTINE_AI_SUMMARY_NOTE, hard=False)

    if hard_issues_out is not None:
        hard_issues_out.update(hard_issues)
    if stale_out is not None:
        stale_out.append(stale_evidence)

    order = ("directive_unverified", "citation_unverified", "number_unverified", "wording_unverified")
    ordered = [issue for issue in order if issue in issues]
    if stale_evidence:
        review_status = "evidence_stale"
    elif hard_issues:
        review_status = "hard_conflict"
    elif ordered:
        review_status = "pending_review"
    elif doctor_edited:
        review_status = "approved"
    else:
        review_status = "data_consistent"

    block.update(
        provenance=provenance,
        origin_provenance=origin_provenance,
        review_status=review_status,
        verification_status=ordered[0] if ordered else ("edited_by_doctor" if doctor_edited else "verified"),
        verification_issues=ordered,
        verification_notes=notes,
    )


def validate_draft(draft: dict, *, snapshot, sources, facts, nominations, discussion_points=None) -> dict:
    """每次完整重验，忽略模型、修复前和历史稿件携带的核对状态与来源声明。"""
    result = deepcopy(draft)
    refs = resolve_references(snapshot, sources, facts, discussion_points)
    all_lab_rows = _collect_lab_rows(refs)
    errors = {a["alert"] for a in result.get("data_alerts", []) if a.get("is_error") is True}
    disputed = [a for a in nominations.get("anomalies", []) if a["alert_id"] in errors]

    def visit(item, section):
        if isinstance(item, list):
            for entry in item:
                visit(entry, section)
        elif isinstance(item, dict):
            if "text" in item:
                for forged in ("provenance", "origin_provenance", "review_status", "approved_revision", "approved_by"):
                    item.pop(forged, None)
                _verify(
                    item,
                    refs,
                    disputed,
                    item.get("alert") if section == "data_alerts" else None,
                    section=section,
                    all_lab_rows=all_lab_rows,
                )
            for child_key, child in item.items():
                if isinstance(child, (list, dict)):
                    next_section = child_key if section == "issues" and child_key in {"conflict", "evidence"} else section
                    visit(child, next_section)

    for section, data in result.items():
        visit(data, section)
    return result


_PATIENT_AGE_RE = re.compile(r"(?<![父母亲兄弟姐妹子女家属\d])(\d{1,3})\s*岁")


def relink_missing_refs(
    draft: dict,
    *,
    snapshot,
    sources,
    facts,
    nominations,
    discussion_points=None,
) -> int:
    """确定性年龄与结构化检验行补挂：仅在全病例唯一一致且无矛盾时补挂漏标 fact_id。"""
    refs = resolve_references(snapshot, sources, facts, discussion_points)
    errors = {a["alert"] for a in draft.get("data_alerts", []) if a.get("is_error") is True}
    disputed = [a for a in nominations.get("anomalies", []) if a["alert_id"] in errors]

    valid_clinical: list[tuple[str, _Reference]] = [
        (fid, ref)
        for fid, ref in refs.items()
        if ref is not None
        and ref.kind != "question"
        and not any(_suspect(ref, a) for a in disputed)
    ]
    if not valid_clinical:
        return 0

    age_refs: dict[str, list[str]] = {}
    for fid, ref in valid_clinical:
        if ref.kind != "fact" or not ref.original:
            continue
        for m in _PATIENT_AGE_RE.finditer(ref.original):
            age_refs.setdefault(m.group(1), []).append(fid)
    unique_patient_age = next(iter(age_refs)) if len(age_refs) == 1 else None

    added_count = 0
    for section, block in blocks(draft):
        if section in {"dept_focus", "data_alerts", "rule_hints"}:
            continue
        text = clean_text(str(block.get("text") or ""))
        if not text:
            continue
        existing_ids = list(block.get("fact_ids") or [])
        if not existing_ids:
            continue
        existing_refs = [refs[k] for k in existing_ids if refs.get(k) and refs[k].kind != "question"]
        if not existing_refs:
            continue

        probe_issues: set[str] = set()
        _verify(block.copy(), refs, disputed, None, section=section, hard_issues_out=probe_issues)
        if "number_unverified" not in probe_issues:
            continue

        if unique_patient_age is not None:
            for am in _PATIENT_AGE_RE.finditer(text):
                if am.group(1) == unique_patient_age:
                    if not any(
                        any(m2.group(1) == unique_patient_age for m2 in _PATIENT_AGE_RE.finditer(r.original))
                        for r in existing_refs
                    ):
                        target_fid = age_refs[unique_patient_age][0]
                        if target_fid not in existing_ids:
                            existing_ids.append(target_fid)
                            existing_refs.append(refs[target_fid])
                            added_count += 1
                    break

        if len(existing_ids) > len(block.get("fact_ids") or []):
            block["fact_ids"] = existing_ids
    return added_count
