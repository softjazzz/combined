"""死亡病历族兜底语义核验模块（普通存活出院记录语义确认）。

遵循「结构化快路径（0 调用）+ 兜底 LLM 语义 + Python 守硬边界」：
1. 仅当出院记录通过全部确定性校验，但正文中提及“死亡/病故/去世”字样导致快路径无法排除风险告知或评分描述时，
   才触发单次受控模型调用；
2. 全部输入经 redact_luxian_0609_patient_privacy 脱敏；
3. 严格 JSON Schema + 多格式响应兼容（choices[0]["message"]["content"] / content / text / output_text / response）；
4. Python 守硬边界（显式死亡转归先拦截、原文逐字 quote 命中、不可用/异常/不确定一律 fail-closed）。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from time import perf_counter
from typing import Any, Mapping
import unicodedata

from ..llm_prompt_privacy import redact_luxian_0609_patient_privacy
from ..structured_output import (
    structured_output_kwargs,
    supports_strict_json_schema,
    unwrap_complete_json_fence,
)
from .shared import _clean


MAX_TEXT_CHARS = 8000
MAX_COMPLETION_TOKENS = 512
MIN_QUOTE_NORM_LEN = 2

_EXPLICIT_DEATH_OUTCOMES = frozenset(
    {"死亡", "死亡出院", "已故", "去世", "病故", "death", "deceased"}
)


@dataclass(frozen=True)
class DeathFallbackSemanticOutcome:
    verified: bool
    status: str  # "alive_discharge" | "death_or_terminal" | "unknown" | "unresolved"
    evidence_quote: str = ""
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0


def _normalize_for_match(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("－", "-")


def _extract_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, Mapping):
        for key in ("content", "text", "output_text", "response"):
            val = response.get(key)
            if isinstance(val, str):
                return val
        choices = response.get("choices")
        if isinstance(choices, (list, tuple)) and choices and isinstance(choices[0], Mapping):
            message = choices[0].get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                return message["content"]
    return ""


def _extract_usage(response: Any, elapsed: float) -> tuple[int, int, int, float]:
    usage = response.get("usage") if isinstance(response, Mapping) else None
    if not isinstance(usage, Mapping):
        usage = {}
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    api_time = (
        float(response.get("_api_time") or response.get("api_time") or elapsed)
        if isinstance(response, Mapping)
        else elapsed
    )
    return prompt, completion, total, api_time


def _quote_grounded(quote: Any, raw_text: str) -> bool:
    if not isinstance(quote, str):
        return False
    norm_quote = _normalize_for_match(quote)
    if len(norm_quote) < MIN_QUOTE_NORM_LEN:
        return False
    return norm_quote in _normalize_for_match(raw_text)


def _discharge_summary_text(row: Mapping[str, Any]) -> str:
    fields = (
        ("document_title", "文书标题"),
        ("condition_transform", "病情转归"),
        ("discharge_condition", "出院情况"),
        ("discharge_order", "出院医嘱"),
        ("record_content", "出院记录正文"),
    )
    parts: list[str] = []
    record_content_norm = _normalize_for_match(_clean(row.get("record_content")))
    for key, label in fields:
        value = _clean(row.get(key))
        if value:
            parts.append(f"{label}：{value}")
    treatment = _clean(row.get("treatment_course"))
    if treatment and _normalize_for_match(treatment) not in record_content_norm:
        parts.append(f"诊疗经过：{treatment}")
    return "\n".join(parts)


async def _call_json_llm(
    llm_client: Any,
    prompt: str,
    response_format: Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, int, int, int, int, float]:
    if llm_client is None or not callable(getattr(llm_client, "generate", None)):
        return None, 0, 0, 0, 0, 0.0
    started = perf_counter()
    try:
        options = structured_output_kwargs(llm_client)
        if supports_strict_json_schema(llm_client):
            options["response_format"] = response_format
        response = await llm_client.generate(
            prompt,
            max_completion_tokens=MAX_COMPLETION_TOKENS,
            allow_length_retry=False,
            **options,
        )
    except Exception as error:  # noqa: BLE001
        from ...llm_token_budget import is_budget_error
        from ..llm_prompt_privacy import is_luxian_0609_privacy_block

        if is_luxian_0609_privacy_block(error) or is_budget_error(error):
            raise
        return None, 1, 0, 0, 0, perf_counter() - started
    elapsed = perf_counter() - started
    pt, ct, tt, api_t = _extract_usage(response, elapsed)
    raw = _extract_text(response).strip()
    if not raw:
        return None, 1, pt, ct, tt, api_t
    try:
        parsed = json.loads(unwrap_complete_json_fence(raw))
    except (TypeError, ValueError):
        return None, 1, pt, ct, tt, api_t
    if not isinstance(parsed, Mapping):
        return None, 1, pt, ct, tt, api_t
    return parsed, 1, pt, ct, tt, api_t


async def verify_ordinary_alive_discharge_semantics(
    *,
    discharge_row: Mapping[str, Any],
    llm_client: Any,
) -> DeathFallbackSemanticOutcome:
    """兜底语义核验：判断出院记录是否明确证实本次住院的常规存活出院结局。

    硬边界：
    - 若结构化字段已明确为死亡转归，直接拒绝（0 调用）；
    - 仅当模型返回 alive_discharge 且 evidence_quote 原样连续命中原文时返回 verified=True；
    - 否定/建议/条件假设/自动出院/转院/放弃治疗/死亡或终末事件/不确定/未提供模型/输出非法/引文未命中均严格 fail-closed（verified=False）。
    """
    if not isinstance(discharge_row, Mapping):
        return DeathFallbackSemanticOutcome(False, "unresolved")

    for field in ("condition_transform", "discharge_condition"):
        if _clean(discharge_row.get(field)).casefold() in _EXPLICIT_DEATH_OUTCOMES:
            return DeathFallbackSemanticOutcome(False, "death_or_terminal")

    raw_text = _discharge_summary_text(discharge_row)
    if not raw_text:
        return DeathFallbackSemanticOutcome(False, "unresolved")

    if llm_client is None or not callable(getattr(llm_client, "generate", None)):
        return DeathFallbackSemanticOutcome(False, "unresolved")

    redacted_text = redact_luxian_0609_patient_privacy(raw_text)[:MAX_TEXT_CHARS]
    prompt = (
        "你是医院病历质控语义核对助手。下方是一份《出院记录》的脱敏内容，系统未检出死亡记录。\n"
        "请通读全文，严格判断文书是否**明确记载了患者本次住院已经达成的常规存活出院结局**：\n"
        "1. alive_discharge：仅当文书明确陈述患者本次住院的实际、已确认的常规存活出院结局"
        "（例如明确记载治愈、临床治愈、痊愈、病情好转/症状明显缓解且生命体征平稳准予出院、"
        "出院时一般情况良好等客观已发生的存活出院状态），且全文无任何矛盾证据时，才可返回 alive_discharge。"
        "若文中出现“死亡/病故/去世”字样，必须同时确认它们仅属于病情风险告知（如“随时有死亡可能”）、"
        "评分指标（如“APACHEⅡ评分死亡风险系数”）、既往史/家族史或否定/假设性表述，并非本次住院实际死亡。\n"
        "2. death_or_terminal：文书记载患者在本次住院期间实际发生死亡（如抢救无效死亡、宣告临床死亡、尸体料理、死亡出院等）。\n"
        "3. unknown：凡属于以下任一情形，一律必须返回 unknown（严禁返回 alive_discharge）：\n"
        "   - 否定或未改善表述（如“尚未明显好转”“未见好转”“症状未缓解”“未愈”“无好转”）；\n"
        "   - 仅属出院后康复/诊疗/随访建议而未陈述实际存活出院结局（如“建议康复训练”“注意休息”“定期复查”）；\n"
        "   - 条件、假设或待定表述（如“若病情好转可出院”“待病情稳定后可出院”“必要时可出院”）；\n"
        "   - 非标准/非医嘱出院方式：自动出院、家属签字出院、非医嘱离院、转院、放弃治疗、拒绝继续治疗；\n"
        "   - 仅写“今日出院”等空泛表述、仅提及死亡风险而缺少明确确认的常规存活出院结局，或内容矛盾、残缺无法确定。\n"
        "若返回 alive_discharge，evidence_quote 必须是从下方文书内容中原样连续截取的、直接证明本次常规存活出院结局的原文片段；"
        "否则 evidence_quote 填原文片段或空字符串。\n\n"
        f"文书内容：\n{redacted_text}\n\n"
        '请只返回严格 JSON：{"status": "alive_discharge|death_or_terminal|unknown", "evidence_quote": "原文连续片段或空"}'
    )
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_ordinary_alive_discharge_check",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["status", "evidence_quote"],
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["alive_discharge", "death_or_terminal", "unknown"],
                    },
                    "evidence_quote": {"type": "string"},
                },
            },
        },
    }
    parsed, calls, pt, ct, tt, api_t = await _call_json_llm(
        llm_client, prompt, response_format
    )
    if parsed is None:
        return DeathFallbackSemanticOutcome(
            False,
            "unresolved",
            llm_call_count=calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
            api_time=api_t,
        )

    status = parsed.get("status")
    quote = parsed.get("evidence_quote")
    if status not in {"alive_discharge", "death_or_terminal", "unknown"}:
        return DeathFallbackSemanticOutcome(
            False,
            "unresolved",
            llm_call_count=calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
            api_time=api_t,
        )
    if status != "alive_discharge":
        return DeathFallbackSemanticOutcome(
            False,
            status,
            llm_call_count=calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
            api_time=api_t,
        )
    if not _quote_grounded(quote, raw_text):
        return DeathFallbackSemanticOutcome(
            False,
            "unresolved",
            llm_call_count=calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
            api_time=api_t,
        )
    return DeathFallbackSemanticOutcome(
        True,
        "alive_discharge",
        evidence_quote=str(quote).strip(),
        llm_call_count=calls,
        prompt_tokens=pt,
        completion_tokens=ct,
        total_tokens=tt,
        api_time=api_t,
    )


__all__ = [
    "DeathFallbackSemanticOutcome",
    "verify_ordinary_alive_discharge_semantics",
]
