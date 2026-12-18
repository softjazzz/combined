"""MDT 逐句核对。只信任本次取材的原文、具体报告行和医生确认的题面。"""

import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .evidence_conflicts import _GIVEN, _objects, evidence_conflicts, mentions_state, result_value, state_clauses, state_pair
from .length import blocks
from .snapshot import parse_time

_QUOTES = str.maketrans({**dict.fromkeys("“”„「」『』＂", '"'), **dict.fromkeys("‘’＇", "'")})
_NEGATION = re.compile(
    r"无明显|未发现|未出现|未提示|不伴有?|未见|否认|不支持|已排除|未诉|未|无|不|否|未予|未再"
)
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
    # 归一化只折叠空白、等长替换引号。无需保存整篇文书的逐字符数组。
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


def resolve_references(
    snapshot,
    sources,
    facts,
    discussion_points=None,
    *,
    saved_structured: dict[str, dict] | None = None,
    saved_tables: dict[str, list[dict]] | None = None,
) -> dict[str, _Reference | None]:
    """统一引用解析入口（供核验、复核、导出与影子 Critic 共用）。文书编号冲突或快照行失联时不猜测归属。"""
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
        )
    return refs


def _references(snapshot, sources, facts, discussion_points=None, **kw):
    return resolve_references(snapshot, sources, facts, discussion_points, **kw)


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
# 证据编号与临床编码共用字母前缀。只剔除显式括号引用、引用标签或引用引导词，禁止仅凭字母加数字长度删除正文。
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
_EMBEDDED_MARKER_BEFORE = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:CA|CYFRA|HE|CD|IL|HER|PD-?L|HLA-?B|Vit-?B|TP|HbA|HBA|B)-?|"
    r"(?<![A-Za-z0-9])(?:SpO|SaO|PaO|PaCO|PCO|PO|FiO|EtCO|HCO|CO|O)|"
    r"(?<![A-Za-z0-9])(?:CA|CYFRA|IL|CD)\d+-|"
    r"细胞角蛋白|人附睾蛋白|糖类抗原|癌抗原|白细胞介素|白介素|维生素B|补体C|凝血因子)$",
    re.I,
)
_TNM_BEFORE = re.compile(r"(?:(?<![A-Za-z0-9])[cpry]{0,2}T|T\d[a-z]?N|N\d[a-z]?M)$")
_TNM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[cpry]{0,2}T[\dxX][a-c]?N[\dxX][a-c]?M[\dxX][a-c]?(?![A-Za-z0-9])")
_CUTOFF_CLOCK_BEFORE = re.compile(r"截至\s*[:：]?\s*$")
_PAREN_RANGE_CONTENT = re.compile(
    r"^(?:(?:参考(?:值|范围)?|正常(?:值|范围)?)\s*[:：=]?\s*)?"
    r"(?:[-+]?\d+(?:\.\d+)?\s*[-~～–—至]\s*[-+]?\d+(?:\.\d+)?|[<>≤≥]=?\s*[-+]?\d+(?:\.\d+)?)"
    r"(?:\s*(?:[×*xX]10(?:[\^~～]?\d+|[⁰¹²³⁴⁵⁶⁷⁸⁹]+)(?:/[a-zA-Zμµ]+)*|[a-zA-Zμµ]+(?:/[a-zA-Zμµ]+)*|%|％))?$"
)
_GAP_NEGATION = re.compile(
    r"(?:病历|资料|目前|截止时点|记录中?)?(?:尚|暂|亦)?(?:未见|无)[^，,。；;]{0,30}"
    r"(?:记录|报告|结果|安排|回示|回传|明确|结论|明细|曲线|评估|落实|资料|方案|用药|医嘱|证据|诊断|分型|判定|量表|监测)"
    r"|病历(?:尚|暂)?未见"
)
_CLAUSE = re.compile(r"[。；;，,、！？\n]")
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
    """区分真实日期时刻（含 2025.7.15 四位年份点分日期）与肌力 3/5、疗程 5-7 日等临床数值。"""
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
        # “诊断为甲病（L20）、乙病（F32）”保留所有诊断编码；紧跟右括号的“（L20）（X01）”清除后一项引用。
        if _CODE_LABEL.search(prefix) or (
            _PAREN_CODE.fullmatch(match[0])
            and not prefix.rstrip().endswith(("）", ")"))
            and _DIAGNOSIS_BEFORE_CODE.search(prefix)
        ):
            return match[0]
        return ""

    return _INTERNAL.sub(remove_citation, text).strip()


def _matches_clock(clock, times):
    # “8:00”不能命中“18:00”，“1月2日”不能命中“11月2日”。
    c_parts = _clock_parts(clock)
    return any(
        all(
            (s_parts := _clock_parts(source))[key] and int(value) == int(s_parts[key])
            for key, value in c_parts.items()
            if value
        )
        for source in times
    )


_DIAGNOSTIC_FOLLOWUP_ONLY_RE = re.compile(
    r"^(?:建议|请)(?:抗炎|抗感染|系统|规律)?(?:治疗)?(?:[^，,。；;！？\n]{0,6}后)?(?:复查|随诊复查|定期复查|随访复查|进一步(?:检查|评估|完善))"
    r"[^。；;！？\n]{0,18}$"
)
_DRUG_ORDER_CUE_RE = re.compile(r"停用|停药|口服|静滴|静脉|肌注|皮下|注射|加用|改用|换用|抗凝|激素|化疗|放疗|输血")
_RECORD_ATTRIBUTION_RE = re.compile(
    r"会诊(?:意见|记录)?|影像报告|检查报告|报告(?:建议|注明|提示)|(?:CT|MRI|彩超|超声|胸片|胃镜|肠镜)(?:提示|示|报告)?",
    re.I,
)
_PAST_COMPLIANCE_BEFORE_RE = re.compile(r"遵[^，,。；;！？?？\n]{0,12}$")
_CLAUSE_END_RE = re.compile(r"[。；;！？\n，,]")
_FOLLOWUP_CORE_RE = re.compile(r"(?:复查|随诊复查|定期复查|随访复查|进一步(?:检查|评估|完善))[^，,。；;！？\n]{0,16}")
_ORIG_ADVICE_CUE_RE = re.compile(r"建议|推荐|宜|可给予|可考虑|请|暂缓|暂停")
_CONSULT_SUB_SPLIT_RE = re.compile(r"(?:并需|并请|并建议)")
_CONSULT_TIME_FILLER_RE = re.compile(r"^(?:建议|推荐|宜|请予?|可考虑)?(?:目前|暂时|当前|明日|近期|予|予以)?")


def _iter_directive_matches(text: str) -> tuple[str, list[re.Match[str]]]:
    stripped = _INVISIBLE.sub("", text)
    compact = _normalized(clean_text(_COORDINATE_TAG.sub("", stripped)))
    found: list[re.Match[str]] = []
    for match in _DIRECTIVE.finditer(compact):
        prefix = compact[max(0, match.start() - 16) : match.start()]
        if _QUESTION_BEFORE_CUE.search(prefix) or _PAST_COMPLIANCE_BEFORE_RE.search(prefix):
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


