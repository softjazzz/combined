"""已同步文书的显式栏目适配，不写库、不推断临床事实或跨系统关联。"""

from __future__ import annotations

from functools import lru_cache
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


# 仅允许水平排版空白（半角空格、Tab、全角空格、HTML 不换行空格），禁止跨行拼接标题。
_HORIZ_SPACE_CHARS = " \t\u3000\u00a0"
_HORIZ_SPACE = r"[ \t\u3000\u00a0]"
_HORIZ_SPACE_RE = re.compile(rf"{_HORIZ_SPACE}+")
_INLINE_DELIMITERS = frozenset(f"{_HORIZ_SPACE_CHARS}\r\n。；;！？!?，,、：:.-—/）)]】")
_SENTENCE_BOUNDARY_CHARS = frozenset("\r\n。；;！？!?")
_OPENING_WRAPPER_CHARS = frozenset("“\"‘'「『（(")
_QUOTE_PAIRS = (("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』"))
_CLAUSE_PAREN_PAIRS = (("（", "）"), ("(", ")"))
_INLINE_NUMBERING = (
    rf"(?:(?:[一二三四五六七八九十]+|[1-9]\d?)[、.．]{_HORIZ_SPACE}*"
    rf"|[（(](?:[一二三四五六七八九十]+|[1-9]\d?)[)）]{_HORIZ_SPACE}*)"
)


def _compact_heading_key(label: str) -> str:
    """去除候选标题内部水平空白，得到标准栏目键；绝不作用于文书正文。"""
    return _HORIZ_SPACE_RE.sub("", label)


def _spaced_heading_regex(label: str) -> str:
    """为单个标准栏目生成允许字间水平空白的线性匹配子式（字符与空白互斥，无回溯膨胀）。"""
    compact = _compact_heading_key(label)
    return f"{_HORIZ_SPACE}*".join(re.escape(ch) for ch in compact)


@lru_cache(maxsize=64)
def _compiled_section_spec(
    headings: tuple[str, ...],
) -> tuple[re.Pattern[str], Mapping[str, str]]:
    canonical_by_compact: dict[str, str] = {}
    for heading in headings:
        compact = _compact_heading_key(heading)
        if compact and compact not in canonical_by_compact:
            canonical_by_compact[compact] = heading
    ordered = tuple(sorted(canonical_by_compact.values(), key=lambda item: len(_compact_heading_key(item)), reverse=True))
    labels = "|".join(_spaced_heading_regex(item) for item in ordered)
    # 三个候选分支仅负责定位候选标题与实际标题起点（*_token），不在此做归属放行：
    # 分支1：独立成行标题（行首可带中文/数字序号与方括号，冒号可选，或行尾独立成行）；
    # 分支2：显式方括号标题（【标题】/[标题]，允许括号内侧及字间水平空白）；
    # 分支3：行内显式冒号标题（兼容单行无换行文书、字间水平空白、标点分隔及“：:”连用冒号）。
    pattern = re.compile(
        rf"(?:^|[\n\r]){_HORIZ_SPACE}*(?P<line_token>(?:{_INLINE_NUMBERING})?"
        rf"[【\[]?(?P<line_label>{labels})[】\]]?{_HORIZ_SPACE}*(?:[:：]+|(?=[\r\n]|$))){_HORIZ_SPACE}*"
        rf"|(?P<bracket_token>(?:{_INLINE_NUMBERING})?[【\[]{_HORIZ_SPACE}*(?P<bracket_label>{labels}){_HORIZ_SPACE}*[】\]]{_HORIZ_SPACE}*[:：]*){_HORIZ_SPACE}*"
        rf"|(?P<inline_token>(?:{_INLINE_NUMBERING})?(?P<inline_label>{labels}){_HORIZ_SPACE}*[:：]+){_HORIZ_SPACE}*"
    )
    return pattern, canonical_by_compact


def _section_pattern(headings: tuple[str, ...]) -> re.Pattern[str]:
    return _compiled_section_spec(headings)[0]


def _heading_token_start(match: re.Match[str]) -> int:
    """统一确定候选标题本身的实际起始位置（跳过前置换行与缩进空白，保留编号与方括号）。"""
    for group_name in ("line_token", "bracket_token", "inline_token"):
        pos = match.start(group_name)
        if pos >= 0:
            return pos
    return match.start()


def _heading_label(
    match: re.Match[str],
    canonical_by_compact: Mapping[str, str] | None = None,
) -> str:
    raw = match.group("line_label") or match.group("bracket_label") or match.group("inline_label") or ""
    compact = _compact_heading_key(raw)
    if canonical_by_compact is not None:
        return canonical_by_compact.get(compact, compact)
    return compact


_QUOTE_CHARS = tuple(ch for pair in _QUOTE_PAIRS for ch in pair)
_PAREN_TOKEN_RE = re.compile(r"[（）()]")


