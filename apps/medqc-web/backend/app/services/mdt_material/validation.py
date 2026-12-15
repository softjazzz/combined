"""MDT 逐句核对。只信任本次取材的原文、具体报告行和医生确认的题面。"""

import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .evidence_conflicts import evidence_conflicts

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


@dataclass(frozen=True)
class _Reference:
    original: str
    source_ids: tuple[str, ...] = ()
    row: dict | None = None
    available_at: datetime | None = None


def _references(snapshot, sources, facts, discussion_points):
    """文书编号冲突时不猜测归属。模型的 text、摘要、整张检验表都不能证明数值。"""
    docs = {}
    for doc in snapshot.documents:
        for key in (doc["document_id"], *doc.get("aliases", ())):
            docs[key] = None if key in docs else doc
    refs = {}
    for key, row in structured_evidence(sources).items():
        if key.startswith("L"):
            text = f"{row.get('item_name') or row.get('item_code')} {row['value']} {row['unit']}"
        elif key.startswith("O"):
            text = f"{row['drug_name']} {row['dose']} {row['unit']}"
        else:
            text = row["conclusion"]
        refs[key] = _Reference(text, (row["record_id"],), row)
    for i, point in enumerate(discussion_points or [], 1):
        refs[f"Q{i:02d}"] = _Reference(point["text"])
    for fact in facts:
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
        refs[key] = _Reference(
            doc["content"][slice(*span)],
            (doc["document_id"], *doc.get("aliases", ())),
            available_at=doc.get("dt"),
        )
    return refs


_DIRECTIVE = re.compile(
    r"应立即|(?:建议|应当|应予|应|务必|必须|需立即|请立即|立即|推荐|宜|可考虑)"
    r"(?:患者|尽快|立即|进一步|继续|予以|考虑|改为|尽早|先)*"
    r"(?:换用|改用|使用|给予|加用|停用|停药|用药|调整|减量|加量|口服|静滴|静注|服用|注射|开始|予|行|实施|进行|安排|手术|治疗|抗感染|抗凝)"
    r"|(?:建议|应当|必须|推荐)[^。；！？\n]{0,16}(?:手术|治疗|切除术|用药|给药|停药)"
)
_INTERNAL = re.compile(r"(?<![a-zA-Z0-9])(?:F|X|L|O|Q)\d{2,}(?![a-zA-Z0-9])")
_BLANK_CITE = re.compile(r"[\[【（(][\s,，、;；]*[\]】）)]")
_NO_RECORD = re.compile(r"^(?:病历未见|未见记录|病历未见相关记录)[。.]?$")
_CLOCK = re.compile(
    r"(?<!\d)(?:(?P<year>\d{4})[-/年])?(?P<month>0?[1-9]|1[0-2])[-/月](?P<day>0?[1-9]|[12]\d|3[01])日?(?![\d.])"
    r"|(?<!\d)(?P<hour>[01]?\d|2[0-3])[:：](?P<minute>[0-5]\d)(?::(?P<second>[0-5]\d))?(?!\d)"
)
_QUANTITY = re.compile(
    r"(?P<op>[<>]=?|[≥≤])?\s*(?P<value>[-+]?\d+(?:\.\d+)?)\s*"
    r"(?P<unit>(?:[a-zA-Zμµ]+(?:/[a-zA-Zμµ]+)*|%|％|℃|°C|毫克|微克|克|毫升|升|千克|片|支|粒|分|小时|天|次|岁|级|度|单位))?"
)
_CLAUSE = re.compile(r"[。；;，,、！？\n]")
_QUALITATIVE = re.compile(r"升高|偏高|增高|降低|偏低|未见异常|无异常|异常|正常|↑|↓")
_REFERENCE_RANGE = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*[-~～–—至]\s*([-+]?\d+(?:\.\d+)?)")


def clean_text(text: str) -> str:
    """只清除内部证据编号，不改变临床数字、引号、原文措辞。"""
    return _BLANK_CITE.sub("", _INTERNAL.sub("", text)).strip()


def _at_time(clock, ref):
    if not ref.row and _CLOCK.search(ref.original):
        return clock[0] in ref.original
    row = ref.row or {}
    when = (
        row.get("report_time")
        or row.get("prescribed_datetime")
        or row.get("available_at")
        or ref.available_at
    )
    return when and all(int(v) == getattr(when, k, None) for k, v in clock.groupdict().items() if v)