def _consult_action_supported_in_orig(clause: str, orig: str) -> bool:
    """核验显式归因于既往会诊的指令动作是否真实出自所引会诊原文（允许省去‘目前/明日’等时间修饰，绝不放行篡改或新造动作）。"""
    if clause in orig:
        return True
    if not _ORIG_ADVICE_CUE_RE.search(orig):
        return False
    head = _CONSULT_SUB_SPLIT_RE.split(clause, 1)[0]
    body = _CONSULT_TIME_FILLER_RE.sub("", head)
    if len(body) < 4:
        return False
    # 完整动作短语直接命中，或前 2 字动词 + 剩余对象同时在原文顺序出现（如“暂停择期手术”命中“建议目前暂停明日择期手术”）
    if body in orig:
        return True
    verb, obj = body[:2], body[2:]
    if len(obj) >= 2:
        v_pos = orig.find(verb)
        if v_pos >= 0 and orig.find(obj, v_pos + len(verb)) >= 0:
            return True
    return False


def _is_verified_record_quote_directive(
    text: str,
    clinical_refs: list[_Reference],
    *,
    section: str = "",
) -> bool:
    """严格核验句中指令性措辞是否逐字或忠实出自已引用的既往会诊/检查报告原文，绝不放行篡改或 AI 自造指令。"""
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

        # 路径 1：纯影像/检查随访复查提示（不含用药/停药指令），且核心复查动作出自所引检查报告或病程原文
        if _is_pure_diagnostic_followup(clause):
            fu = _FOLLOWUP_CORE_RE.search(clause)
            fu_core = fu.group(0) if fu else ""
            if any(
                clause in orig
                or (len(core) >= 4 and core in orig)
                or (len(fu_core) >= 4 and fu_core in orig)
                for orig in (*norm_exam_originals, *norm_note_originals)
            ):
                continue
            return False

        # 路径 2：显式归因于既往会诊/原病历意见（prior_consults 或同句前置会诊归因），且该条指令动作出自所引文书原文
        prefix_before = compact[: m.start()]
        attributed_consult = section == "prior_consults" or bool(_RECORD_ATTRIBUTION_RE.search(prefix_before))
        if not attributed_consult or not norm_note_originals:
            return False
        if not any(_consult_action_supported_in_orig(clause, orig) for orig in norm_note_originals):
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
    when = (
        row.get("report_time")
        or row.get("prescribed_datetime")
        or row.get("available_at")
        or ref.available_at
    )
    if when is not None:
        return when.year, when.month, when.day
    for c in _ref_date_clock(ref):
        if tup := _clock_date_tuple(c):
            return tup
    return None


def _at_time(clock, ref):
    # “截至YYYY-MM-DD”表示快照截止日而非事件发生日，引用日期早于或等于截止日即合法。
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
            # 原文仅记录时分（如“01:56”），日期优先核对解析后的事件发生日 ref.date，避免用回顾文书落款日覆盖事件日。
            date_clocks = _ref_date_clock(ref)
            if date_clocks:
                return _matches_clock(clock, date_clocks)
            when = ref.available_at
            return bool(when and all(int(v) == getattr(when, k, None) for k, v in c_parts.items() if v))
        return _matches_clock(clock, ref_clocks)
    # 非结构化病程事实若显式带有事件发生日 ref.date 且与文书落款日不同，纯日期校验严格认事件发生日；
    # 若事件日因相对时间模糊/多日歧义未确认（ref.date=="" 且存在 relative_time），绝不允许用文书落款日 available_at 冒充事件日。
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
    when = (
        row.get("report_time")
        or row.get("prescribed_datetime")
        or row.get("available_at")
        or ref.available_at
    )
    if when and all(int(v) == getattr(when, k, None) for k, v in c_parts.items() if v):
        return True
    # 检查报告结论中显式提及对比旧片日期（如“与2025-08-08旧片相比”）时，允许该报告支撑所提及的旧片日期。
    if ref.kind == "exams" and ref_clocks and _matches_clock(clock, ref_clocks):
        return True
    if not ref.row and _clock_has_date(clock) and not _clock_has_time(clock):
        date_clocks = _ref_date_clock(ref)
        if date_clocks:
            return _matches_clock(clock, date_clocks)
    return False


_SUPERSCRIPT_DIGITS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
_LEADING_EM_DASH_REF = re.compile(r"^[—–\s]+-(?=\d+(?:\.\d+)?\s*[-~～–—至]\s*\d)")
_DRUG_LEADING_TAG = re.compile(r"^(?:[（(][^）)\n]{1,16}[）)])+")
_DRUG_TRAILING_SPEC = re.compile(r"(?:[（(][^）)\n]{1,28}[）)])+$")


def _clean_ref_range(value: object) -> str:
    raw = str(value or "").strip()
    return _LEADING_EM_DASH_REF.sub("", raw) if raw else ""


def _strip_drug_tags(name: object) -> str:
    norm = _normalized(str(name or ""))
    stripped = _DRUG_TRAILING_SPEC.sub("", _DRUG_LEADING_TAG.sub("", norm))
    return stripped if len(stripped) >= 2 else ""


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

# 标准医学检验/体征中英文缩写对照（只收录无歧义专业标准别名，绝不做自由中文语义猜测）。
_CLINICAL_ALIAS_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"hgb", "hb", "血红蛋白"}),
    frozenset({"wbc", "白细胞", "白细胞计数"}),
    frozenset({"rbc", "红细胞", "红细胞计数"}),
    frozenset({"hct", "红细胞比容", "红细胞压积"}),
    frozenset({"plt", "血小板", "血小板计数"}),
    frozenset({"neut%", "neu%", "中性粒细胞百分比", "中性粒细胞比率", "中性粒百分比"}),
    frozenset({"neut", "neu", "中性粒细胞绝对值", "中性粒细胞计数"}),
    frozenset({"lym%", "淋巴细胞百分比", "淋巴细胞比率"}),
    frozenset({"lac", "乳酸", "全血乳酸", "血乳酸"}),
    frozenset({"glu", "血糖", "空腹血糖", "随机血糖"}),
    frozenset({"d-dimer", "ddimer", "d二聚体", "d-二聚体", "血浆d-二聚体"}),
    frozenset({"pct", "降钙素原"}),
    frozenset({"crp", "c反应蛋白", "超敏c反应蛋白", "hs-crp"}),
    frozenset({"crea", "cr", "scr", "肌酐", "血肌酐"}),
    frozenset({"bun", "urea", "尿素氮", "尿素"}),
    frozenset({"ua", "尿酸"}),
    frozenset({"alb", "白蛋白"}),
    frozenset({"alt", "谷丙转氨酶", "丙氨酸氨基转移酶"}),
    frozenset({"ast", "谷草转氨酶", "天冬氨酸氨基转移酶"}),
    frozenset({"tbil", "总胆红素"}),
    frozenset({"dbil", "直接胆红素"}),
    frozenset({"spo2", "血氧饱和度", "指脉氧", "氧饱和度"}),
    frozenset({"fio2", "吸氧浓度"}),
    frozenset({"ph", "酸碱度"}),
    frozenset({"pco2", "二氧化碳分压"}),
    frozenset({"po2", "氧分压"}),
    frozenset({"hco3-", "hco3", "碳酸氢根"}),
    frozenset({"k", "k+", "血钾", "钾"}),
    frozenset({"na", "na+", "血钠", "钠"}),
    frozenset({"cl", "cl-", "血氯", "氯"}),
    frozenset({"ca", "ca2+", "血钙", "钙"}),
    frozenset({"mg", "血镁", "镁"}),
    frozenset({"pt", "凝血酶原时间"}),
    frozenset({"aptt", "活化部分凝血活酶时间"}),
    frozenset({"inr", "国际标准化比值"}),
    frozenset({"fib", "fg", "纤维蛋白原"}),
    frozenset({"tt", "凝血酶时间"}),
    frozenset({"bnp", "脑钠肽"}),
    frozenset({"nt-probnp", "probnp", "n末端脑钠肽前体"}),
    frozenset({"ctni", "tni", "肌钙蛋白i"}),
    frozenset({"ctnt", "tnt", "肌钙蛋白t"}),
    frozenset({"hba1c", "糖化血红蛋白"}),
    frozenset({"egfr", "估算肾小球滤过率"}),
    frozenset({"cea", "癌胚抗原"}),
    frozenset({"cyfra21-1", "cyfra211", "细胞角蛋白19片段", "非小细胞肺癌相关抗原"}),
    frozenset({"ca15-3", "ca153", "糖类抗原15-3", "糖类抗原ca15-3", "癌抗原15-3"}),
    frozenset({"ca125", "ca-125", "糖类抗原125", "糖类抗原ca125"}),
    frozenset({"ca19-9", "ca199", "糖类抗原19-9", "糖类抗原ca19-9"}),
    frozenset({"ca72-4", "ca724", "糖类抗原72-4", "糖类抗原ca72-4"}),
    frozenset({"afp", "甲胎蛋白"}),
    frozenset({"he4", "人附睾蛋白4"}),
    frozenset({"scc", "鳞状细胞癌相关抗原", "鳞状细胞癌抗原"}),
    frozenset({"nse", "神经元特异性烯醇化酶"}),
    frozenset({"progrp", "胃泌素释放肽前体"}),
    frozenset({"psa", "tpsa", "总前列腺特异性抗原"}),
    frozenset({"fung", "真菌", "大便真菌"}),
)
_CLINICAL_ALIAS_MAP: dict[str, int] = {
    term.lower(): idx for idx, group in enumerate(_CLINICAL_ALIAS_GROUPS) for term in group
}
_ASCII_CODE = re.compile(r"^[A-Za-z][A-Za-z0-9%+\-]*$")
_LAB_HEADER_SUFFIX = re.compile(r"(?:测定|检测|检查|分析|定量|浓度|试验|实验|病史)+$")


