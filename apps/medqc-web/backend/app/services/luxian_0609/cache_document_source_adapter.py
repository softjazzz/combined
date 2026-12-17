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
    # 三个候选分支仅负责定位候选标题与实际标题起点（*_token），不在此做归属放行：
    # 分支1：独立成行标题（行首可带中文/数字序号与方括号，冒号可选，或行尾独立成行）；
    # 分支2：显式方括号标题（【标题】/[标题]）；
    # 分支3：行内显式冒号标题（兼容单行无换行文书、空格/全角空格/Tab/标点分隔及“：:”连用冒号）。
    return re.compile(
        rf"(?:^|[\n\r])[ \t\u3000]*(?P<line_token>(?:{_INLINE_NUMBERING})?"
        rf"[【\[]?(?P<line_label>{labels})[】\]]?[ \t\u3000]*(?:[:：]+|(?=[\r\n]|$)))[ \t\u3000]*"
        rf"|(?P<bracket_token>(?:{_INLINE_NUMBERING})?[【\[](?P<bracket_label>{labels})[】\]][ \t\u3000]*[:：]*)[ \t\u3000]*"
        rf"|(?P<inline_token>(?:{_INLINE_NUMBERING})?(?P<inline_label>{labels})[ \t\u3000]*[:：]+)[ \t\u3000]*"
    )


def _heading_token_start(match: re.Match[str]) -> int:
    """统一确定候选标题本身的实际起始位置（跳过前置换行与缩进空白，保留编号与方括号）。"""
    for group_name in ("line_token", "bracket_token", "inline_token"):
        pos = match.start(group_name)
        if pos >= 0:
            return pos
    return match.start()


def _heading_label(match: re.Match[str]) -> str:
    return match.group("line_label") or match.group("bracket_label") or match.group("inline_label") or ""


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


def _colon_preceded_by_valid_boundary(
    text: str,
    before_colons: str,
    token_start: int,
    prev_match: re.Match[str] | None,
) -> bool:
    """冒号紧邻候选标题前（允许冒号后空格/Tab/全角空格/换行）时的外层嵌套归属校验。

    仅当冒号前为文首、句末标点或紧邻已生效的空壳标准栏目时才视为合法顶层栏目；
    若冒号前为任意未识别外层标签（无论后续标题是否带方括号、编号或换行），均判定为嵌套子标题并拒绝。
    """
    stripped = before_colons.rstrip(" \t\u3000\r\n")
    if not stripped:
        return True
    if stripped[-1] in _SENTENCE_BOUNDARY_CHARS:
        return True
    if prev_match is not None and not text[prev_match.end():token_start].strip(":： \t\u3000\r\n"):
        return True
    return False


def _is_valid_heading_match(
    text: str,
    match: re.Match[str],
    prev_match: re.Match[str] | None,
) -> bool:
    """统一纯文书结构边界校验（零关键词黑名单），覆盖独立行、方括号、行内与编号全部候选格式。

    固定顺序：确定标题起点 -> 统一检查引号/括号/外层冒号嵌套归属 -> 校验格式与前导结构边界。
    """
    token_start = _heading_token_start(match)
    prefix = text[:token_start]

    # 1. 统一检查引用范围与句内括号范围（所有候选格式一视同仁）。
    if _inside_unclosed_quote(prefix):
        return False
    if _inside_local_parenthesis(prefix):
        return False

    # 2. 统一检查开引号/开括号紧邻与外层冒号嵌套归属（穿透空格、全角空格、Tab 与换行，绝不因换行或方括号绕过）。
    stripped_all = prefix.rstrip(" \t\u3000\r\n")
    if stripped_all and stripped_all[-1] in _OPENING_WRAPPER_CHARS:
        return False
    if stripped_all and stripped_all[-1] in ":：":
        before_colons = stripped_all.rstrip(":： \t\u3000")
        if not _colon_preceded_by_valid_boundary(text, before_colons, token_start, prev_match):
            return False

    # 3. 独立成行、位于文首或显式方括号标题均具备明确结构标记；普通行内冒号标题须有显式前导分隔符（防正文粘连）。
    if match.group("line_label") is not None or token_start == 0 or match.group("bracket_label") is not None:
        return True
    return text[token_start - 1] in _INLINE_DELIMITERS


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
    matches: list[re.Match[str]] = []
    for m in pattern.finditer(text):
        if _is_valid_heading_match(text, m, matches[-1] if matches else None):
            matches.append(m)
    return tuple(
        (
            _heading_label(m),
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
