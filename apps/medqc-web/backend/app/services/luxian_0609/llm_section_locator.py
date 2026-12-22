"""受控 LLM 原文栏目定位兜底模块（仅在结构化字段为空且确定性栏目解析不可靠时触发）。

严格职责边界：
- LLM 只负责阅读单篇正式授权的冻结文书，判断目标栏目是否存在并摘录完整原文片段及标题/边界锚点；
- 程序严格核验：原文逐字一致（支持脱敏占位符精确回映原切片并反验脱敏等价）、出现位置唯一、
  目标栏目归属一致（拒绝错栏）、不跨越相邻栏目边界、不截取不完整片段、不位于引号/括号/外院病历摘录嵌套内、
  不跨文书拼接、不接受改写或概括；
- 优先采用当前任务/冻结会话内受控复用（ContextVar，会话退出即自动释放，不无期限保留原始病历片段）；
  独立无会话调用严格按患者/住院身份、快照哈希、文书 ID、原文指纹、栏目、规则范围、模型与 Prompt 版本隔离；
- 仅在可修复的 JSON 语法或空回复故障时最多额外修复重试 1 次（总计最多 2 次调用）。
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import logging
import re
import threading
from time import perf_counter
from typing import Any, Iterator, Mapping, Sequence

from .cache_document_source_adapter import (
    _HEADINGS as _ADAPTER_HEADINGS,
    _classify_heading_match,
    _closed_parenthesis_spans,
    _compact_heading_key,
    _compiled_section_spec,
    _heading_label,
    _heading_token_start,
    _in_closed_span,
    _inside_local_parenthesis,
    _inside_unclosed_quote,
)
from .llm_prompt_privacy import (
    luxian_0609_llm_call_failure_reason,
    redact_luxian_0609_patient_privacy,
)
from .structured_output import structured_output_kwargs, supports_strict_json_schema

logger = logging.getLogger(__name__)

LOCATOR_PROMPT_VERSION = "lx0609_section_locator_v2"
SUPPORTED_LOCATOR_SECTION_LABELS = frozenset(
    {"现病史", "病例特点", "主诉", "初步诊断", "鉴别诊断"}
)
_LOCATOR_STATUSES = frozenset({"found", "missing", "ambiguous", "unknown"})
_MAX_DOCUMENT_CHARS = 16000
_MAX_COMPLETION_TOKENS = 1800
_MAX_SNAPSHOT_CACHE_ENTRIES = 128
_REDACTION_TOKEN_RE = re.compile(r"\[[^\]]{1,24}已脱敏\]")
_FOREIGN_EXCERPT_PREFIX_RE = re.compile(
    r"(?:外院病历摘录|外院病历|外院记录|引述外院|既往参考|引用外院|摘录外院|外院出院记录)"
    r"[^\r\n]{0,20}[:：]\s*$"
)
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*([\s\S]*?)\s*```$", re.IGNORECASE)
_BOUNDARY_HEADINGS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *_ADAPTER_HEADINGS,
            "个人史",
            "婚姻史",
            "婚育史",
            "婚姻及生育史",
            "月经史",
            "生育史",
            "月经生育史",
            "家族史",
            "过敏史",
            "专科检查",
            "专科情况",
            "神经系统检查",
            "院内辅助检查",
            "院外辅助检查",
            "住院医生签名",
            "住院医师签名",
        )
    )
)
_FIRST_COURSE_SIBLING_BOUNDARIES: tuple[str, ...] = (
    "主诉",
    "病例特点",
    "拟诊讨论",
    "初步诊断",
    "入院诊断",
    "中医诊断",
    "西医诊断",
    "诊断依据",
    "鉴别诊断",
    "诊疗计划",
    "医师签名",
    "住院医生签名",
    "住院医师签名",
)
_HEADING_DECORATION_PREFIX_RE = re.compile(
    r"^(?:[（(]?(?:[一二三四五六七八九十]+|\d{1,2})[）)、.．]\s*)*[【\[]*"
)
_HEADING_DECORATION_SUFFIX_RE = re.compile(r"[】\]]*[:：\s]*$")
_STRUCTURAL_HEADING_SHAPE_RE = re.compile(
    r"^(?:[（(]?(?:[一二三四五六七八九十]+|\d{1,2})[）)、.．]\s*)?"
    r"(?:[【\[][^\r\n【\[\]】]{1,18}[】\]][:：]?|[^\r\n。！？；;，,]{1,18}[:：]+)$"
)
# 目标栏目合理别名映射仅覆盖院方既有标准等价标题（避免无边界扩充关键词清单）
_EQUIVALENT_TARGET_LABELS: Mapping[str, frozenset[str]] = {
    "现病史": frozenset({"现病史"}),
    "病例特点": frozenset({"病例特点", "本病例特点", "患者病例特点"}),
    "主诉": frozenset({"主诉"}),
    "初步诊断": frozenset({"初步诊断", "入院诊断", "第一诊断"}),
    "鉴别诊断": frozenset({"鉴别诊断"}),
}

_CACHE_LOCK = threading.Lock()
_SECTION_CACHE: "OrderedDict[tuple[str, ...], SectionLocateResult]" = OrderedDict()
_SESSION_CACHE: ContextVar[dict[tuple[str, ...], "SectionLocateResult"] | None] = ContextVar(
    "lx0609_section_locator_session_cache", default=None
)
_SESSION_CACHE_ENABLED: ContextVar[bool] = ContextVar(
    "lx0609_section_locator_cache_enabled", default=True
)
_METRICS_SINK: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "lx0609_section_locator_metrics_sink", default=None
)


@dataclass(frozen=True)
class SectionLocateResult:
    status: str  # "found" | "missing" | "ambiguous" | "unknown" | "verification_failed" | "technical_error"
    section_text: str = ""
    start: int | None = None
    end: int | None = None
    reason_code: str = ""
    heading_text: str = ""
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    from_cache: bool = False
    retry_triggered: bool = False


@dataclass(frozen=True)
class _TopLevelHeading:
    label: str
    token_start: int
    body_start: int
    raw_token: str


@contextmanager
def section_locator_session(*, enabled: bool = True) -> Iterator[dict[tuple[str, ...], SectionLocateResult]]:
    """当前任务/冻结会话内的受控栏目复用作用域，退出时自动释放全部原文切片。

    若外层已显式禁用缓存（例如独立验收 use_execution_cache=False），内层自动继承禁用态。
    """
    effective_enabled = bool(enabled and _SESSION_CACHE_ENABLED.get())
    existing = _SESSION_CACHE.get()
    if effective_enabled and existing is not None:
        yield existing
        return
    store: dict[tuple[str, ...], SectionLocateResult] = {}
    tok_store = _SESSION_CACHE.set(store if effective_enabled else None)
    tok_enabled = _SESSION_CACHE_ENABLED.set(effective_enabled)
    try:
        yield store
    finally:
        store.clear()
        _SESSION_CACHE.reset(tok_store)
        _SESSION_CACHE_ENABLED.reset(tok_enabled)


@contextmanager
def collect_section_locator_metrics() -> Iterator[list[dict[str, Any]]]:
    """在评测/回归上下文中收集脱敏栏目定位指标（零原文、零患者身份）。"""
    sink: list[dict[str, Any]] = []
    token = _METRICS_SINK.set(sink)
    try:
        yield sink
    finally:
        _METRICS_SINK.reset(token)


def clear_section_locator_cache() -> None:
    """清空进程内兜底栏目定位复用表（仅供测试隔离使用）。"""
    with _CACHE_LOCK:
        _SECTION_CACHE.clear()


def _model_identity_key(llm_client: Any, explicit_model_key: str = "") -> str:
    if explicit_model_key:
        return explicit_model_key
    for attr in ("model", "model_name", "_model", "deployment"):
        val = getattr(llm_client, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return type(llm_client).__name__


def _record_metric(
    *,
    source_key: str,
    section_label: str,
    result: SectionLocateResult,
) -> None:
    sink = _METRICS_SINK.get()
    if sink is None:
        return
    sink.append(
        {
            "source_key": source_key,
            "section_label": section_label,
            "status": result.status,
            "reason_code": result.reason_code,
            "llm_call_count": result.llm_call_count,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.total_tokens,
            "api_time": round(result.api_time, 4),
            "from_cache": result.from_cache,
            "retry_triggered": result.retry_triggered,
        }
    )


def _extract_response_content(response: Any) -> tuple[str, str, tuple[int, int, int]]:
    """统一读取 LLM 响应文本、finish_reason 与 token 用量。"""
    if not isinstance(response, Mapping):
        return "", "unknown", (0, 0, 0)
    finish_reason = "unknown"
    content = ""
    choices = response.get("choices")
    if isinstance(choices, Sequence) and choices and isinstance(choices[0], Mapping):
        choice = choices[0]
        finish_reason = str(choice.get("finish_reason") or "unknown").strip().lower()
        msg = choice.get("message")
        if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
            content = msg["content"]
    elif isinstance(response.get("content"), str):
        content = response["content"]
        finish_reason = str(response.get("finish_reason") or "stop").strip().lower()
    elif isinstance(response.get("content"), Mapping):
        content = json.dumps(response["content"], ensure_ascii=False)
        finish_reason = str(response.get("finish_reason") or "stop").strip().lower()

    usage = response.get("usage") if isinstance(response.get("usage"), Mapping) else {}
    pt = int(usage.get("prompt_tokens") or 0) if isinstance(usage.get("prompt_tokens"), int) else 0
    ct = int(usage.get("completion_tokens") or 0) if isinstance(usage.get("completion_tokens"), int) else 0
    tt = int(usage.get("total_tokens") or 0) if isinstance(usage.get("total_tokens"), int) else (pt + ct)
    return content, finish_reason, (max(pt, 0), max(ct, 0), max(tt, pt + ct))


def _parse_json_object(raw_content: str) -> tuple[dict[str, Any] | None, str]:
    text = (raw_content or "").strip()
    if not text:
        return None, "empty_response"
    fenced = _JSON_FENCE_RE.match(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return None, "json_decode_error"
        else:
            return None, "json_decode_error"
    if not isinstance(parsed, dict):
        return None, "schema_mismatch"
    return parsed, ""


def _find_exact_occurrences(haystack: str, needle: str) -> list[tuple[int, int]]:
    """查找 needle 在 haystack 中的全部精确非空出现区间（含重叠检测）。"""
    if not needle:
        return []
    hits: list[tuple[int, int]] = []
    pos = 0
    while True:
        idx = haystack.find(needle, pos)
        if idx < 0:
            break
        hits.append((idx, idx + len(needle)))
        pos = idx + 1
    return hits


def _scan_top_level_headings(
    text: str,
    *,
    boundary_headings: tuple[str, ...] = _BOUNDARY_HEADINGS,
) -> tuple[_TopLevelHeading, ...]:
    """复用既有纯结构边界分类器扫描顶层有效已知栏目标题（跳过引号/括号/外层冒号嵌套）。"""
    if not text:
        return ()
    pattern, canonical_by_compact = _compiled_section_spec(boundary_headings)
    closed_parens = _closed_parenthesis_spans(text)
    paren_idx = 0
    prev_match: re.Match[str] | None = None
    headings: list[_TopLevelHeading] = []
    for match in pattern.finditer(text):
        token_start = _heading_token_start(match)
        in_closed, paren_idx = _in_closed_span(token_start, closed_parens, paren_idx)
        cls = _classify_heading_match(
            text,
            match,
            prev_match,
            in_closed_paren=in_closed,
        )
        if cls != "valid":
            continue
        label = _heading_label(match, canonical_by_compact)
        headings.append(
            _TopLevelHeading(
                label=label,
                token_start=token_start,
                body_start=match.end(),
                raw_token=text[token_start : match.end()],
            )
        )
        prev_match = match
    return tuple(headings)


def _normalize_heading_name(raw_heading: str) -> str:
    compact = _compact_heading_key(str(raw_heading or "").strip())
    compact = _HEADING_DECORATION_PREFIX_RE.sub("", compact)
    compact = _HEADING_DECORATION_SUFFIX_RE.sub("", compact)
    return compact


def _heading_belongs_to_target(raw_heading: str, target_label: str) -> str:
    """判定标题原文与目标栏目的归属关系：'match' | 'conflict_other_section' | 'non_standard'。"""
    normalized = _normalize_heading_name(raw_heading)
    if not normalized:
        return "non_standard"
    allowed = _EQUIVALENT_TARGET_LABELS.get(target_label, frozenset({target_label}))
    if normalized in allowed:
        return "match"
    # 检查是否明确属于另一标准栏目（拒绝错栏）
    known_other = {_compact_heading_key(h) for h in _BOUNDARY_HEADINGS} - allowed
    if normalized in known_other:
        return "conflict_other_section"
    return "non_standard"


def _remap_redacted_span_to_original(
    original: str,
    redacted: str,
    redacted_quote: str,
    *,
    redacted_heading: str = "",
) -> tuple[str, int, int, int | None] | tuple[None, None, str, None]:
    """将脱敏正文中的逐字片段精确回映到原始冻结正文；支持标题+正文联合唯一消歧并反验脱敏一致性。

    返回 (mapped_text, start, end, heading_start_or_None) 或 (None, None, err_code, None)。
    """
    quote = redacted_quote.strip()
    if not quote:
        return None, None, "empty_quote", None

    heading = redacted_heading.strip()
    redacted_hits = _find_exact_occurrences(redacted, quote)
    if not redacted_hits:
        return None, None, "quote_not_in_source", None

    chosen_r_span: tuple[int, int] | None = None
    chosen_r_heading_start: int | None = None

    if len(redacted_hits) == 1:
        chosen_r_span = redacted_hits[0]
        if heading:
            h_hits = [
                (hs, he)
                for hs, he in _find_exact_occurrences(redacted, heading)
                if he <= chosen_r_span[0] and not redacted[he : chosen_r_span[0]].strip()
            ]
            if not h_hits:
                return None, None, "heading_not_adjacent_to_section", None
            chosen_r_heading_start = h_hits[-1][0]
    else:
        # 相同正文出现在多个栏目时，必须依赖唯一紧邻的栏目标题原文消歧，否则拒绝。
        if not heading:
            return None, None, "ambiguous_multiple_matches", None
        anchored: list[tuple[tuple[int, int], int]] = []
        h_hits = _find_exact_occurrences(redacted, heading)
        for rs, re_ in redacted_hits:
            matched_h = [hs for hs, he in h_hits if he <= rs and not redacted[he:rs].strip()]
            if matched_h:
                anchored.append(((rs, re_), matched_h[-1]))
        if len(anchored) != 1:
            return None, None, "ambiguous_multiple_matches" if len(anchored) > 1 else "heading_not_adjacent_to_section", None
        chosen_r_span, chosen_r_heading_start = anchored[0]

    r_start, r_end = chosen_r_span
    if original == redacted:
        return original[r_start:r_end], r_start, r_end, chosen_r_heading_start

    # 原文与脱敏文不同时：连同标题锚点（若有）构造原文候选，并强制校验脱敏回映等价性，
    # 防止因脱敏占位符导致切片错误落到原文其他位置。
    def _build_token_regex(piece: str) -> str:
        if not _REDACTION_TOKEN_RE.search(piece):
            return re.escape(piece)
        parts = _REDACTION_TOKEN_RE.split(piece)
        return r"[^\r\n]{1,64}?".join(re.escape(part) for part in parts)

    if chosen_r_heading_start is not None:
        prefix_slice = redacted[chosen_r_heading_start:r_start]
        combined_re = re.compile(
            f"(?P<h>{_build_token_regex(prefix_slice)})(?P<body>{_build_token_regex(quote)})"
        )
        matches = list(combined_re.finditer(original))
        valid_matches = [
            m
            for m in matches
            if redact_luxian_0609_patient_privacy(m.group("body")).strip() == quote
        ]
        if len(valid_matches) != 1:
            return (
                None,
                None,
                "ambiguous_multiple_matches" if len(valid_matches) > 1 else "redaction_remap_failed",
                None,
            )
        m = valid_matches[0]
        return original[m.start("body") : m.end("body")], m.start("body"), m.end("body"), m.start("h")

    body_re = re.compile(_build_token_regex(quote))
    matches = list(body_re.finditer(original))
    valid_matches = [
        m
        for m in matches
        if redact_luxian_0609_patient_privacy(original[m.start() : m.end()]).strip() == quote
    ]
    if len(valid_matches) != 1:
        return (
            None,
            None,
            "ambiguous_multiple_matches" if len(valid_matches) > 1 else "redaction_remap_failed",
            None,
        )
    m = valid_matches[0]
    return original[m.start() : m.end()], m.start(), m.end(), None


def _span_is_inside_nested_quotation(text: str, pos: int) -> bool:
    """拒绝位于引号、括号或外院病历摘录冒号嵌套内部的引用片段。"""
    if _inside_unclosed_quote(text, pos):
        return True
    closed_parens = _closed_parenthesis_spans(text)
    in_closed, _ = _in_closed_span(pos, closed_parens)
    if in_closed or _inside_local_parenthesis(text, pos):
        return True
    line_start = max(text.rfind("\n", 0, pos), text.rfind("\r", 0, pos)) + 1
    prefix_window = text[max(line_start, pos - 80) : pos]
    stripped_heading = re.sub(
        r"(?:本\s*)?(?:主\s*诉|现\s*病\s*史|病\s*例\s*特\s*点|初\s*步\s*诊\s*断|入\s*院\s*诊\s*断|鉴\s*别\s*诊\s*断)\s*[:：]*\s*$",
        "",
        prefix_window,
    )
    if _FOREIGN_EXCERPT_PREFIX_RE.search(stripped_heading):
        return True
    return False


def _verify_section_attribution_and_boundaries(
    *,
    body: str,
    section_label: str,
    start: int,
    end: int,
    heading_text: str,
    heading_start: int | None,
    next_heading_text: str,
) -> tuple[bool, str, str]:
    """确定性栏目归属与边界完整性核验。

    返回 (ok, reason_code, verified_heading_text)。
    """
    # 首次病程“病例特点”依 WS/T 500.37—2016 内部天然包含“4.体格检查：”“5.院内辅助检查：”等编号子项，
    # 其顶层同级分节边界为拟诊讨论/初步诊断/诊断依据/鉴别诊断/诊疗计划/签名；其余栏目沿用全量边界集。
    boundary_set = (
        _FIRST_COURSE_SIBLING_BOUNDARIES
        if section_label == "病例特点"
        else _BOUNDARY_HEADINGS
    )
    headings = _scan_top_level_headings(body, boundary_headings=boundary_set)
    allowed_labels = _EQUIVALENT_TARGET_LABELS.get(section_label, frozenset({section_label}))

    # 1. 同文书若存在多个同目标顶层标准栏目标题，视为重复歧义，拒绝猜选。
    target_headings = [h for h in headings if h.label in allowed_labels]
    if len(target_headings) > 1:
        return False, "ambiguous_duplicate_section", ""

    # 2. 不允许跨越任何顶层已知栏目边界（切入下一栏目或跨两栏拼接）。
    inner_headings = [h for h in headings if start < h.token_start < end]
    if inner_headings:
        return False, "crosses_section_boundary", ""

    # 找到紧邻 start 之前的顶层已知标题与紧邻 end 之后的顶层已知标题。
    prev_h = next((h for h in reversed(headings) if h.token_start < start), None)
    next_h = next((h for h in headings if h.token_start >= end), None)

    verified_heading = ""
    effective_heading_start = start

    if heading_text.strip():
        h_clean = heading_text.strip()
        if heading_start is None:
            return False, "heading_not_adjacent_to_section", ""
        if _span_is_inside_nested_quotation(body, heading_start):
            return False, "nested_quotation_rejected", ""
        rel = _heading_belongs_to_target(h_clean, section_label)
        if rel == "conflict_other_section":
            return False, "wrong_section_attribution", ""
        if rel == "non_standard":
            # 非标准标题必须具备显式标题结构（冒号或方括号），且其前紧邻不得刚被另一已知标准标题引导同一段落。
            if not _STRUCTURAL_HEADING_SHAPE_RE.match(h_clean):
                return False, "invalid_section_heading_evidence", ""
            # 若紧邻的顶层标准标题与本段之间不存在其他明确标题，而它属于另一栏目且 heading_start == prev_h.token_start，拒绝错栏。
            if prev_h is not None and prev_h.token_start == heading_start and prev_h.label not in allowed_labels:
                return False, "wrong_section_attribution", ""
        verified_heading = h_clean
        effective_heading_start = heading_start
    else:
        # 模型未返回 heading_text 时：严禁仅凭任意子串放行，必须由原文紧邻顶层目标标题直接证实归属与前缀完整。
        if prev_h is None:
            return False, "missing_section_heading_evidence", ""
        if prev_h.label not in allowed_labels:
            return False, "wrong_section_attribution", ""
        if body[prev_h.body_start : start].strip():
            return False, "incomplete_section_prefix", ""
        verified_heading = prev_h.raw_token.strip()
        effective_heading_start = prev_h.token_start

    # 3. 核验标题与正文均不处于引号、括号或外院摘录嵌套内。
    if _span_is_inside_nested_quotation(body, effective_heading_start) or _span_is_inside_nested_quotation(body, start):
        return False, "nested_quotation_rejected", ""

    # 4. 核验前置前缀完整：若紧邻标准目标标题在正文之前且未提供独立子标题，禁止跳过段首正文。
    if prev_h is not None and prev_h.label in allowed_labels and effective_heading_start == prev_h.token_start:
        if body[prev_h.body_start : start].strip():
            return False, "incomplete_section_prefix", ""

    # 5. 核验尾部边界完整：禁止只截取栏目中间片段冒充完整栏目（仅忽略紧邻下一顶层标题前的纯空白与末尾句读）。
    upper_bound = next_h.token_start if next_h is not None else len(body)
    trailing = body[end:upper_bound].strip()
    trailing_substantive = trailing.strip(" \t\r\n\u3000。；;，,、:：")
    if trailing_substantive:
        next_clean = next_heading_text.strip()
        is_explicit_next_heading = bool(
            next_clean
            and trailing.startswith(next_clean)
            and _STRUCTURAL_HEADING_SHAPE_RE.match(next_clean)
        )
        # 兼容无冒号空格分隔的栏目标题（如“...收入院。 拟诊讨论 考虑肺炎。”）：
        # 要求正文已以句末标点结束、其后有空白分隔、且下一标题为2–12字无句读短标题并紧跟空白/换行。
        after_next = trailing[len(next_clean) :] if (next_clean and trailing.startswith(next_clean)) else ""
        is_spaced_next_heading = bool(
            next_clean
            and trailing.startswith(next_clean)
            and 2 <= len(next_clean) <= 12
            and not re.search(r"[，,。；;！？!?：:\s]", next_clean)
            and bool(body[end:upper_bound])
            and body[end:upper_bound][0].isspace()
            and bool(body[:end].rstrip())
            and body[:end].rstrip()[-1] in "。；;！？!?"
            and (not after_next or after_next[0].isspace())
        )
        if not (is_explicit_next_heading or is_spaced_next_heading):
            return False, "incomplete_section_suffix", ""

    return True, "llm_section_verified", verified_heading


def _section_locator_prompt(
    *,
    source_key: str,
    section_label: str,
    redacted_body: str,
    repair_mode: bool = False,
) -> str:
    source_label_map = {
        "admission_record": "入院记录",
        "first_course_record": "首次病程记录",
        "discharge_record": "出院记录",
    }
    doc_name = source_label_map.get(source_key, source_key)
    repair_note = (
        "\n【格式修复要求】上一轮输出未能按合法 JSON 解析，本次必须严格仅输出单个 JSON 对象，不得包含任何解释或多余文字。"
        if repair_mode
        else ""
    )
    return (
        f"你正在协助定位本院{doc_name}原文中的「{section_label}」栏目正文。\n"
        "严格要求：\n"
        "1. 只阅读下方提供的单篇文书原文，严禁虚构、改写、纠错、总结或补充任何原文中没有的字词。\n"
        f"2. 判断本篇文书本身是否包含正式的「{section_label}」栏目（兼容无换行单行文本、内部空格、非标准等价标题如“本病例特点：”及模板前缀）。\n"
        + (
            "   注意：首次病程「病例特点」内部常包含“4.体格检查：”“5.院内辅助检查：”“院外辅助检查：”等编号子项，这些均属于病例特点正文，须完整保留直至“拟诊讨论/初步诊断/诊断依据/鉴别诊断/诊疗计划”等下一顶层栏目之前。\n"
            if section_label == "病例特点"
            else ""
        )
        + "3. 严禁错栏：绝不能把“既往史”“诊断依据”“体格检查”“主诉”等其他栏目的正文当作目标栏目返回。\n"
        "4. 严禁把“外院病历摘录”、引号/括号内引述、既往病历引用或正文普通提及当作本院正式栏目。\n"
        "5. 若存在唯一明确的本院正式栏目，status 填 \"found\"：\n"
        "   - heading_text：紧邻该栏目正文之前的【原始栏目标题及分隔符逐字原样】（如“现病史：”“本病例特点：”“主  诉：”）；\n"
        "   - section_text：该栏目下的【完整原始正文逐字原样】（不含栏目标题本身，须从栏目开头完整到下一栏目之前，不得只截中间片段，也不得跨入下一栏目）；\n"
        "   - next_heading_text：紧接在该栏目正文之后的【下一个栏目标题逐字原样】（如“既往史：”“体格检查：”；若已到文末则填空字符串）。\n"
        "6. 若文书中不存在该栏目或标题缺失/边界不清，status 填 \"missing\" 或 \"ambiguous\" 或 \"unknown\"，其余字段填空字符串。\n"
        "严格输出 JSON 对象："
        '{"status":"found|missing|ambiguous|unknown","heading_text":"原始栏目标题或空","section_text":"原文完整正文或空","next_heading_text":"下一栏目标题或空"}'
        f"{repair_note}\n\n"
        f"【{doc_name}原文开始】\n{redacted_body}\n【{doc_name}原文结束】"
    )


def _section_locator_response_format() -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": LOCATOR_PROMPT_VERSION,
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["status", "heading_text", "section_text", "next_heading_text"],
                "properties": {
                    "status": {"type": "string", "enum": sorted(_LOCATOR_STATUSES)},
                    "heading_text": {"type": "string"},
                    "section_text": {"type": "string"},
                    "next_heading_text": {"type": "string"},
                },
            },
        },
    }


async def locate_document_section_via_llm(
    *,
    snapshot_hash: str,
    source_key: str,
    document_id: str,
    record_content: str,
    section_label: str,
    llm_client: Any,
    allowed_scope_tag: str = "default",
    case_identity: str = "",
    model_key: str = "",
    use_cache: bool = True,
) -> SectionLocateResult:
    """受控调用项目现有 LLM 定位单篇授权文书中的目标栏目，并执行严格原文与归属边界核验。"""
    if section_label not in SUPPORTED_LOCATOR_SECTION_LABELS:
        res = SectionLocateResult(status="unknown", reason_code="unsupported_section_label")
        _record_metric(source_key=source_key, section_label=section_label, result=res)
        return res
    if llm_client is None:
        res = SectionLocateResult(status="unknown", reason_code="llm_client_unavailable")
        _record_metric(source_key=source_key, section_label=section_label, result=res)
        return res
    body = str(record_content or "")
    if not body.strip():
        res = SectionLocateResult(status="missing", reason_code="empty_record_content")
        _record_metric(source_key=source_key, section_label=section_label, result=res)
        return res
    if len(body) > _MAX_DOCUMENT_CHARS:
        res = SectionLocateResult(status="unknown", reason_code="source_too_long")
        _record_metric(source_key=source_key, section_label=section_label, result=res)
        return res

    content_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()[:24]
    resolved_model_key = _model_identity_key(llm_client, model_key)
    cache_key = (
        str(case_identity or ""),
        str(snapshot_hash or ""),
        str(source_key or ""),
        str(document_id or ""),
        content_sha256,
        section_label,
        str(allowed_scope_tag or "default"),
        resolved_model_key,
        LOCATOR_PROMPT_VERSION,
    )
    cache_allowed = bool(use_cache and _SESSION_CACHE_ENABLED.get() and snapshot_hash and document_id)
    session_store = _SESSION_CACHE.get()

    if cache_allowed:
        cached: SectionLocateResult | None = None
        if session_store is not None:
            cached = session_store.get(cache_key)
        else:
            with _CACHE_LOCK:
                cached = _SECTION_CACHE.get(cache_key)
                if cached is not None:
                    _SECTION_CACHE.move_to_end(cache_key)
        if cached is not None:
            reused = SectionLocateResult(
                status=cached.status,
                section_text=cached.section_text,
                start=cached.start,
                end=cached.end,
                reason_code=cached.reason_code,
                heading_text=cached.heading_text,
                llm_call_count=0,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                api_time=0.0,
                from_cache=True,
                retry_triggered=False,
            )
            _record_metric(source_key=source_key, section_label=section_label, result=reused)
            return reused

    redacted_body = redact_luxian_0609_patient_privacy(body)
    options = structured_output_kwargs(llm_client)
    if supports_strict_json_schema(llm_client):
        options["response_format"] = _section_locator_response_format()

    total_calls = 0
    total_pt = 0
    total_ct = 0
    total_tt = 0
    total_time = 0.0
    retry_triggered = False
    parsed: dict[str, Any] | None = None
    last_error_code = ""

    for attempt in range(2):
        if attempt == 1:
            retry_triggered = True
        prompt = _section_locator_prompt(
            source_key=source_key,
            section_label=section_label,
            redacted_body=redacted_body,
            repair_mode=(attempt == 1),
        )
        t0 = perf_counter()
        total_calls += 1
        try:
            response = await llm_client.generate(
                prompt,
                max_completion_tokens=_MAX_COMPLETION_TOKENS,
                allow_length_retry=False,
                **options,
            )
        except Exception as exc:
            total_time += perf_counter() - t0
            safe_reason = luxian_0609_llm_call_failure_reason(exc) or "model_call_failed"
            logger.warning(
                "LX0609 section_locator_call_failed source=%s label=%s reason=%s error_type=%s",
                source_key,
                section_label,
                safe_reason,
                type(exc).__name__,
            )
            res = SectionLocateResult(
                status="technical_error",
                reason_code=safe_reason,
                llm_call_count=total_calls,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                total_tokens=total_tt,
                api_time=total_time,
                retry_triggered=retry_triggered,
            )
            _record_metric(source_key=source_key, section_label=section_label, result=res)
            return res

        total_time += perf_counter() - t0
        content, finish_reason, (pt, ct, tt) = _extract_response_content(response)
        total_pt += pt
        total_ct += ct
        total_tt += tt

        if finish_reason == "length":
            last_error_code = "output_truncated"
            break

        parsed, err_code = _parse_json_object(content)
        if parsed is not None:
            last_error_code = ""
            break
        last_error_code = err_code
        if err_code not in {"empty_response", "json_decode_error", "schema_mismatch"}:
            break

    if parsed is None:
        res = SectionLocateResult(
            status="verification_failed",
            reason_code=last_error_code or "json_decode_error",
            llm_call_count=total_calls,
            prompt_tokens=total_pt,
            completion_tokens=total_ct,
            total_tokens=total_tt,
            api_time=total_time,
            retry_triggered=retry_triggered,
        )
        _record_metric(source_key=source_key, section_label=section_label, result=res)
        return res

    status = str(parsed.get("status") or "").strip().lower()
    raw_section = parsed.get("section_text")
    raw_heading = parsed.get("heading_text", "")
    raw_next_heading = parsed.get("next_heading_text", "")
    if (
        status not in _LOCATOR_STATUSES
        or not isinstance(raw_section, str)
        or not isinstance(raw_heading, str)
        or not isinstance(raw_next_heading, str)
    ):
        res = SectionLocateResult(
            status="verification_failed",
            reason_code="schema_mismatch",
            llm_call_count=total_calls,
            prompt_tokens=total_pt,
            completion_tokens=total_ct,
            total_tokens=total_tt,
            api_time=total_time,
            retry_triggered=retry_triggered,
        )
        _record_metric(source_key=source_key, section_label=section_label, result=res)
        return res

    if status != "found":
        res = SectionLocateResult(
            status=status,
            reason_code=f"llm_section_{status}",
            llm_call_count=total_calls,
            prompt_tokens=total_pt,
            completion_tokens=total_ct,
            total_tokens=total_tt,
            api_time=total_time,
            retry_triggered=retry_triggered,
        )
    else:
        mapped_text, start, end_or_err, heading_start = _remap_redacted_span_to_original(
            body,
            redacted_body,
            raw_section,
            redacted_heading=raw_heading,
        )
        if mapped_text is None or start is None or not isinstance(end_or_err, int):
            res = SectionLocateResult(
                status="verification_failed",
                reason_code=str(end_or_err),
                llm_call_count=total_calls,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                total_tokens=total_tt,
                api_time=total_time,
                retry_triggered=retry_triggered,
            )
        else:
            ok, reason, verified_heading = _verify_section_attribution_and_boundaries(
                body=body,
                section_label=section_label,
                start=start,
                end=end_or_err,
                heading_text=raw_heading,
                heading_start=heading_start,
                next_heading_text=raw_next_heading,
            )
            if not ok:
                res = SectionLocateResult(
                    status="verification_failed",
                    reason_code=reason,
                    llm_call_count=total_calls,
                    prompt_tokens=total_pt,
                    completion_tokens=total_ct,
                    total_tokens=total_tt,
                    api_time=total_time,
                    retry_triggered=retry_triggered,
                )
            else:
                res = SectionLocateResult(
                    status="found",
                    section_text=mapped_text,
                    start=start,
                    end=end_or_err,
                    reason_code="llm_section_verified",
                    heading_text=verified_heading,
                    llm_call_count=total_calls,
                    prompt_tokens=total_pt,
                    completion_tokens=total_ct,
                    total_tokens=total_tt,
                    api_time=total_time,
                    retry_triggered=retry_triggered,
                )

    if cache_allowed and res.status in {"found", "missing", "ambiguous"}:
        if session_store is not None:
            session_store[cache_key] = res
        else:
            with _CACHE_LOCK:
                _SECTION_CACHE[cache_key] = res
                _SECTION_CACHE.move_to_end(cache_key)
                while len(_SECTION_CACHE) > _MAX_SNAPSHOT_CACHE_ENTRIES:
                    _SECTION_CACHE.popitem(last=False)

    _record_metric(source_key=source_key, section_label=section_label, result=res)
    return res
