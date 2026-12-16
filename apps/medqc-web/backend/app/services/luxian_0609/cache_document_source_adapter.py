"""已同步文书的显式栏目适配，不写库、不推断临床事实或跨系统关联。"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any, Mapping, Sequence

DIAGNOSIS_PARENTS = {
    "admission_record_diagnosis": ("admission_record", ("入院诊断", "初步诊断")),
    "first_course_record_diagnosis": ("first_course_record", ("初步诊断", "第一诊断")),
    "discharge_record_diagnosis": ("discharge_record", ("出院诊断", "死亡诊断")),
}
_HEADINGS = (
    "主诉", "现病史", "既往史", "体格检查", "辅助检查", "病例特点", "诊断依据",
    "入院诊断", "初步诊断", "第一诊断", "出院诊断", "死亡诊断", "鉴别诊断",
    "诊疗计划", "治疗计划", "治疗经过", "诊疗经过", "出院情况", "出院医嘱",
    "出院带药", "出院用药", "出院指导", "随访计划", "医师签名", "医师签字",
)


_INLINE_DELIMITERS = frozenset(" \t\u3000\r\n。；;！？!?，,、：:.-—/）)]】")
_OPENING_WRAPPER_CHARS = frozenset("“\"‘'「『（(")
_PROSE_LEADIN_PREFIXES = (
    "结合", "参考", "详见", "追问", "补充", "复核", "核对", "查阅", "引用", "引述",
    "转抄", "抄录", "复制", "修改", "修正", "提及", "提到", "关于", "针对", "对于",
    "上述", "按照", "根据", "依据", "符合", "支持", "考虑", "拟定", "制定", "调整",
    "继续", "完善", "复查", "相关", "各项", "必要", "患者", "病人", "患儿",
    "入院记录", "首次病程", "病程记录", "出院记录", "原记录", "前记录",
    "原", "该", "其", "此", "无", "有", "查", "行", "示", "见", "问", "写", "述",
    "的", "与", "和", "及", "并", "或", "在", "对", "将", "把", "从", "由", "为", "是", "非",
)
_QUOTE_PAIRS = (("“", "”"), ("「", "」"), ("『", "』"))
_INLINE_NUMBERING = (
    r"(?:(?:[一二三四五六七八九十]+|[1-9]\d?)[、.．][ \t\u3000]*"
    r"|[（(](?:[一二三四五六七八九十]+|[1-9]\d?)[)）][ \t\u3000]*)"
)


def _section_pattern(headings: tuple[str, ...]) -> re.Pattern[str]:
    ordered = tuple(sorted(dict.fromkeys(headings), key=len, reverse=True))
    labels = "|".join(map(re.escape, ordered))
    # 分支1：独立成行标题（行首可带中文/数字序号与方括号，冒号可选，或行尾独立成行）；
    # 分支2：行内显式冒号/方括号标题（兼容单行无换行文书、全半角空格、Tab、标点、连续文本及“：:”连用冒号）。
    return re.compile(
        rf"(?:^|[\n\r])[ \t\u3000]*(?:{_INLINE_NUMBERING})?"
        rf"[【\[]?(?P<line_label>{labels})[】\]]?[ \t\u3000]*(?:[:：]+|(?=[\r\n]|$))[ \t\u3000]*"
        rf"|(?:{_INLINE_NUMBERING})?(?P<inline_bracket>[【\[])(?P<bracket_label>{labels})[】\]][ \t\u3000]*[:：]*[ \t\u3000]*"
        rf"|(?:{_INLINE_NUMBERING})?(?P<inline_label>{labels})[ \t\u3000]*[:：]+[ \t\u3000]*"
    )


def _inside_unclosed_quote(prefix: str) -> bool:
    for left, right in _QUOTE_PAIRS:
        last_open = prefix.rfind(left)
        if last_open >= 0 and last_open > prefix.rfind(right):
            return True
    if prefix.count('"') % 2 == 1:
        return True
    return False


def _is_valid_inline_heading(text: str, match: re.Match[str]) -> bool:
    """过滤正文自然提及、引号内引用及上级医师引述的伪栏目，仅放行明确结构边界。"""
    if match.group("line_label") is not None:
        return True
    start = match.start()
    if start == 0:
        return True
    prefix = text[:start]
    if _inside_unclosed_quote(prefix):
        return False
    prev_char = text[start - 1]
    if prev_char in _OPENING_WRAPPER_CHARS:
        return False
    if match.group("inline_bracket") is not None:
        return True
    label = match.group("inline_label") or ""
    # 检查跳过前导分隔符前是否紧跟引用/引述前导语（如“引用入院记录：现病史：”）。
    stripped_prefix = prefix.rstrip(" \t\u3000")
    if prev_char in _INLINE_DELIMITERS:
        # 仅在紧邻前导标点为冒号或逗号时防“引用入院记录：现病史：”这类显式引述。
        before_delim = stripped_prefix.rstrip("：:，,、 \t\u3000")
        if (
            stripped_prefix
            and stripped_prefix[-1] in "：:，,"
            and any(
                before_delim.endswith(lead)
                for lead in ("引用", "引述", "转抄", "抄录", "复制", "引用入院记录", "引述入院记录", "详见入院记录", "参考入院记录")
            )
        ):
            return False
        return True
    # 连续无空格、无标点场景（如“可靠程度可靠现病史：”）：拒绝紧跟正文动词/修饰词或通用短语误切。
    if any(prefix.endswith(lead) for lead in _PROSE_LEADIN_PREFIXES):
        return False
    # 非核心单行连续分节的高歧义泛词在无任何分隔符时保持保守，避免正文“查体正常辅助检查：...”或“修改诊断依据：...”误截。
    if label in {"辅助检查", "体格检查", "诊断依据", "诊疗计划", "治疗计划", "出院指导", "随访计划"}:
        return False
    return True


_SECTION = _section_pattern(_HEADINGS)
_NUMBERED = re.compile(r"(?:^|[\n\r；;]|\s)(?P<number>[1-9]\d{0,2})[、.．)](?!\d)\s*")


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.skip += 1
        if tag in {"p", "div", "br", "tr", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.skip = max(0, self.skip - 1)
        if tag in {"p", "div", "tr", "li"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def explicit_sections(
    value: Any, *, additional_headings: tuple[str, ...] = (),
) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, str):
        return ()
    text = value
    if re.search(r"</?(?:p|div|br|table|tr|li|span|style|script)\b", value, re.I):
        parser = _Text()
        parser.feed(value)
        text = "".join(parser.parts)
    pattern = _section_pattern(_HEADINGS + additional_headings) if additional_headings else _SECTION
    matches = [m for m in pattern.finditer(text) if _is_valid_inline_heading(text, m)]
    return tuple(
        (
            m.group("line_label") or m.group("bracket_label") or m.group("inline_label"),
            text[m.end():matches[i + 1].start() if i + 1 < len(matches) else None].strip(),
        )
        for i, m in enumerate(matches)
    )


def document_diagnoses(
    source_key: str, documents: Sequence[Mapping[str, Any]],
    diagnoses: Sequence[Mapping[str, Any]] = (),
) -> tuple[dict[str, Any], ...]:
    parent, labels = DIAGNOSIS_PARENTS[source_key]
    result = []
    for document in documents:
        document_id = str(document.get("document_id") or "").strip()
        if not document_id:
            raise ValueError("diagnosis_parent_identity_missing")
        bound = [r for r in diagnoses
                 if str(r.get("document_id") or "").strip() == document_id
                 and not is_homepage_diagnosis(r)
                 and str(r.get("diagnosis_type") or "").strip() in labels]
        if bound:
            for row in bound:
                result.append({**dict(row), "source_table": "diagnosis"})
            continue
        for label, text in explicit_sections(document.get("record_content")):
            if label not in labels or not text:
                continue
            positions = list(_NUMBERED.finditer(text))
            # 显式编号保存源序号；未编号分行/分号项保持无序，不造“第一诊断”。
            items = [(None, value.strip()) for value in re.split(r"[\r\n；;]+", text) if value.strip()]
            if positions and not text[:positions[0].start()].strip():
                items = [(m["number"], text[m.end():positions[i + 1].start()
                           if i + 1 < len(positions) else None].strip())
                         for i, m in enumerate(positions)]
            for number, name in items:
                if name:
                    result.append({
                        "document_id": document_id,
                        "diagnosis_type": "初步诊断" if label == "第一诊断" else label,
                        "diagnosis_name": name, "source_table": parent,
                        **({"diagnosis_no": number} if number is not None else {}),
                        "source_field": "record_content", "source_section": label,
                    })
    return tuple(result)


def matches_document_diagnoses(
    source_key: str, document: Mapping[str, Any], rows: Sequence[Mapping[str, Any]],
) -> bool:
    """只认可可从同一冻结正文的唯一诊断栏目逐行复算的投影。"""
    _, labels = DIAGNOSIS_PARENTS[source_key]
    if not rows or not str(document.get("document_id") or "").strip():
        return False
    if any(not isinstance(row, Mapping) for row in rows):
        return False
    found = [label for label, text in explicit_sections(document.get("record_content")) if label in labels and text]
    if len(found) != 1:
        return False
    expected = document_diagnoses(source_key, (document,))
    if len(rows) != len(expected):
        return False
    if tuple(rows) == expected:
        return True
    from .source_evidence_reader import canonical_source_evidence

    return sorted(
        (dict(row) for row in rows),
        key=canonical_source_evidence,
    ) == sorted(
        (dict(row) for row in expected),
        key=canonical_source_evidence,
    )


def homepage_diagnoses(diagnoses: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], ...]:
    """只接受源字段显式声明首页；通用出院诊断不冒充首页诊断。"""
    return tuple({**dict(row), "source_table": "diagnosis"} for row in diagnoses
                 if is_homepage_diagnosis(row))


def is_homepage_diagnosis(row: Mapping[str, Any]) -> bool:
    """仅识别明确来源，不把通用诊断或原文诊断猜成首页。"""
    return str(row.get("diagnosis_source") or "").strip() in {"病案首页", "首页", "mr"}


def enrich_discharge_document(row: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(row)
    if str(row.get("discharge_order") or "").strip() or row.get("discharge_medications") is not None:
        return result
    sections = [(label, value) for label, value in explicit_sections(row.get("record_content"))
                if label in {"出院医嘱", "出院带药", "出院用药"} and value]
    specific = [item for item in sections if item[0] in {"出院带药", "出院用药"}]
    sections = specific or sections
    if len(sections) == 1:
        result["discharge_order"] = sections[0][1]
        result["discharge_order_source"] = "record_content:" + sections[0][0]
    # 多个栏目不猜选、不合并，交还既有歧义路径。
    return result