def _clean_lab_name(name: str) -> str:
    cleaned = _normalized(str(name or "")).lstrip("*＊")
    trimmed = _LAB_HEADER_SUFFIX.sub("", cleaned)
    return trimmed if len(trimmed) >= 2 else cleaned


def _unit(value):
    # 毫克与克等不做换算，避免同数不同单位被放行；仅统一科学计数法与容积/标准单位大小写变体。
    u = (value or "").replace("µ", "μ").replace("％", "%").replace("ℓ", "L")
    u = re.sub(
        r"[×*xX]?\*10(\d+)",
        lambda m: f"×10^{m.group(1)}",
        u,
    )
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


def _alias_group(name: str) -> int | None:
    if not name:
        return None
    low = name.lstrip("*＊").lower()
    if low in _CLINICAL_ALIAS_MAP:
        return _CLINICAL_ALIAS_MAP[low]
    # 剥离末尾“测定/检测”再查标准表（如“*全血乳酸测定”→“全血乳酸”）。
    trimmed = _LAB_HEADER_SUFFIX.sub("", low)
    if trimmed != low and trimmed in _CLINICAL_ALIAS_MAP:
        return _CLINICAL_ALIAS_MAP[trimmed]
    return None


_PAREN_ALIAS_RE = re.compile(r"^(.+?)[（(]([^（）()]{1,24})[）)]?$")


def _subject_variants(name: str) -> tuple[str, ...]:
    """拆分“中文全称（英文缩写）”类并列写法，同时核对主名与括号内缩写。"""
    cleaned = _clean_lab_name(name)
    variants: list[str] = []
    for item in (name, cleaned):
        if item and item not in variants:
            variants.append(item)
    m = _PAREN_ALIAS_RE.match(name.strip("（）() "))
    if m:
        for part in (m.group(1).strip(), m.group(2).strip()):
            cpart = _clean_lab_name(part)
            for item in (part, cpart):
                if item and item not in variants:
                    variants.append(item)
    return tuple(variants)


def _subjects_compatible(claim_name: str, source_name: str, *, header: str = "") -> bool:
    if not claim_name:
        return True
    if not source_name:
        return False
    claim_variants = _subject_variants(claim_name)
    source_variants = _subject_variants(source_name)
    for cv in claim_variants:
        norm_claim = _canonical_subject(cv)
        cg = _alias_group(cv) or _alias_group(norm_claim)
        for sv in source_variants:
            norm_source = _canonical_subject(sv)
            sv_l, cv_l = sv.lower(), cv.lower()
            ns_l, nc_l = norm_source.lower(), norm_claim.lower()
            if (
                sv_l.endswith(cv_l)
                or cv_l.endswith(sv_l)
                or (ns_l and nc_l and (ns_l.endswith(nc_l) or nc_l.endswith(ns_l)))
            ):
                return True
            sg = _alias_group(sv) or _alias_group(norm_source)
            if cg is not None and cg == sg:
                return True
    # 兼容病程内“项目全称:英文缩写 数值”格式（如“血浆D-二聚体测定:D-Dimer 27.21”）。
    if header and _ASCII_CODE.fullmatch(source_name):
        hdr_clean = _LAB_HEADER_SUFFIX.sub("", _normalized(header))
        sg = _alias_group(source_name) or _alias_group(_canonical_subject(source_name))
        for cv in claim_variants:
            if len(cv) >= 2 and cv.lower() in hdr_clean.lower():
                cg = _alias_group(cv) or _alias_group(_canonical_subject(cv))
                hg = _alias_group(hdr_clean)
                if sg is None or cg is None or sg == cg or hg == cg:
                    return True
    return False


def _measure(match):
    raw = match["value"]
    value = tuple(Decimal(part) for part in raw.split("/")) if "/" in raw else Decimal(raw)
    return match["op"] or "", value, _unit(match["unit"])


def _subject(prefix: str) -> str:
    # 先剥离紧贴数值前的冒号/等号（如“NIHSS评分：2分”），避免按冒号切分将项目名清空；“和”避开“氧饱和度”。
    trimmed_prefix = prefix.rstrip("：:= ")
    subject = re.split(
        r"[→，,；。×*：:]|(?:显示|提示|记录|报告|查见|可见|术区见|复查|使用|予以|给予|在用|转述|"
        r"CT示|MRI示|超声示|胸片示|示|见|核对|复核|确认|比较|评估|讨论|建议|同日|与|及|(?<!氧饱)和(?!度))",
        trimmed_prefix,
    )[-1]
    subject = _normalized(subject).strip("（）() ")
    subject = re.sub(
        r"(?:[：:=为约至达是由均都仍仅]|剂量|测值|结果|峰值|均值|降至|升至|下降|升高|偏高|偏低|偏少|偏多|测得|恢复至?|改善至?|"
        r"(?:明显|显著|轻度|重度|持续|仍)?(?:升高|偏高|增高|降低|偏低|下降|呈|异常)|"
        r"(?:维持|稳定|保持|相当|近似|接近)于)+$",
        "",
        subject,
    )
    return subject.strip("（）() ")


def _canonical_subject(name: str) -> str:
    return re.sub(
        r"^(?:患者|本人|查体|复查|入院|同期|术区|全腹部|胸部|双上下肢|双上肢|双下肢|左上肢|右上肢|左下肢|右下肢|双侧|左侧|右侧)+",
        "",
        name,
    ) or name