def _closed_parenthesis_spans(text: str) -> tuple[tuple[int, int], ...]:
    """按中英文括号配对栈提取已显式闭合的括号区间（线性单遍扫描，合并嵌套重叠区间）。

    - 仅已配对闭合的括号（含跨句/跨行多栏目引用）形成跨句屏蔽区间；
    - 单个未闭合异常括号不入区间，改由句内局部保护处理，避免废弃整篇文书其余有效内容。
    """
    stacks: dict[str, list[int]] = {"（": [], "(": []}
    close_to_open = {"）": "（", ")": "("}
    raw_spans: list[tuple[int, int]] = []
    for match in _PAREN_TOKEN_RE.finditer(text):
        ch = match.group(0)
        if ch in stacks:
            stacks[ch].append(match.start())
        else:
            stack = stacks[close_to_open[ch]]
            if stack:
                raw_spans.append((stack.pop(), match.start()))
    if not raw_spans:
        return ()
    raw_spans.sort()
    merged: list[tuple[int, int]] = [raw_spans[0]]
    for start, end in raw_spans[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return tuple(merged)


def _in_closed_span(
    pos: int,
    spans: Sequence[tuple[int, int]],
    start_idx: int = 0,
) -> tuple[bool, int]:
    """判断 pos 是否严格位于已闭合区间内部（open < pos < close），不误伤 (1)标题/（一）标题。"""
    idx = start_idx
    count = len(spans)
    while idx < count and spans[idx][1] <= pos:
        idx += 1
    return (idx < count and spans[idx][0] < pos < spans[idx][1]), idx


def _inside_unclosed_quote(
    text: str,
    pos: int,
    *,
    last_quote_pos: Mapping[str, int] | None = None,
    ascii_quote_count: int | None = None,
) -> bool:
    """检查 pos 位置是否位于未闭合引号范围（含跨行引号），支持增量位置表避免长文回扫。"""
    for left, right in _QUOTE_PAIRS:
        if last_quote_pos is not None:
            last_open, last_close = last_quote_pos[left], last_quote_pos[right]
        else:
            last_open, last_close = text.rfind(left, 0, pos), text.rfind(right, 0, pos)
        if last_open >= 0 and last_open > last_close:
            return True
    count = text.count('"', 0, pos) if ascii_quote_count is None else ascii_quote_count
    return count % 2 == 1


def _inside_local_parenthesis(
    text: str,
    pos: int,
    *,
    clause_start: int | None = None,
) -> bool:
    """检查当前句内是否位于未闭合括号中（供孤立异常括号的局部保护，零拷贝定位句界）。"""
    if clause_start is None:
        clause_start = max((text.rfind(ch, 0, pos) for ch in _SENTENCE_BOUNDARY_CHARS), default=-1) + 1
    for left, right in _CLAUSE_PAREN_PAIRS:
        last_open = text.rfind(left, clause_start, pos)
        if last_open >= 0 and last_open > text.rfind(right, clause_start, pos):
            return True
    return False


def _rstrip_index(text: str, end: int, chars: str) -> int:
    """返回跳过 text[:end] 尾部 chars 后的结束索引，零拷贝。"""
    idx = end
    while idx > 0 and text[idx - 1] in chars:
        idx -= 1
    return idx


_DOCUMENT_ROOT_TITLES = frozenset(
    {
        "入院记录",
        "24小时内入出院记录",
        "首次病程记录",
        "首次病程",
        "病程记录",
        "日常病程记录",
        "上级医师查房记录",
        "出院记录",
        "出院小结",
        "抢救记录",
        "死亡记录",
        "死亡病例讨论记录",
        "手术记录",
        "术前小结",
        "术前讨论记录",
        "术后首次病程记录",
        "转入记录",
        "转出记录",
        "交班记录",
        "接班记录",
        "阶段小结",
        "会诊记录",
    }
)


def _is_document_root_title_prefix(text: str, before_colons_end: int) -> bool:
    """判断文首冒号前是否为本院标准文书根标题（如“入院记录：主诉：...”），绝不放行外院摘录/正文引述。"""
    prefix = text[:before_colons_end].strip(f"{_HORIZ_SPACE_CHARS}\r\n")
    if not prefix or "\n" in prefix or "\r" in prefix:
        return False
    compact = _compact_heading_key(prefix)
    return compact in _DOCUMENT_ROOT_TITLES


def _colon_preceded_by_valid_boundary(
    text: str,
    before_colons_end: int,
    token_start: int,
    prev_match: re.Match[str] | None,
) -> bool:
    """冒号紧邻候选标题前（允许冒号后水平空白/换行）时的外层嵌套归属校验。

    仅当冒号前为文首、文首标准文书根标题、句末标点或紧邻已生效的空壳标准栏目时才视为合法顶层栏目；
    若冒号前为外院摘录或任意未识别外层标签（无论后续标题是否带方括号、编号或换行），均判定为嵌套子标题并拒绝。
    """
    stripped_end = _rstrip_index(text, before_colons_end, f"{_HORIZ_SPACE_CHARS}\r\n")
    if stripped_end == 0:
        return True
    if _is_document_root_title_prefix(text, stripped_end):
        return True
    if text[stripped_end - 1] in _SENTENCE_BOUNDARY_CHARS:
        return True
    if prev_match is not None and not text[prev_match.end():token_start].strip(f":：{_HORIZ_SPACE_CHARS}\r\n"):
        return True
    return False


def _classify_heading_match(
    text: str,
    match: re.Match[str],
    prev_match: re.Match[str] | None,
    *,
    last_quote_pos: Mapping[str, int] | None = None,
    ascii_quote_count: int | None = None,
    clause_start: int | None = None,
    in_closed_paren: bool | None = None,
) -> str:
    """统一纯文书结构边界分类（零关键词黑名单），返回 valid / outer_colon_nested / rejected。

    固定顺序：确定标题起点 -> 统一检查引号/闭合括号与句内括号/外层冒号嵌套归属 -> 校验格式与前导结构边界。
    """
    token_start = _heading_token_start(match)

    # 1. 统一检查引号范围与括号范围（闭合括号支持跨句/跨行多栏目，孤立异常括号仅作用于当前句内）。
    if _inside_unclosed_quote(
        text, token_start, last_quote_pos=last_quote_pos, ascii_quote_count=ascii_quote_count,
    ):
        return "rejected"
    if in_closed_paren is None:
        in_closed_paren, _ = _in_closed_span(token_start, _closed_parenthesis_spans(text))
    if in_closed_paren or _inside_local_parenthesis(text, token_start, clause_start=clause_start):
        return "rejected"

    # 2. 统一检查开引号/开括号紧邻与外层冒号嵌套归属（穿透水平空白与换行，绝不因换行或方括号绕过）。
    stripped_end = _rstrip_index(text, token_start, f"{_HORIZ_SPACE_CHARS}\r\n")
    if stripped_end > 0 and text[stripped_end - 1] in _OPENING_WRAPPER_CHARS:
        return "rejected"
    if stripped_end > 0 and text[stripped_end - 1] in ":：":
        before_colons_end = _rstrip_index(text, stripped_end, f":：{_HORIZ_SPACE_CHARS}")
        if not _colon_preceded_by_valid_boundary(text, before_colons_end, token_start, prev_match):
            return "outer_colon_nested"

    # 3. 独立成行、位于文首或显式方括号标题均具备明确结构标记；普通行内冒号标题须有显式前导分隔符（防正文粘连）。
    if match.group("line_label") is not None or token_start == 0 or match.group("bracket_label") is not None:
        return "valid"
    return "valid" if text[token_start - 1] in _INLINE_DELIMITERS else "rejected"


def _is_valid_heading_match(
    text: str,
    match: re.Match[str],
    prev_match: re.Match[str] | None,
    *,
    last_quote_pos: Mapping[str, int] | None = None,
    ascii_quote_count: int | None = None,
    clause_start: int | None = None,
    in_closed_paren: bool | None = None,
) -> bool:
    return (
        _classify_heading_match(
            text,
            match,
            prev_match,
            last_quote_pos=last_quote_pos,
            ascii_quote_count=ascii_quote_count,
            clause_start=clause_start,
            in_closed_paren=in_closed_paren,
        )
        == "valid"
    )


_SECTION, _DEFAULT_CANONICAL_HEADINGS = _compiled_section_spec(_HEADINGS)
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
    if additional_headings:
        pattern, canonical_map = _compiled_section_spec(_HEADINGS + additional_headings)
    else:
        pattern, canonical_map = _SECTION, _DEFAULT_CANONICAL_HEADINGS
    matches: list[re.Match[str]] = []
    closed_paren_spans = _closed_parenthesis_spans(text)
    paren_span_idx = 0
    last_quote_pos = {ch: -1 for ch in _QUOTE_CHARS}
    last_sentence_end = -1
    ascii_quotes = 0
    cursor = 0
    in_outer_colon_nest = False
    nested_colon_last_end = -1
    for m in pattern.finditer(text):
        token_start = _heading_token_start(m)
        if token_start > cursor:
            ascii_quotes += text.count('"', cursor, token_start)
            for ch in _QUOTE_CHARS:
                idx = text.rfind(ch, cursor, token_start)
                if idx >= 0:
                    last_quote_pos[ch] = idx
            for ch in _SENTENCE_BOUNDARY_CHARS:
                idx = text.rfind(ch, cursor, token_start)
                if idx > last_sentence_end:
                    last_sentence_end = idx
            cursor = token_start
        in_closed_paren, paren_span_idx = _in_closed_span(
            token_start, closed_paren_spans, paren_span_idx,
        )
        if in_outer_colon_nest:
            gap = text[nested_colon_last_end:token_start]
            if "\n" in gap or "\r" in gap:
                in_outer_colon_nest = False
            else:
                nested_colon_last_end = m.end()
                continue
        status = _classify_heading_match(
            text,
            m,
            matches[-1] if matches else None,
            last_quote_pos=last_quote_pos,
            ascii_quote_count=ascii_quotes,
            clause_start=last_sentence_end + 1,
            in_closed_paren=in_closed_paren,
        )
        if status == "valid":
            matches.append(m)
        elif status == "outer_colon_nested":
            in_outer_colon_nest = True
            nested_colon_last_end = m.end()
    return tuple(
        (
            _heading_label(m, canonical_map),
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
