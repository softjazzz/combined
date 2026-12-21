"""受控 LLM 原文栏目定位兜底模块（仅在结构化字段为空且确定性栏目解析不可靠时触发）。

严格职责边界：
- LLM 只负责阅读单篇正式授权的冻结文书，判断目标栏目是否存在并摘录完整原文片段；
- 程序严格核验：原文逐字一致（支持脱敏占位符精确回映原切片）、出现位置唯一、
  不位于引号/括号/外院病历摘录嵌套内、不跨文书拼接、不接受改写或概括；
- 同一快照/文书/栏目优先复用本次请求内的已核验结果，不引入复杂外部缓存架构；
- 仅在可修复的 JSON 语法或空回复故障时最多额外修复重试 1 次（总计最多 2 次调用）。
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
import re
import threading
from time import perf_counter
from typing import Any, Iterator, Mapping, Sequence

from .cache_document_source_adapter import (
    _closed_parenthesis_spans,
    _in_closed_span,
    _inside_local_parenthesis,
    _inside_unclosed_quote,
)
from .llm_prompt_privacy import redact_luxian_0609_patient_privacy
from .structured_output import structured_output_kwargs, supports_strict_json_schema

logger = logging.getLogger(__name__)

SUPPORTED_LOCATOR_SECTION_LABELS = frozenset(
    {"现病史", "病例特点", "主诉", "初步诊断", "鉴别诊断"}
)
_LOCATOR_STATUSES = frozenset({"found", "missing", "ambiguous", "unknown"})
_MAX_DOCUMENT_CHARS = 16000
_MAX_COMPLETION_TOKENS = 1800
_MAX_SNAPSHOT_CACHE_ENTRIES = 256
_REDACTION_TOKEN_RE = re.compile(r"\[[^\]]{1,24}已脱敏\]")
_FOREIGN_EXCERPT_PREFIX_RE = re.compile(
    r"(?:外院病历摘录|外院病历|外院记录|引述外院|既往参考|引用外院|摘录外院|外院出院记录)"
    r"[^\r\n]{0,20}[:：]\s*$"
)
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*([\s\S]*?)\s*```$", re.IGNORECASE)

_CACHE_LOCK = threading.Lock()
_SECTION_CACHE: "OrderedDict[tuple[str, str, str, str, str], SectionLocateResult]" = OrderedDict()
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
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    from_cache: bool = False
    retry_triggered: bool = False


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
    """清空进程内快照级栏目定位复用表（仅供测试隔离使用）。"""
    with _CACHE_LOCK:
        _SECTION_CACHE.clear()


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


def _remap_redacted_span_to_original(
    original: str,
    redacted: str,
    redacted_quote: str,
) -> tuple[str, int, int] | tuple[None, None, str]:
    """将脱敏正文中的唯一逐字匹配片段精确回映到原始冻结正文；拒绝模糊/多处匹配。"""
    quote = redacted_quote.strip()
    if not quote:
        return None, None, "empty_quote"

    redacted_hits = _find_exact_occurrences(redacted, quote)
    if not redacted_hits:
        return None, None, "quote_not_in_source"
    if len(redacted_hits) > 1:
        return None, None, "ambiguous_multiple_matches"

    r_start, r_end = redacted_hits[0]
    if original == redacted:
        return original[r_start:r_end], r_start, r_end

    # 原文含脱敏替换时：若切片本身不含脱敏占位符，直接按精确唯一性在原文中定位；
    # 若含占位符，将占位符转成精确受限匹配并在原文中要求唯一命中。
    if not _REDACTION_TOKEN_RE.search(quote):
        orig_hits = _find_exact_occurrences(original, quote)
        if len(orig_hits) == 1:
            o_start, o_end = orig_hits[0]
            return original[o_start:o_end], o_start, o_end
        return None, None, "ambiguous_multiple_matches" if len(orig_hits) > 1 else "redaction_remap_failed"

    parts = _REDACTION_TOKEN_RE.split(quote)
    pattern_str = r"[^\r\n]{1,64}?".join(re.escape(part) for part in parts)
    matches = list(re.finditer(pattern_str, original))
    if len(matches) != 1:
        return None, None, "ambiguous_multiple_matches" if len(matches) > 1 else "redaction_remap_failed"
    m = matches[0]
    return original[m.start() : m.end()], m.start(), m.end()


def _span_is_inside_nested_quotation(text: str, start: int) -> bool:
    """拒绝位于引号、括号或外院病历摘录冒号嵌套内部的引用片段。"""
    if _inside_unclosed_quote(text, start):
        return True
    closed_parens = _closed_parenthesis_spans(text)
    in_closed, _ = _in_closed_span(start, closed_parens)
    if in_closed or _inside_local_parenthesis(text, start):
        return True
    # 检查切片前紧邻是否属于“外院病历摘录：主诉：...”嵌套结构（向前回溯最多 80 字符到行首）
    line_start = max(text.rfind("\n", 0, start), text.rfind("\r", 0, start)) + 1
    prefix_window = text[max(line_start, start - 80) : start]
    # 剥离可能紧邻切片前的目标栏目标题本身（例如“现病史：”）后再检查是否被外院摘录引导
    stripped_heading = re.sub(
        r"(?:主\s*诉|现\s*病\s*史|病\s*例\s*特\s*点|初\s*步\s*诊\s*断|入\s*院\s*诊\s*断|鉴\s*别\s*诊\s*断)\s*[:：]*\s*$",
        "",
        prefix_window,
    )
    if _FOREIGN_EXCERPT_PREFIX_RE.search(stripped_heading):
        return True
    return False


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
        f"2. 判断本篇文书本身是否包含正式的「{section_label}」栏目内容（不含栏目标题本身及冒号）。\n"
        "3. 严禁把“外院病历摘录”、引号/括号内引述、既往病历引用或正文普通提及当作本院正式栏目。\n"
        "4. 若存在唯一明确的本院正式栏目，status 填 \"found\"，并将该栏目下的【完整原始正文逐字原样】复制到 section_text（不得混入下一栏目的标题或内容）。\n"
        "5. 若文书中不存在该栏目，status 填 \"missing\"，section_text 填空字符串。\n"
        "6. 若文书中存在多个重复或边界不明确的候选栏目无法唯一确定，status 填 \"ambiguous\"，section_text 填空字符串。\n"
        "7. 若无法可靠确定，status 填 \"unknown\"，section_text 填空字符串。\n"
        "严格输出 JSON 对象："
        '{"status":"found|missing|ambiguous|unknown","section_text":"原文逐字内容或空字符串"}'
        f"{repair_note}\n\n"
        f"【{doc_name}原文开始】\n{redacted_body}\n【{doc_name}原文结束】"
    )


def _section_locator_response_format() -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "lx0609_section_locator_v1",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["status", "section_text"],
                "properties": {
                    "status": {"type": "string", "enum": sorted(_LOCATOR_STATUSES)},
                    "section_text": {"type": "string"},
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
) -> SectionLocateResult:
    """受控调用项目现有 LLM 定位单篇授权文书中的目标栏目，并执行严格原文落地核验。"""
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

    cache_key = (
        str(snapshot_hash or ""),
        str(source_key or ""),
        str(document_id or ""),
        section_label,
        str(allowed_scope_tag or "default"),
    )
    if snapshot_hash and document_id:
        with _CACHE_LOCK:
            cached = _SECTION_CACHE.get(cache_key)
            if cached is not None:
                _SECTION_CACHE.move_to_end(cache_key)
                reused = SectionLocateResult(
                    status=cached.status,
                    section_text=cached.section_text,
                    start=cached.start,
                    end=cached.end,
                    reason_code=cached.reason_code,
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
            logger.warning(
                "LX0609 section_locator_call_failed source=%s label=%s error_type=%s",
                source_key,
                section_label,
                type(exc).__name__,
            )
            res = SectionLocateResult(
                status="technical_error",
                reason_code="model_call_failed",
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
        # 仅对明确可修复的空回复 / JSON 语法错误做最多 1 次格式修复重试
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
    if status not in _LOCATOR_STATUSES or not isinstance(raw_section, str):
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
        mapped_text, start, end_or_err = _remap_redacted_span_to_original(
            body, redacted_body, raw_section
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
        elif _span_is_inside_nested_quotation(body, start):
            res = SectionLocateResult(
                status="verification_failed",
                reason_code="nested_quotation_rejected",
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
                llm_call_count=total_calls,
                prompt_tokens=total_pt,
                completion_tokens=total_ct,
                total_tokens=total_tt,
                api_time=total_time,
                retry_triggered=retry_triggered,
            )

    if snapshot_hash and document_id and res.status in {"found", "missing", "ambiguous"}:
        with _CACHE_LOCK:
            _SECTION_CACHE[cache_key] = res
            _SECTION_CACHE.move_to_end(cache_key)
            while len(_SECTION_CACHE) > _MAX_SNAPSHOT_CACHE_ENTRIES:
                _SECTION_CACHE.popitem(last=False)

    _record_metric(source_key=source_key, section_label=section_label, result=res)
    return res