def _named(prefix, ref):
    """具体项目和数值须处在同一条证据里，不能在甲、乙两个引用之间拼接。"""
    if not prefix:
        return True
    row = ref.row or {}
    names = [row.get(key) for key in ("drug_name", "item_name", "item_code") if row.get(key)]
    if row.get("drug_name"):
        if stripped := _strip_drug_tags(row["drug_name"]):
            names.append(stripped)
    if row.get("item_name"):
        cleaned_item = _clean_lab_name(row["item_name"])
        if cleaned_item:
            names.append(cleaned_item)
    if names:
        clean_prefix = _clean_lab_name(prefix)
        return any(
            prefix.endswith(_normalized(name))
            or clean_prefix.endswith(_clean_lab_name(name))
            or _subjects_compatible(prefix, _normalized(name))
            or _subjects_compatible(clean_prefix, _clean_lab_name(name))
            for name in names
        )
    orig = _normalized(ref.original)
    if prefix in orig or _canonical_subject(prefix) in orig:
        return True
    cg = _alias_group(prefix) or _alias_group(_canonical_subject(prefix))
    if cg is not None:
        return any(term in orig.lower() for term in _CLINICAL_ALIAS_GROUPS[cg])
    return False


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


def _supports(claim, prefix, ref, clocks, *, raw_before: str = "", is_ref_bound: bool = False):
    row = ref.row or {}
    if "dose" in row or "value" in row:
        if "value" in row and (is_ref_bound or _REF_RANGE_PREFIX.search(raw_before)):
            return _supports_reference_range(claim, row)
        if "dose" in row and _FREQ_PREFIX.search(raw_before):
            freq = str(row.get("frequency") or "").strip().lower()
            return bool(freq) and f"q{claim[0].strip()}".lower() == freq
        if not _named(prefix, ref):
            return False
        value = str(row.get("dose", row.get("value", "")))
        measure = _QUANTITY.fullmatch(f"{value} {_unit(row['unit'])}".strip())
        return measure and _measure(measure) == _measure(claim)
    # 文书中的两项数值也不能跨项目或跨时点借用。只在同一时点短句中找所声称的项目和数字。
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
        colon_idx = max(without_time.find(":"), without_time.find("："))
        clause_header = without_time[:colon_idx].strip() if colon_idx > 0 else ""
        last_src_name = ""
        last_src_end = 0
        for match in _QUANTITY.finditer(without_time):
            if last_src_name and _TREND_CONNECTOR.fullmatch(without_time[last_src_end : match.start()].strip()):
                source_name = last_src_name
            else:
                source_name = _subject(without_time[: match.start()])
            if source_name:
                last_src_name = source_name
            last_src_end = match.end()
            if _measure(match) != _measure(claim):
                continue
            if not prefix or (
                (ref.kind == "exams" and not source_name and prefix in _normalized(ref.original))
                or (claim["unit"] == "岁" and not source_name and not re.search(r"父|母|兄|弟|姐|妹|子女|家属", prefix))
                or _subjects_compatible(prefix, source_name, header=clause_header)
                or (source_name in {"最高", "最低"} and prefix.startswith(source_name) and "体温" in prefix and "发热" in ref.original)
            ):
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


def _qualifies(word, prefix, ref, clocks=()):
    if not _named(prefix, ref):
        if not (prefix in {"报告标记", "标记", "报告", "提示", "结果", "指标"} and ref.row and "value" in ref.row):
            return False
    if not ref.row or "value" not in ref.row:
        # 文本证据须在同一时点短句内同时绑定项目和定性方向，不能跨时点或跨项目借用升降。
        target_dir = _QUAL_DIR.get(word)
        has_ref_clock = bool(_find_clocks(ref.original))
        norm_prefix = _canonical_subject(prefix) if prefix else ""
        for plain_clause, src_clocks in _iter_timed_clauses(ref.original):
            if clocks and has_ref_clock and not all(_matches_clock(clock, src_clocks) for clock in clocks):
                continue
            for match in _QUALITATIVE.finditer(plain_clause):
                if target_dir and _QUAL_DIR.get(match[0]) != target_dir:
                    continue
                if not target_dir and match[0] != word:
                    continue
                source_name = _subject(plain_clause[: match.start()])
                norm_source = _canonical_subject(source_name) if source_name else ""
                if not prefix or (
                    source_name
                    and (
                        source_name.endswith(prefix)
                        or prefix.endswith(source_name)
                        or (norm_source and norm_prefix and (norm_source.endswith(norm_prefix) or norm_prefix.endswith(norm_source)))
                    )
                ):
                    return True
        return False
    directions = {
        "正常": {"normal"},
        "未见异常": {"normal"},
        "无异常": {"normal"},
        "异常": {"high", "low", "abnormal"},
        "降低": {"low"},
        "偏低": {"low"},
        "↓": {"low"},
    }
    return _direction(ref.row) in directions.get(word, {"high"})


_SENTENCE_BREAK = re.compile(r"[。；;！？\n]")
_SUB_CLAUSE = re.compile(r"[，,、]")
_META_SECTIONS = frozenset({"data_alerts", "rule_hints"})
# 约束 1：摘录片段若非句首起止，且同句前文出现否定、不确定、既往/计划或已缓解等语境限定词，不得自动判为 excerpt。
_CONTEXT_GUARD = re.compile(
    r"否认|未见|未诉|无明显|不能排除|待排|疑似|拟诊|考虑|既往|曾|计划|拟行|暂缓|已缓解|已停|(?<![一-鿿])[无未不]"
)
_STRUCTURED_STATE = re.compile(
    r"(?:目前|当前|现)?(?:正在|继续|持续|长期|规律|维持)?(?:使用|服用|服药|口服|静滴|静注|注射|泵入|在用|用|服)中?|"
    r"(?:已经?)?(?:停用|停药|停服)|弱阳性|阳性|阴性|[（(](?:\+{1,4}|-|±|\+/-)[）)]"
)
_EXCERPT_BOUNDARY = set("。；;！？!?\n，,：:（）()\"' ")


def _iter_timed_clauses_with_origin(text: str):
    """同一句内逗号分隔的子句继承前置日期/时刻；同时返回子句自身是否显式写有时钟。"""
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
    """同一句内逗号分隔的子句继承前置日期/时刻；遇新时点覆盖，遇句末标点重置。"""
    for plain, clocks, _ in _iter_timed_clauses_with_origin(text):
        yield plain, clocks


def _timed_clauses(clauses):
    # 兼容直接传入文本或短句迭代。
    if isinstance(clauses, str):
        yield from _iter_timed_clauses(clauses)
        return
    prior_clocks = []
    for clause in clauses:
        own_clocks = _find_clocks(clause)
        clocks = own_clocks or prior_clocks
        plain = _strip_clocks(clause)
        prior_clocks = clocks if (clocks and not plain.strip()) else ([] if own_clocks else prior_clocks)
        yield plain, clocks


def _clause_is_full_context_excerpt(clause: str, refs: list[_Reference]) -> bool:
    """约束 1：仅接受来自临床文书/报告（不含讨论题面 Qxx）的完整语境连续原文摘录，并沿原始文书坐标核对前置语境。"""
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
            left_ok = (ref.doc_left_ok if pos == 0 else orig[pos - 1] in _EXCERPT_BOUNDARY)
            right_ok = (ref.doc_right_ok if end == len(orig) else orig[end] in _EXCERPT_BOUNDARY)
            if left_ok and right_ok:
                # 若命中在引用句首，则拼接原始文书同句前置语境，防止抽取阶段截断导致“否认胸痛及气促→气促”获免审。
                sent_start = max((orig.rfind(sep, 0, pos) for sep in "。；;！？\n"), default=-1) + 1
                prefix_in_sent = (ref.doc_prefix + orig[:pos]) if sent_start == 0 else orig[sent_start:pos]
                if not _CONTEXT_GUARD.search(prefix_in_sent):
                    return True
            pos = orig.find(norm, pos + 1)
    return False