def _unit(value):
    # 毫克与克等不做换算，避免同数不同单位被放行。
    return (value or "").replace("µ", "μ").replace("％", "%").replace("ℓ", "L")


def _measure(match):
    return match["op"] or "", Decimal(match["value"]), _unit(match["unit"])


def _subject(prefix: str) -> str:
    subject = re.split(r"[→，,；。]|(?:显示|提示|记录|报告|查见|可见|复查|使用|予以|给予|在用|转述)", prefix)[
        -1
    ]
    subject = re.sub(
        r"(?:[：:=为约至达是]|剂量|测值|结果|降至|升至|下降|升高|偏高|偏低|测得)+$", "", _normalized(subject)
    )
    return subject.strip("（）() ")


def _named(prefix, ref):
    """具体项目和数值须处在同一条证据里，不能在甲、乙两个引用之间拼接。"""
    if not prefix:
        return True
    row = ref.row or {}
    names = [row.get(key) for key in ("drug_name", "item_name", "item_code") if row.get(key)]
    if names:
        return any(prefix.endswith(_normalized(name)) for name in names)
    return prefix in _normalized(ref.original)


def _supports(claim, prefix, ref, clocks):
    row = ref.row or {}
    if "dose" in row or "value" in row:
        if not _named(prefix, ref):
            return False
        value = str(row.get("dose", row.get("value", "")))
        measure = _QUANTITY.fullmatch(f"{value} {row['unit']}".strip())
        return measure and _measure(measure) == _measure(claim)
    # 文书中的两项数值也不能跨项目借用。只在同一短句中找所声称的项目和数字。
    for clause in _CLAUSE.split(ref.original):
        if clocks and _CLOCK.search(ref.original) and not all(clock[0] in clause for clock in clocks):
            continue
        without_time = _CLOCK.sub("", clause)
        for match in _QUANTITY.finditer(without_time):
            if _measure(match) != _measure(claim):
                continue
            source_name = _subject(without_time[: match.start()])
            if not prefix or (source_name and (source_name.endswith(prefix) or prefix.endswith(source_name))):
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
    bounds = _REFERENCE_RANGE.fullmatch(str(row.get("reference_range") or "").strip())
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


def _qualifies(word, prefix, ref):
    if not _named(prefix, ref):
        return False
    if not ref.row or "value" not in ref.row:
        return word in ref.original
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


def _clause_issues(text, refs, add):
    # 日期、时间可单独写在上一分句，逗号分隔的方向词应继承上一测值的具体行。
    prior_match, prior_clocks = refs, []
    for clause in _CLAUSE.split(text):
        own_clocks = list(_CLOCK.finditer(clause))
        clocks = own_clocks or prior_clocks
        same_time = [ref for ref in refs if all(_at_time(clock, ref) for clock in clocks)]
        if clocks and not same_time:
            add("number_unverified", "所述日期或时间与引用记录不符")
        plain = _CLOCK.sub("", clause)
        prior_clocks = clocks if not plain.strip() else []
        matches = list(_QUANTITY.finditer(plain))
        matched = prior_match if _QUALITATIVE.fullmatch(plain.strip()) else same_time
        for measure in matches:
            prefix = _subject(plain[: measure.start()])
            matched = [ref for ref in same_time if _supports(measure, prefix, ref, clocks)]
            if not matched:
                add("number_unverified", f"引用中未核实该项目的数值或单位（{measure[0].strip()}）")
        prior_match = matched
        for word in _QUALITATIVE.finditer(plain):
            prefix = _subject(plain[: matches[0].start() if matches else word.start()])
            if not any(_qualifies(word[0], prefix, ref) for ref in matched):
                add("wording_unverified", "定性措辞与引用原文或报告参考范围不一致")


