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
_SENTENCE_BOUNDARY_CHARS = frozenset("\r\n。；;！？!?")
_OPENING_WRAPPER_CHARS = frozenset("“\"‘'「『（(")
_QUOTE_PAIRS = (("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』"))
_CLAUSE_PAREN_PAIRS = (("（", "）"), ("(", ")"))
_INLINE_NUMBERING = (
    r"(?:(?:[一二三四五六七八九十]+|[1-9]\d?)[、.．][ \t\u3000]*"
    r"|[（(](?:[一二三四五六七八九十]+|[1-9]\d?)[)）][ \t\u3000]*)"
)


def _section_pattern(headings: tuple[str, ...]) -> re.Pattern[str]:
    ordered = tuple(sorted(dict.fromkeys(headings), key=len, reverse=True))
    labels = "|".join(map(re.escape, ordered))
    # 分支1：独立成行标题（行首可带中文/数字序号与方括号，冒号可选，或行尾独立成行）；
    # 分支2：显式方括号标题（【标题】）；
    # 分支3：行内显式冒号标题（兼容单行无换行文书、空格/全角空格/Tab/标点分隔及“：:”连用冒号）。
    return re.compile(
        rf"(?:^|[\n\r])[ \t\u3000]*(?:{_INLINE_NUMBERING})?"
        rf"[【\[]?(?P<line_label>{labels})[】\]]?[ \t\u3000]*(?:[:：]+|(?=[\r\n]|$))[ \t\u3000]*"
        rf"|(?:{_INLINE_NUMBERING})?(?P<inline_bracket>[【\[])(?P<bracket_label>{labels})[】\]][ \t\u3000]*[:：]*[ \t\u3000]*"
        rf"|(?:{_INLINE_NUMBERING})?(?P<inline_label>{labels})[ \t\u3000]*[:：]+[ \t\u3000]*"
    )


def _inside_unclosed_quote(prefix: str) -> bool:
    """检查当前位置是否位于未闭合引号范围（含跨行引号），避免引用片段误升格为本次栏目。"""
    for left, right in _QUOTE_PAIRS:
        last_open = prefix.rfind(left)
        if last_open >= 0 and last_open > prefix.rfind(right):
            return True
    if prefix.count('"') % 2 == 1:
        return True
    return False


def _inside_local_parenthesis(prefix: str) -> bool:
    """检查当前句内是否位于未闭合括号中（按句末/换行重置，避免历史错配括号误杀后续栏目）。"""
    tail = re.split(r"[\r\n。；;！？!?]", prefix)[-1]
    for left, right in _CLAUSE_PAREN_PAIRS:
        last_open = tail.rfind(left)
        if last_open >= 0 and last_open > tail.rfind(right):
            return True
    return False


def _colon_preceded_by_valid_boundary(before_colons: str, headings: tuple[str, ...]) -> bool:
    """冒号紧邻行内标题前时，仅当冒号前为文首、句末标点或已识别的空壳标准标题才视为顶层栏目。

    若冒号前为任意未识别正文/外层标题（如“某外层标签：现病史：...”），则当前标题属于该外层标签值内部的嵌套子标题，
    绝不作为本次文书的顶层栏目提取。
    """
    stripped = before_colons.rstrip(" \t\u3000")
    if not stripped:
        return True
    if stripped[-1] in _SENTENCE_BOUNDARY_CHARS:
        return True
    # 兼容客户医院“入院诊断:初步诊断：...”及空主诉“主诉：  现病史：...”等已识别空壳标准标题紧邻下一标准标题。
    for heading in headings:
        if stripped.endswith(heading):
            head_start = len(stripped) - len(heading)
            if head_start == 0 or stripped[head_start - 1] in _INLINE_DELIMITERS or stripped[head_start - 1] in "【[":
                return True
    return False


def _is_valid_heading_match(text: str, match: re.Match[str], headings: tuple[str, ...]) -> bool:
    """纯文书结构边界校验（零关键词黑名单）：过滤引号内、括号内、无分隔粘连与外层非标准标题嵌套。"""
    start = match.start()
    prefix = text[:start]
    # 1. 引号范围（含跨行引号）内部一律不得提取为本次文书栏目，即使在引号内独立成行。
    if _inside_unclosed_quote(prefix):
        return False
    if match.group("line_label") is not None:
        return True
    if start == 0:
        return True
    if _inside_local_parenthesis(prefix):
        return False
    prev_char = text[start - 1]
    if prev_char in _OPENING_WRAPPER_CHARS:
        return False
    if match.group("inline_bracket") is not None:
        return True
    # 2. 行内冒号标题必须存在明确前导结构分隔符，拒绝紧贴普通中文正文粘连（如“结合现病史：”“完善辅助检查：”）。
    if prev_char not in _INLINE_DELIMITERS:
        return False
    # 3. 若紧邻前导非空字符为冒号，须确认该冒号并非外层非标准标题的值起始冒号（嵌套结构防误提）。
    stripped_prefix = prefix.rstrip(" \t\u3000")
    if stripped_prefix and stripped_prefix[-1] in ":：":
        before_colons = stripped_prefix.rstrip(":： \t\u3000")
        return _colon_preceded_by_valid_boundary(before_colons, headings)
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
    active_headings = _HEADINGS + additional_headings if additional_headings else _HEADINGS
    pattern = _section_pattern(active_headings) if additional_headings else _SECTION
    matches = [m for m in pattern.finditer(text) if _is_valid_heading_match(text, m, active_headings)]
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