def _clause_is_structured_projection(clause: str, refs: list[_Reference]) -> bool:
    """仅接受确定性结构化标准投影模板，不使用词片剥离推定自由文本为程序直出。"""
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
    clauses = [
        sub
        for sent in sentences
        for sub in _SUB_CLAUSE.split(sent)
        if sub.strip()
    ]
    if not clauses:
        return "ai_summary"

    # 1. 仅引用结构化行且全部由结构化字段直出（含确定性检验趋势卡/检查直出卡） → structured
    from .structured_projection import matches_structured_card_projection

    if all(ref.row for ref in refs) and (
        all(_clause_is_structured_projection(c, refs) for c in clauses)
        or matches_structured_card_projection(text, refs, all_lab_rows=all_lab_rows)
    ):
        return "structured"
    # 2. 全部由完整语义上下文原文摘录构成 → excerpt（先整句后分句，避免完整多逗号原句被前分句修饰语误拦）
    if (sentences and all(_clause_is_full_context_excerpt(s, refs) for s in sentences)) or all(
        _clause_is_full_context_excerpt(c, refs) for c in clauses
    ):
        return "excerpt"
    # 3. 其余全部视为模型自由组织/归纳 → ai_summary（交医生审阅，绝不做自由中文语义等价猜测）
    return "ai_summary"


_TREND_CONNECTOR = re.compile(r"(?:回升至|降至|升至|降为|升为|恢复至|改善至|波动于|变化至|增至|减至|至|→|~|～|–|—|-)\s*$")
_RANGE_CONNECTOR_ONLY = re.compile(r"^(?:至|~|～|–|—|-)$")
_BOOK_YEAR_RE = re.compile(r"《[^》\n]*[（(]((?:19|20)\d{2})[）)][^》\n]*》")


def _is_cited_guideline_year(plain: str, measure: re.Match[str], refs: list[_Reference]) -> bool:
    """《...（2021）》类指南/共识出版年份若在所引原文同书名号内一致出现，不按检验数值误拦。"""
    if measure["op"] or measure["unit"]:
        return False
    val = measure["value"]
    if not re.fullmatch(r"(?:19|20)\d{2}", val):
        return False
    in_book = any(
        m.start() <= measure.start() and measure.end() <= m.end() and m.group(1) == val
        for m in _BOOK_YEAR_RE.finditer(plain)
    )
    if not in_book:
        return False
    return any(any(m.group(1) == val for m in _BOOK_YEAR_RE.finditer(ref.original)) for ref in refs if ref.original)


def _measure_with_inherited_unit(measure: re.Match[str], unit: str) -> dict[str, str | None]:
    return {"op": measure["op"], "value": measure["value"], "unit": unit}


def _supports_with_unit(
    measure: re.Match[str],
    prefix: str,
    ref: _Reference,
    clocks: list,
    *,
    raw_before: str = "",
    is_ref_bound: bool = False,
    inherited_unit: str = "",
) -> bool:
    if _supports(measure, prefix, ref, clocks, raw_before=raw_before, is_ref_bound=is_ref_bound):
        return True
    if not inherited_unit or measure["unit"]:
        return False
    return _supports(
        _measure_with_inherited_unit(measure, inherited_unit),
        prefix,
        ref,
        clocks,
        raw_before=raw_before,
        is_ref_bound=is_ref_bound,
    )


def _is_embedded_marker_digit(plain: str, measure: re.Match[str]) -> bool:
    """跳过检验项目名或分期编码内嵌的数字片段（如 CA15-3、CYFRA21-1、HE4、细胞角蛋白19片段、cT4N0M1b）。"""
    if measure["op"]:
        return False
    raw_before = plain[: measure.start()]
    unit = measure["unit"] or ""
    if not unit and _EMBEDDED_MARKER_BEFORE.search(raw_before):
        return True
    if any(m.start() <= measure.start() and measure.end() <= m.end() for m in _TNM_TOKEN_RE.finditer(plain)):
        return True
    # 兼容 HbA1c 等尾部紧贴单个字母的标识编码
    if raw_before.endswith(("HbA", "HBA")) and unit.lower() == "c":
        return True
    return False


def _is_parenthesized_ref_bound(plain: str, measure: re.Match[str], has_prior_primary: bool) -> bool:
    """识别紧跟检验实测值后的括号参考范围（如“40.106ng/ml（0.00-5.00）”），仍须经 _supports_reference_range 验真。"""
    if not has_prior_primary:
        return False
    before = plain[: measure.start()]
    open_idx = max(before.rfind("("), before.rfind("（"))
    if open_idx < 0:
        return False
    # 确认括号尚未在当前数值前闭合
    if max(before.rfind(")"), before.rfind("）")) > open_idx:
        return False
    after = plain[measure.end() :]
    close_rel = min((i for i in (after.find(")"), after.find("）")) if i >= 0), default=-1)
    if close_rel < 0:
        return False
    inner = plain[open_idx + 1 : measure.end() + close_rel].strip()
    return bool(_PAREN_RANGE_CONTENT.fullmatch(inner))


