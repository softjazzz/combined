"""出院记录族兜底语义核验模块（死亡-出院记录一致性、无出院带药核验）。

遵循「结构化快路径（0 调用）+ 兜底 LLM 语义 + Python 守硬边界」：
1. 仅在结构化快路径无法直接裁决时按需触发单次受控模型调用；
2. 全部输入经 redact_luxian_0609_patient_privacy 脱敏；
3. 严格 JSON Schema + 多格式响应兼容（choices[0]["message"]["content"] / content / text / output_text / response）；
4. Python 守硬边界（原文逐字 quote 命中、字段完整性、不可用/异常/不确定一律 fail-closed）。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from time import perf_counter
from typing import Any, Mapping, Sequence
import unicodedata

from ..llm_prompt_privacy import redact_luxian_0609_patient_privacy
from ..structured_output import (
    structured_output_kwargs,
    supports_strict_json_schema,
    unwrap_complete_json_fence,
)
from .shared import _clean


MAX_TEXT_CHARS = 6000
MAX_COMPLETION_TOKENS = 512
MIN_QUOTE_NORM_LEN = 2


@dataclass(frozen=True)
class FallbackSemanticOutcome:
    verified: bool
    status: str  # "verified" | "rejected" | "unresolved"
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


def _discharge_row_summary_text(row: Mapping[str, Any]) -> str:
    fields = (
        ("document_title", "文书标题"),
        ("discharge_condition", "出院情况"),
        ("condition_transform", "病情转归"),
        ("discharge_order", "出院医嘱"),
        ("treatment_course", "诊疗经过"),
        ("record_content", "正文"),
    )
    parts: list[str] = []
    for key, label in fields:
        value = _clean(row.get(key))
        if value:
            parts.append(f"{label}：{value}")
    return "\n".join(parts)


async def verify_death_discharge_row_consistency(
    *,
    conflicting_discharge_rows: Sequence[Mapping[str, Any]],
    death_rows: Sequence[Mapping[str, Any]],
    llm_client: Any,
) -> FallbackSemanticOutcome:
    """兜底核验：已存在有效死亡记录时，判断同次就诊的出院记录表行是否属于死亡/终末处理记录。

    硬边界：
    - 仅当所有待核对出院记录表行均被判定为 death_consistent 且逐字引文命中原文时返回 verified=True；
    - 出现存活出院矛盾、不确定、未提供模型、输出非法或引文未命中时严格 fail-closed（verified=False）。
    """
    if not conflicting_discharge_rows or not death_rows or llm_client is None:
        return FallbackSemanticOutcome(False, "unresolved")

    raw_texts: dict[str, str] = {}
    items_payload: list[dict[str, str]] = []
    for idx, row in enumerate(conflicting_discharge_rows, 1):
        slot = f"D{idx}"
        raw = _discharge_row_summary_text(row)
        if not raw:
            return FallbackSemanticOutcome(False, "unresolved")
        raw_texts[slot] = raw
        redacted = redact_luxian_0609_patient_privacy(raw)[:MAX_TEXT_CHARS]
        items_payload.append({"doc_id": slot, "text": redacted})

    death_summary = redact_luxian_0609_patient_privacy(
        "\n".join(
            _clean(r.get("document_title") or "死亡记录")
            + " "
            + _clean(r.get("death_datetime") or r.get("death_time") or "")
            + " "
            + _clean(r.get("death_reason") or "")
            for r in death_rows[:2]
        )
    )[:400]

    doc_ids = [item["doc_id"] for item in items_payload]
    prompt = (
        "你是医院病历质控语义核对助手。本次住院已存在有效《死亡记录》。\n"
        f"死亡记录摘要：{death_summary}\n\n"
        "请核对下方位于出院记录表中的文书行（documents），判断每条记录是否实际属于**死亡/终末处理一致**的记录"
        "（例如病历系统在患者死亡后生成的死亡小结、终末医嘱如尸体料理、宣告死亡等，并未记载患者存活好转出院），"
        "还是与死亡事实矛盾的**存活出院记录**（例如记载患者好转/治愈/自动出院、院外服药或门诊随访安排）。\n"
        "判定标准：\n"
        "1. death_consistent：记录内容与患者本次住院死亡一致（如明确死亡、抢救无效死亡、尸体料理等终末处理），"
        "且不存在患者存活出院或院外继续用药/复诊安排的矛盾陈述。\n"
        "2. alive_discharge_conflict：记录明确记载患者存活出院（如好转、治愈、未愈自动出院、带药回家、门诊随访等），与死亡记录冲突。\n"
        "3. unknown：内容残缺或无法判断。\n"
        "若返回 death_consistent，evidence_quote 必须是从该 doc_id 对应 text 中原样连续截取的支撑原文片段。\n\n"
        f"待核对文书：\n{json.dumps(items_payload, ensure_ascii=False, indent=2)}\n\n"
        '请只返回严格 JSON：{"results": [{"doc_id": "D1", "status": "death_consistent|alive_discharge_conflict|unknown", "evidence_quote": "原文连续片段或空"}]}'
    )
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_death_discharge_consistency",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["results"],
                "properties": {
                    "results": {
                        "type": "array",
                        "minItems": len(doc_ids),
                        "maxItems": len(doc_ids),
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["doc_id", "status", "evidence_quote"],
                            "properties": {
                                "doc_id": {"type": "string", "enum": doc_ids},
                                "status": {
                                    "type": "string",
                                    "enum": [
                                        "death_consistent",
                                        "alive_discharge_conflict",
                                        "unknown",
                                    ],
                                },
                                "evidence_quote": {"type": "string", "maxLength": 300},
                            },
                        },
                    }
                },
            },
        },
    }

    parsed, calls, pt, ct, tt, api_t = await _call_json_llm(llm_client, prompt, response_format)
    if parsed is None:
        return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
    results = parsed.get("results")
    if not isinstance(results, list) or len(results) != len(doc_ids):
        return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
    by_id: dict[str, Mapping[str, Any]] = {}
    for entry in results:
        if not isinstance(entry, Mapping):
            return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
        did = entry.get("doc_id")
        if not isinstance(did, str) or did not in raw_texts or did in by_id:
            return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
        by_id[did] = entry
    if set(by_id) != set(doc_ids):
        return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)

    for did in doc_ids:
        entry = by_id[did]
        status = entry.get("status")
        if status == "alive_discharge_conflict":
            return FallbackSemanticOutcome(False, "rejected", calls, pt, ct, tt, api_t)
        if status != "death_consistent":
            return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
        if not _quote_grounded(entry.get("evidence_quote"), raw_texts[did]):
            return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)

    return FallbackSemanticOutcome(True, "verified", calls, pt, ct, tt, api_t)


async def verify_discharge_order_no_medications(
    *,
    discharge_rows: Sequence[Mapping[str, Any]],
    llm_client: Any,
    predischarge_course_rows: Sequence[Mapping[str, Any]] = (),
) -> FallbackSemanticOutcome:
    """兜底核验：当正式出院处方为空且出院医嘱未触发带药抽取时，确认出院医嘱确无出院带药。

    硬边界：
    - 每条出院记录的 discharge_order 均须返回 no_discharge_medication 且逐字引文命中原文；
    - 只要任一条提及具体药物、服药/用药安排、外带处方指引，或出院前窗查房/病程明示出院后继续用药/带药，
      或语义不确定，均严格 fail-closed（verified=False）。
    """
    if not discharge_rows or llm_client is None:
        return FallbackSemanticOutcome(False, "unresolved")

    raw_orders: dict[str, str] = {}
    items_payload: list[dict[str, str]] = []
    for idx, row in enumerate(discharge_rows, 1):
        slot = f"D{idx}"
        order_text = _clean(row.get("discharge_order"))
        if not order_text:
            return FallbackSemanticOutcome(False, "unresolved")
        raw_orders[slot] = order_text
        redacted = redact_luxian_0609_patient_privacy(order_text)[:MAX_TEXT_CHARS]
        items_payload.append({"doc_id": slot, "discharge_order": redacted})

    course_payload: list[dict[str, str]] = []
    for idx, row in enumerate(predischarge_course_rows[:4], 1):
        content = _clean(row.get("record_content"))
        if not content:
            continue
        course_payload.append(
            {
                "course_id": f"C{idx}",
                "record_time": _clean(
                    row.get("record_datetime") or row.get("record_time") or row.get("create_time")
                ),
                "document_title": _clean(row.get("document_title")),
                "content": redact_luxian_0609_patient_privacy(content)[:800],
            }
        )

    course_section = ""
    course_rule = ""
    if course_payload:
        course_section = (
            f"\n出院前窗查房/病程摘要（仅作交叉核对，用于识别是否存在出院后继续用药/带药安排）：\n"
            f"{json.dumps(course_payload, ensure_ascii=False, indent=2)}\n"
        )
        course_rule = (
            "交叉核对要求：请同时核对下方「出院前窗查房/病程摘要」。"
            "住院期间在院内/ICU执行的用药治疗（如住院静滴抗菌药、抢救用药、补液护胃等）不属于出院带药，不得据此拒绝；"
            "但若出院前查房或病程明确指示**出院后/院外继续用药或带药**（例如“今日可出院继续口服抗炎治疗”“出院继续口服某药”“带药回家继续服药”），"
            "而出院医嘱未列明对应药物，则必须判定为 medication_mentioned（禁止放行 no_discharge_medication）！\n"
        )

    doc_ids = [item["doc_id"] for item in items_payload]
    prompt = (
        "你是医院病历质控语义核对助手。本次住院的正式出院带药处方表为空。\n"
        "请核对下方出院记录的「出院医嘱（discharge_order）」，判断每份出院医嘱是否确实**不包含任何出院带药或具体/隐含用药安排**。\n"
        f"{course_rule}"
        "判定标准：\n"
        "1. no_discharge_medication：出院医嘱仅包含非药物性指导或处置（如饮食、休息、切口换药、拆线、拔管/取管、"
        "门诊随访、复查检查、转入上级医院、泛泛的“院外继续治疗”且未提及任何药物或服药，或明确拒绝/无出院带药），"
        "且出院前窗查房/病程中也不存在“出院后继续用药/带药”的明确安排。\n"
        "2. medication_mentioned：出院医嘱中提及了任何具体药品名称、药物类别、继续服药/按原方案用药、外用药、出院带药、"
        "或指引查看另附处方（如“详见出院处方”“另附处方”等）；"
        "或出院前窗查房/病程明确提及出院后继续口服/使用药物或带药回家。\n"
        "3. uncertain：内容残缺或无法判断是否涉及出院带药。\n"
        "若返回 no_discharge_medication，evidence_quote 必须是从该 doc_id 对应 discharge_order 中原样连续截取的原文片段。\n\n"
        f"待核对出院医嘱：\n{json.dumps(items_payload, ensure_ascii=False, indent=2)}\n"
        f"{course_section}\n"
        '请只返回严格 JSON：{"results": [{"doc_id": "D1", "status": "no_discharge_medication|medication_mentioned|uncertain", "evidence_quote": "原文连续片段或空"}]}'
    )
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_discharge_no_medication_check",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["results"],
                "properties": {
                    "results": {
                        "type": "array",
                        "minItems": len(doc_ids),
                        "maxItems": len(doc_ids),
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["doc_id", "status", "evidence_quote"],
                            "properties": {
                                "doc_id": {"type": "string", "enum": doc_ids},
                                "status": {
                                    "type": "string",
                                    "enum": [
                                        "no_discharge_medication",
                                        "medication_mentioned",
                                        "uncertain",
                                    ],
                                },
                                "evidence_quote": {"type": "string", "maxLength": 300},
                            },
                        },
                    }
                },
            },
        },
    }

    parsed, calls, pt, ct, tt, api_t = await _call_json_llm(llm_client, prompt, response_format)
    if parsed is None:
        return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
    results = parsed.get("results")
    if not isinstance(results, list) or len(results) != len(doc_ids):
        return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
    by_id: dict[str, Mapping[str, Any]] = {}
    for entry in results:
        if not isinstance(entry, Mapping):
            return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
        did = entry.get("doc_id")
        if not isinstance(did, str) or did not in raw_orders or did in by_id:
            return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
        by_id[did] = entry
    if set(by_id) != set(doc_ids):
        return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)

    for did in doc_ids:
        entry = by_id[did]
        status = entry.get("status")
        if status == "medication_mentioned":
            return FallbackSemanticOutcome(False, "rejected", calls, pt, ct, tt, api_t)
        if status != "no_discharge_medication":
            return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)
        if not _quote_grounded(entry.get("evidence_quote"), raw_orders[did]):
            return FallbackSemanticOutcome(False, "unresolved", calls, pt, ct, tt, api_t)

    return FallbackSemanticOutcome(True, "verified", calls, pt, ct, tt, api_t)


__all__ = [
    "FallbackSemanticOutcome",
    "verify_death_discharge_row_consistency",
    "verify_discharge_order_no_medications",
]