def _negation_conflict(text, ref):
    """核对同一主张的否定极性，防止整句引文正确但转述时丢掉‘未’。"""
    for positive, negative in (("阳性", "阴性"), ("阴性", "阳性")):
        if positive in text and positive not in ref.original and negative in ref.original:
            return True
    for value, other in ((ref.original, text), (text, ref.original)):
        for phrase in _CLAUSE.split(_normalized(value)):
            match = _NEGATION.search(phrase)
            if not match:
                continue
            suffix = re.sub(r"^(?:再|曾|见|诉|出现|明显|有|予|提示|自诉)*", "", phrase[match.end() :])
            if len(suffix) < 2:
                continue
            for candidate in _CLAUSE.split(_normalized(other)):
                index = candidate.find(suffix)
                if index < 0 and len(candidate) >= 2:
                    # “未诉胸闷等症状”不能简写成“诉胸闷”。
                    index = candidate.find(suffix[:2])
                if index >= 0 and not _NEGATION.search(candidate[:index]):
                    return True
    return False


def _suspect(ref, anomaly):
    ids = set(anomaly.get("suspect_ids", ()))
    if not ids.intersection(ref.source_ids):
        return False
    disputed = anomaly.get("suspect_values", [])
    if not disputed:
        return True
    tokens = {Decimal(m["value"]) for m in _QUANTITY.finditer(ref.original)}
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
    return any(word in ref.original for ref in refs for word in words)


def _verify(block, references, disputed, own_alert, *, notes_by_issue: dict[str, list[str]] | None = None):
    notes = []
    issues = set()

    def add(status, note):
        issues.add(status)
        if notes_by_issue is not None and note not in notes_by_issue.setdefault(status, []):
            notes_by_issue[status].append(note)
        if note not in notes:
            notes.append(note)

    text = clean_text(block["text"])
    block["text"] = text
    if _DIRECTIVE.search(_normalized(text)):
        add("directive_unverified", "含指令性治疗表述，须改写或删除")
    keys = block.get("fact_ids") or []
    if not keys and not _NO_RECORD.fullmatch(text):
        add("citation_unverified", "缺少可核实的引用")
    refs = []
    for key in keys:
        ref = references.get(key)
        if not ref:
            add("citation_unverified", "引用不存在、来源不唯一或引文未在原文中连续命中")
        elif any(_suspect(ref, a) and own_alert != a["alert_id"] for a in disputed):
            add("citation_unverified", "疑错记录不可作为其他内容的依据")
        else:
            refs.append(ref)
            if _negation_conflict(text, ref):
                add("citation_unverified", "句中否定含义与原文不符")
    # 题面可佐证医生的问题，不能抵消临床引文里的明确差异。
    for note in evidence_conflicts(
        text,
        (ref.original for ref in refs if ref.source_ids),
        (ref.row["drug_name"] for ref in refs if ref.row and ref.row.get("drug_name")),
    ):
        add("citation_unverified", note)
    if (
        refs
        and not _shares_terms(text, refs)
        and not _QUANTITY.search(text)
        and not _QUALITATIVE.search(text)
    ):
        add("citation_unverified", "句子与所引原文缺少可核实的共同词")
    if any((ref.row or {}).get("drug_name") and ref.row["drug_name"] in text for ref in refs):
        if re.search(r"已停|已撤销|已取消|(?<!未)停用", text):
            add("wording_unverified", "引用的是截止时在用医嘱，无法据此认定已停药")
    _clause_issues(text, refs, add)
    order = ("directive_unverified", "citation_unverified", "number_unverified", "wording_unverified")
    ordered = [issue for issue in order if issue in issues]
    block.update(
        verification_status=ordered[0] if ordered else "verified",
        verification_issues=ordered,
        verification_notes=notes,
    )


def validate_draft(draft: dict, *, snapshot, sources, facts, nominations, discussion_points=None) -> dict:
    """每次完整重验，忽略模型、修复前和历史稿件携带的核对状态。"""
    result = deepcopy(draft)
    refs = _references(snapshot, sources, facts, discussion_points)
    errors = {a["alert"] for a in result.get("data_alerts", []) if a.get("is_error") is True}
    disputed = [a for a in nominations.get("anomalies", []) if a["alert_id"] in errors]

    def visit(item, section):
        if isinstance(item, list):
            for entry in item:
                visit(entry, section)
        elif isinstance(item, dict):
            if "text" in item:
                _verify(item, refs, disputed, item.get("alert") if section == "data_alerts" else None)
            for child in item.values():
                if isinstance(child, (list, dict)):
                    visit(child, section)

    for section, data in result.items():
        visit(data, section)
    return result