def _clause_issues(text, refs, add):
    # 逗号分隔的方向词应继承上一测值的具体行、项目与时点。
    prior_match = refs
    prior_clocks = []
    prior_subject = ""
    for plain, clocks, own_clocks in _iter_timed_clauses_with_origin(text):
        if len(clocks) <= 1:
            same_time = [ref for ref in refs if all(_at_time(clock, ref) for clock in clocks)]
            if clocks and not same_time:
                add("number_unverified", "所述日期或时间与引用记录不符", hard=True)
        else:
            # 同子句并列或区间日期（如“2026-08-02与2026-08-04”）：要求每个日期均有至少一条引用支撑，不苛求单条引用同时跨两天。
            per_clock = [[ref for ref in refs if _at_time(clock, ref)] for clock in clocks]
            if any(not hits for hits in per_clock):
                same_time = []
                add("number_unverified", "所述日期或时间与引用记录不符", hard=True)
            else:
                seen_ref_ids = set()
                same_time = []
                for hits in per_clock:
                    for ref in hits:
                        if id(ref) not in seen_ref_ids:
                            same_time.append(ref)
                            seen_ref_ids.add(id(ref))
        # 逗号后未显式写时钟的子句，若同句已引用同一原始文书中的其他无时钟连续事实（如“01:56血氧73%，吸氧浓度70%”），允许在同文书事实中核对数值，防止误踢出 same_time。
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
        eff_clocks = clocks or (prior_clocks if bare_qual else [])
        primary_matches: list[re.Match[str]] = []
        matched_primary: list[_Reference] | None = None
        last_primary_subject = ""
        last_primary_end = 0
        for idx, measure in enumerate(matches):
            raw_before = plain[: measure.start()]
            # 跳过诊断编码、检验/分期标识内嵌数字及《指南（年份）》一致引用年份。
            if (
                (_ICD_PREFIX.search(raw_before) and not measure["unit"] and not measure["op"])
                or _is_embedded_marker_digit(plain, measure)
                or _is_cited_guideline_year(plain, measure, measure_candidates or refs)
            ):
                continue
            is_ref_bound = bool(_REF_RANGE_PREFIX.search(raw_before)) or _is_parenthesized_ref_bound(
                plain, measure, bool(primary_matches)
            )
            if (
                not is_ref_bound
                and last_primary_subject
                and _TREND_CONNECTOR.fullmatch(plain[last_primary_end : measure.start()].strip())
            ):
                prefix = last_primary_subject
            else:
                prefix = _subject(raw_before)
            inherited_unit = ""
            if not measure["unit"] and idx + 1 < len(matches):
                nxt = matches[idx + 1]
                if nxt["unit"] and _RANGE_CONNECTOR_ONLY.fullmatch(plain[measure.end() : nxt.start()].strip()):
                    inherited_unit = nxt["unit"]
            m_refs = [
                ref
                for ref in measure_candidates
                if _supports_with_unit(
                    measure,
                    prefix,
                    ref,
                    clocks,
                    raw_before=raw_before,
                    is_ref_bound=is_ref_bound,
                    inherited_unit=inherited_unit,
                )
            ]
            if not m_refs:
                add("number_unverified", f"引用中未核实该项目的数值或单位（{measure[0].strip()}）", hard=True)
            if not is_ref_bound:
                primary_matches.append(measure)
                matched_primary = m_refs
                if prefix:
                    last_primary_subject = prefix
                last_primary_end = measure.end()
            elif matched_primary is None:
                matched_primary = m_refs
        if matched_primary is not None:
            matched = matched_primary
        if primary_matches:
            prior_subject = _subject(plain[: primary_matches[0].start()])
            prior_clocks = clocks
        elif not bare_qual:
            if not (matches and all(_REF_RANGE_PREFIX.search(plain[: m.start()]) for m in matches)):
                prior_subject = ""
                prior_clocks = []
        prior_match = matched
        for word in _QUALITATIVE.finditer(plain):
            prefix = prior_subject if bare_qual else _subject(plain[: primary_matches[0].start() if primary_matches else word.start()])
            candidates = matched or same_time
            if not any(_qualifies(word[0], prefix, ref, eff_clocks) for ref in candidates):
                # 仅在明确与已匹配结构化检验方向相反或跨时点反转时判为硬冲突；其余措辞差异降为待审。
                w_dir = _QUAL_DIR.get(word[0])
                lab_contradict = any(
                    ref.row
                    and "value" in ref.row
                    and (_named(prefix, ref) or len(candidates) == 1)
                    and (rd := _direction(ref.row)) is not None
                    and (
                        (w_dir == "high" and rd != "high")
                        or (w_dir == "low" and rd != "low")
                        or (w_dir == "normal" and rd != "normal")
                        or (w_dir == "abnormal" and rd == "normal")
                    )
                    for ref in candidates
                )
                is_hard = lab_contradict or _direction_reversed(text, same_time)
                add("wording_unverified", "定性措辞与引用原文或报告参考范围不一致", hard=is_hard)


_CONJOINED_STATE_SPLIT = re.compile(r"[、及和与]")
_TENTATIVE_OR_PAST_STATE_RE = re.compile(r"既往|曾|拟|计划|暂缓|尚未|未能|未予|待")


def _split_conjoined_state_subjects(name: str) -> list[str]:
    cleaned = _clean_lab_name(name)
    parts = [p.strip() for p in _CONJOINED_STATE_SPLIT.split(cleaned) if len(p.strip()) >= 2]
    return parts if len(parts) > 1 else [cleaned]


def _state_evidence(ref):
    row = ref.row or {}
    if row.get("drug_name"):
        yield _normalized(row["drug_name"]), "active", []
        stripped = _strip_drug_tags(row["drug_name"])
        if stripped and stripped != _normalized(row["drug_name"]):
            yield stripped, "active", []
        return
    item = row.get("item_name") or row.get("item_code") or row.get("exam_name")
    if item and (value := result_value(str(row.get("value", ref.original)))):
        norm_item = _clean_lab_name(item)
        yield norm_item, value, []
        return
    for plain, clocks in _timed_clauses(state_clauses(ref.original)):
        if pair := state_pair(plain):
            name, value = pair
            if not name and row.get("exam_name") and result_value(plain) == value:
                name = _normalized(row["exam_name"])
            if name:
                norm_name = _clean_lab_name(name)
                yield norm_name, value, clocks
                for part in _split_conjoined_state_subjects(norm_name):
                    if part != norm_name:
                        yield part, value, clocks


def _state_subject_matches(name: str, subject: str, ref: _Reference, state: str) -> bool:
    if name == subject:
        return True
    clean_name = _clean_lab_name(name)
    clean_subject = _clean_lab_name(subject)
    if clean_name == clean_subject:
        return True
    drug_prefix_ok = (
        state in ("active", "stopped")
        and bool((ref.row or {}).get("drug_name"))
        and len(clean_name) >= 3
        and clean_subject.startswith(clean_name)
    )
    result_suffix_ok = (
        clean_name
        and clean_subject
        and len(clean_subject) >= 2
        and clean_name.endswith(clean_subject)
        and (
            clean_name[: -len(clean_subject)] in _normalized(ref.original)
            or (
                bool(ref.row)
                and "value" in (ref.row or {})
                and clean_name[: -len(clean_subject)] in {"尿", "粪", "大便", "血", "痰"}
            )
        )
    )
    return bool(drug_prefix_ok or result_suffix_ok)


def _state_issues(text, refs):
    """项目、状态及时间应来自同一条临床记录。区分明确状态矛盾（hard）与原文措辞未标准化的待审（soft）。"""
    if not mentions_state(text):
        return
    evidence = [(ref, *entry) for ref in refs if ref.source_ids for entry in _state_evidence(ref)]
    for plain, clocks in _timed_clauses(state_clauses(text)):
        if _GAP_NEGATION.search(_normalized(plain)):
            continue
        pair = state_pair(plain)
        if not pair:
            continue
        raw_name, value = pair
        subjects = _split_conjoined_state_subjects(raw_name) if raw_name else [""]
        for name in subjects:
            matches = set()
            exact_matches = set()
            active_order = False
            for ref, subject, state, times in evidence:
                if not _state_subject_matches(name, subject, ref, state):
                    continue
                if times:
                    if not all(_matches_clock(clock, times) for clock in clocks):
                        continue
                elif clocks and (_find_clocks(ref.original) or not all(_at_time(c, ref) for c in clocks)):
                    continue
                matches.add(state)
                if _clean_lab_name(name) == _clean_lab_name(subject):
                    exact_matches.add(state)
                active_order |= bool((ref.row or {}).get("drug_name"))
            if matches == {value}:
                continue
            # 同名无标本前缀检验行（如尿/粪“隐血”同日各有一行）若已命中本项期望状态且无精确同名冲突，不误判两份不同标本互相矛盾。
            if value in matches and not exact_matches and value not in ("active", "stopped"):
                yield "wording_unverified", "检验行未标明标本前缀，请核对对应标本的阴阳性结果", False
                continue
            if active_order and value == "stopped":
                yield "wording_unverified", "引用的是截止时在用医嘱，无法据此认定已停药", True
                continue
            # 区分“已证明矛盾/无依据实体”与“同实体在引文中存在且无相反/既往/计划冲突的自然语言表述差异”
            if value in ("active", "stopped") and not matches and name and not clocks:
                same_entity_refs = [
                    r for r in refs if r.source_ids and r.original and name in _normalized(r.original)
                ]
                if same_entity_refs and not any(
                    _TENTATIVE_OR_PAST_STATE_RE.search(r.original)
                    or any(
                        _state_subject_matches(name, subj, er, st) and st != value
                        for er, subj, st, _ in evidence
                        if er is r
                    )
                    for r in same_entity_refs
                ):
                    yield "wording_unverified", "用药状态为自然语言归纳，请对照原文核实", False
                    continue
            if value == "stopped" and not matches and name and len(subjects) > 1 and not clocks:
                # 并列停用项（如“停用心电监护及吸氧” vs “停用心电监护及氧气”）：若其余并列项已核实停用且同引文有停用记录而无在用矛盾，降为待审。
                other_stopped = any(
                    any(
                        _state_subject_matches(other_n, subj, er, st) and st == "stopped"
                        for er, subj, st, _ in evidence
                    )
                    for other_n in subjects
                    if other_n != name
                )
                has_active_conflict = any(
                    _state_subject_matches(name, subj, er, st) and st == "active"
                    for er, subj, st, _ in evidence
                )
                if other_stopped and not has_active_conflict:
                    yield "wording_unverified", "并列停用项目措辞与原文略有差异，请对照原文核实", False
                    continue
            if value in ("active", "stopped"):
                yield "citation_unverified", "请核对药名、在用或停用状态及时间，改写或删除此句", True
            else:
                yield "citation_unverified", "请核对检查项目、阴阳性及时间，改写或删除此句", True


def _direction_reversed(text, refs) -> bool:
    """检查旧稿中同一项目（含同时点）的定性方向是否与所引证据直接相反（如升高↔降低）。"""
    if not _QUALITATIVE.search(text):
        return False
    entries: list[tuple[str, str, list, _Reference]] = []
    for ref in refs:
        if not ref.source_ids:
            continue
        if ref.row and "value" in ref.row:
            d = _direction(ref.row)
            name = _normalized(str(ref.row.get("item_name") or ref.row.get("item_code") or ""))
            if name and d:
                entries.append((name, d, [], ref))
            continue
        for plain_clause, src_clocks in _iter_timed_clauses(ref.original):
            for m in _QUALITATIVE.finditer(plain_clause):
                d = _QUAL_DIR.get(m[0])
                name = _subject(plain_clause[: m.start()])
                if name and d:
                    entries.append((name, d, src_clocks, ref))
    if not entries:
        return False
    for plain, clocks in _iter_timed_clauses(text):
        for m in _QUALITATIVE.finditer(plain):
            d = _QUAL_DIR.get(m[0])
            prefix = _subject(plain[: m.start()])
            if not prefix or not d:
                continue
            matched_dirs = set()
            for name, sd, src_clocks, ref in entries:
                if not (name.endswith(prefix) or prefix.endswith(name)):
                    continue
                if clocks:
                    if src_clocks:
                        if not all(_matches_clock(c, src_clocks) for c in clocks):
                            continue
                    elif _find_clocks(ref.original) or not all(_at_time(c, ref) for c in clocks):
                        continue
                matched_dirs.add(sd)
            if matched_dirs and d not in matched_dirs:
                return True
    return False


def unverified_state(block, references) -> bool:
    refs = [references[key] for key in block["fact_ids"] if references.get(key)]
    return any(is_hard for _, _, is_hard in _state_issues(block["text"], refs)) or _direction_reversed(block["text"], refs)


def has_unverified_states(
    items,
    *,
    snapshot,
    sources,
    facts,
    saved_structured: dict | None = None,
    saved_tables: dict | None = None,
) -> bool:
    """旧稿签署/导出前按稳定引用复核状态与方向反转，不复用旧的核验结果或人工确认。"""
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
        # 若所引用的结构化行（如 L01/X01/O01）在当前来源中已删除或内容变更而无法还原，保守阻断。
        if any(key in refs and refs[key] is None for key in keys):
            return True
        if unverified_state(block, refs):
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
    """判断句块是否存在明确矛盾、指令或证据失效（不可点击确认，必须改写或删除）。"""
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
    """签署与导出共用的严格复核入口（R1–R3 + E3/E4）：同时核验全部正文句块与全部实际展示的表格行。"""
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
    for section, block in blocks(content):
        if has_hard_conflicts(
            block,
            refs,
            disputed,
            block.get("alert") if section == "data_alerts" else None,
            section=section,
        ):
            return True
    # R3：复核实际展示的结构化表格行（labs/exams/orders），即使正文未引用也不可放行已删除或篡改时间的展示行。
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


_CLAUSE_KEEP_Q = re.compile(r"[。；;，,、！!\n]")
_QUESTION_CLAUSE_RE = re.compile(r"是否|能否|可否|有无|待排|待明确|待诊|尚需核对|[?？]")


def _has_negated_term(clauses: list[str], suffix: str) -> bool:
    short = suffix[:2]
    for p in clauses:
        if not _NEGATION.search(p):
            continue
        if suffix in p or (len(short) >= 2 and short in p):
            return True
    return False


def _negation_conflict(text, ref, *, all_refs: list[_Reference] | None = None):
    """核对同一主张的否定极性，防止转述时反转‘未/无’；避免逐字摘录自冲突、问句误判及忽略后置否定（如‘变化不著’）。"""
    norm_text = _normalized(text)
    norm_ref = _normalized(ref.original)
    if norm_text and norm_text == norm_ref:
        return False
    text_clauses = _CLAUSE_KEEP_Q.split(norm_text)
    ref_clauses = _CLAUSE_KEEP_Q.split(norm_ref)
    other_originals = [
        _normalized(r.original) for r in (all_refs or ()) if r is not ref and r.kind != "question" and r.original
    ]
    for is_claim_source, val_clauses, oth_clauses in (
        (False, ref_clauses, text_clauses),
        (True, text_clauses, ref_clauses),
    ):
        for phrase in val_clauses:
            match = _NEGATION.search(phrase)
            if not match:
                continue
            if is_claim_source and _GAP_NEGATION.search(phrase):
                continue
            suffix = re.sub(r"^(?:再|曾|见|诉|出现|明显|有|予|提示|自诉)*", "", phrase[match.end() :])
            suffix = suffix.strip("?？")
            if len(suffix) < 2:
                continue
            # 若对侧本身已包含同一主体的否定表述（如“高血压？患者既往无高血压病史”逐字或完整转述），不构成极性反转。
            if _has_negated_term(oth_clauses, suffix):
                continue
            # 若句中否定主张（如“既往无高血压病史”）已由另一条所引证据明确以否定形式支撑，不误判为与阳性待排证据冲突。
            if is_claim_source and other_originals:
                if any(_has_negated_term(_CLAUSE_KEEP_Q.split(orig), suffix) for orig in other_originals):
                    continue
            # 对称：若某条证据含否定（如 F01 既往无高血压），但句中阳性提及（如“高血压？”）已由另一条所引证据（F02）正面支撑，不误判为丢失否定。
            if not is_claim_source and other_originals:
                if any(
                    any(
                        (pos := p.find(suffix)) >= 0 and not _NEGATION.search(p[:pos])
                        or (len(suffix) >= 2 and (pos2 := p.find(suffix[:2])) >= 0 and not _NEGATION.search(p[:pos2]))
                        for p in _CLAUSE_KEEP_Q.split(orig)
                    )
                    for orig in other_originals
                ):
                    continue
            for candidate in oth_clauses:
                if _QUESTION_CLAUSE_RE.search(candidate):
                    continue
                index = candidate.find(suffix)
                if index < 0 and len(candidate) >= 2:
                    # “未诉胸闷等症状”不能简写成“诉胸闷”。
                    index = candidate.find(suffix[:2])
                if index >= 0 and not _NEGATION.search(candidate[:index]) and not _NEGATION.search(candidate[index:]):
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
        # 无法定位疑错值时不把同一条记录作为免责依据。
        return True


def _shares_terms(text, refs):
    """无任何共同词的标题、诊断等短句需要核对。词面相交本身不代表临床语义等价。"""
    words = re.findall(r"(?=([\u3400-\u9fff]{2}))", text)
    if not words:
        return True
    return any(
        word in ref.original or (ref.row and word in str(ref.row.get("exam_name") or ""))
        for ref in refs
        for word in words
    )


def _collect_lab_rows(references: dict[str, _Reference | None]) -> list[dict]:
    """整份草稿准备一次全病例检验行集合，避免在每个句块重复遍历复制。"""
    return [
        {
            **ref.row,
            "fact_id": ref.row.get("fact_id") or ref.fact_id,
            "available_at": ref.row.get("available_at") or ref.available_at,
        }
        for ref in references.values()
        if ref is not None and ref.row and "value" in ref.row
    ]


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
            add("wording_unverified", "含既有会诊/检查报告原文建议，已核实出自原记录，请医生核对确认", hard=False)
        else:
            add("directive_unverified", "含指令性治疗表述，须改写或删除", hard=True)
    # R4：医生讨论题面（Qxx）不能充当临床病历证据；临床断言章节的数值、时点、状态与共同词核验彻底排除题面。
    if refs and not clinical_refs and section != "conflict":
        add("citation_unverified", "讨论问题不能代替临床病历证据，请补充原始病历引用或删除", hard=True)
    # 题面仅用于关联讨论问题，临床断言章节（section != "conflict"）的所有事实核验只使用临床证据。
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
        for ref in clinical_refs:
            if _negation_conflict(text, ref, all_refs=clinical_refs):
                add("citation_unverified", "句中否定含义与原文不符", hard=True)
        for note in evidence_conflicts(
            text,
            (ref.original for ref in clinical_refs if ref.source_ids),
            (ref.row["drug_name"] for ref in clinical_refs if ref.row and ref.row.get("drug_name")),
        ):
            add("citation_unverified", note, hard=True)
        if (
            fact_refs
            and not _shares_terms(text, fact_refs)
            and not _QUANTITY.search(text)
            and not _QUALITATIVE.search(text)
        ):
            add("citation_unverified", "句子与所引原文缺少可核实的共同词", hard=False)
        if clinical_refs:
            for status, note, is_hard in _state_issues(text, clinical_refs):
                add(status, note, hard=is_hard)
        _clause_issues(text, fact_refs, add)

    # 服务端强制判定四种内容来源，并永久保留初始来源 origin_provenance（防医生微调标点覆盖 AI 归纳来源）。
    provenance = _classify_provenance(
        block,
        text,
        clinical_refs,
        section=section,
        doctor_edited=doctor_edited,
        all_lab_rows=lab_rows,
    )
    origin_provenance = block.get("origin_provenance") if doctor_edited and block.get("origin_provenance") else provenance

    if not doctor_edited and not stale_evidence and not hard_issues and not issues and provenance == "ai_summary":
        add("wording_unverified", "AI 归纳内容，请医生核对原引文后审阅确认", hard=False)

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
                # 清除模型可能伪造的来源与审定字段，完全由服务端重新判定。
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
_RANGE_SEPARATOR_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:[~～–—]|至)\s*\d+(?:\.\d+)?")


def relink_missing_refs(
    draft: dict,
    *,
    snapshot,
    sources,
    facts,
    nominations,
    discussion_points=None,
) -> int:
    """严格归属引用回查：仅在完整事实归属明确且无矛盾冲突时补挂漏标 fact_id，绝不凭孤立数字补挂。

    支持两类高置信归属：
    1. 患者本人年龄（N岁，排除家属年龄），且本住院全部年龄记载一致为 N 岁；
    2. 具名指标（subject 非空，非区间概括）在全病例非疑错临床证据中满足同指标、同数值、同单位、同时点，
       且不存在同指标同时点异值冲突。
    返回实际补挂的引用条数。
    """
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

    # 预计算全病例患者本人年龄（仅当本住院所有年龄记载一致时允许补挂）
    age_refs: dict[str, list[str]] = {}
    for fid, ref in valid_clinical:
        if ref.kind != "fact" or not ref.original:
            continue
        for m in _PATIENT_AGE_RE.finditer(ref.original):
            age_refs.setdefault(m.group(1), []).append(fid)
    unique_patient_age = next(iter(age_refs)) if len(age_refs) == 1 else None

    added_count = 0
    for section, block in blocks(draft):
        # dept_focus 受限于各清单允许证据集合，不跨清单补挂；data_alerts/rule_hints 不改写提名引用。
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

        # 仅在当前句块存在未核实数值时尝试严格归属回查
        probe_issues: set[str] = set()
        _verify(
            block.copy(),
            refs,
            disputed,
            None,
            section=section,
            hard_issues_out=probe_issues,
        )
        if "number_unverified" not in probe_issues:
            continue

        # 1. 患者本人年龄唯一一致归属回查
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

        # 2. 具名指标 + 精确数值 + 精确单位 + 精确时点回查（跳过区间概括如 96%～100%）
        for plain, clocks, own_clocks in _iter_timed_clauses_with_origin(text):
            if _RANGE_SEPARATOR_RE.search(plain):
                continue
            for match in _QUANTITY.finditer(plain):
                raw_before = plain[: match.start()]
                if _REF_RANGE_PREFIX.search(raw_before):
                    continue
                prefix = _subject(raw_before)
                if not prefix or match["unit"] == "岁":
                    continue
                if any(_supports(match, prefix, r, clocks, raw_before=raw_before) for r in existing_refs):
                    continue
                # 查找全病例非疑错临床证据中满足完整归属的候选
                matched_fids = [
                    fid
                    for fid, r in valid_clinical
                    if fid not in existing_ids
                    and _supports(match, prefix, r, clocks, raw_before=raw_before)
                ]
                if not matched_fids:
                    continue
                # 矛盾保护：若同指标同时点存在结构化不同数值（或无日期时同指标结构化多值不同），绝不补挂
                claim_measure = _measure(match)
                struct_vals_for_metric = set()
                for _, r in valid_clinical:
                    if not (r.row and "value" in r.row):
                        continue
                    if not _named(prefix, r):
                        continue
                    if clocks and not all(_at_time(c, r) for c in clocks):
                        continue
                    rm = _QUANTITY.fullmatch(f"{r.row.get('value', '')} {_unit(r.row.get('unit', ''))}".strip())
                    if rm is not None:
                        struct_vals_for_metric.add(_measure(rm))
                if len(struct_vals_for_metric) > 1 or (
                    struct_vals_for_metric and claim_measure not in struct_vals_for_metric
                ):
                    continue
                # 优先挂结构化 L 行，其次最早病程事实 F
                chosen = next((f for f in matched_fids if f.startswith("L")), matched_fids[0])
                existing_ids.append(chosen)
                existing_refs.append(refs[chosen])
                added_count += 1

        if len(existing_ids) > len(block.get("fact_ids") or []):
            block["fact_ids"] = existing_ids
    return added_count
