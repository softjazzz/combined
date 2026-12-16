"""LX0609-10-01-01 日常病程记录常规性兜底 LLM 语义分类与程序硬边界校验。

结构化快路径（已有经治医师变更事件/医嘱、或全部非空候选病程均明确标为“日常病程记录”/已由既定非常规标题排除）零模型调用；
仅当回退普通病程签名序列且存在非标准标题（如专项记录、通用“记录”或无标题）文书时，由 LLM 区分：
- routine_daily_course：普通日常病程记录（经治医师日常病情观察与诊疗记录）
- non_routine_event_record：非常规专项记录（危急值处理、输血评估/评价、有创操作、专科检查、上级查房、会诊、抢救、转科/入出ICU、专项用药评估、医患告知沟通、交接班/出院/死亡等）
- uncertain：无法确定

Python 仅守确定性硬边界：
1. 绝不排除显式标题为“日常病程记录”的文书；
2. 仅对 LLM 判为 non_routine_event_record 且满足原文逐字引用命中（NFKC 去空白子串核验，长度>=3）且无重复冲突的文书生效；
3. 模型未提供、输出非法、调用异常或判为 uncertain 时严格 fail-closed 保留为普通病程参与签名序列核验。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Mapping, Sequence
import unicodedata

from ..llm_prompt_privacy import PatientPrivacyViolation, redact_luxian_0609_patient_privacy
from ..structured_output import structured_output_kwargs
from .shared import _clean


CANONICAL_ROUTINE_DAILY_TITLE = "日常病程记录"
MAX_DOCS_PER_CHUNK = 20
MAX_DOC_CHARS = 800
MIN_QUOTE_NORM_LEN = 3


def _normalize_for_match(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("－", "-")


@dataclass(frozen=True)
class DailyCourseClassificationCandidate:
    slot_id: str
    row_index: int
    raw_title: str
    raw_body: str
    redacted_title: str
    redacted_body: str


@dataclass(frozen=True)
class DailyCourseClassificationResult:
    non_routine_indices: frozenset[int] = frozenset()
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    privacy_blocked: bool = False


def build_daily_course_classification_chunks(
    candidates: Sequence[tuple[int, Mapping[str, Any]]],
) -> tuple[tuple[DailyCourseClassificationCandidate, ...], ...]:
    """将待分类的非标准标题病程分块脱敏构造。"""
    if not candidates:
        return ()
    chunks: list[tuple[DailyCourseClassificationCandidate, ...]] = []
    for start in range(0, len(candidates), MAX_DOCS_PER_CHUNK):
        slice_rows = candidates[start : start + MAX_DOCS_PER_CHUNK]
        chunk_docs: list[DailyCourseClassificationCandidate] = []
        for local_i, (row_index, row) in enumerate(slice_rows, 1):
            raw_title = _clean(row.get("document_title"))
            raw_body = _clean(row.get("record_content"))
            redacted_title = redact_luxian_0609_patient_privacy(raw_title)[:100]
            redacted_body = redact_luxian_0609_patient_privacy(raw_body)
            if len(redacted_body) > MAX_DOC_CHARS:
                redacted_body = redacted_body[:MAX_DOC_CHARS]
            chunk_docs.append(
                DailyCourseClassificationCandidate(
                    slot_id=f"D{local_i}",
                    row_index=row_index,
                    raw_title=raw_title,
                    raw_body=raw_body,
                    redacted_title=redacted_title,
                    redacted_body=redacted_body,
                )
            )
        chunks.append(tuple(chunk_docs))
    return tuple(chunks)


def build_daily_course_classification_prompt(
    chunk: Sequence[DailyCourseClassificationCandidate],
) -> str:
    docs_payload = [
        {
            "doc_id": doc.slot_id,
            "title": doc.redacted_title,
            "content": doc.redacted_body,
        }
        for doc in chunk
    ]
    body = json.dumps({"documents": docs_payload}, ensure_ascii=False, indent=2)
    return (
        "你是医院临床病历质控语义分类助手。当前任务为核对经治医师变更交接班记录（LX0609-10-01-01），"
        "需要从病程记录表中区分哪些文书属于**普通日常病程记录**，哪些属于**非常规专项记录**（不应混入经治医师普通病程签名序列）。\n"
        "请逐篇审阅下方 documents，对每篇文书返回严格 JSON：\n"
        "1. course_kind=\"routine_daily_course\"（普通日常病程记录）：\n"
        "   - 经治/主管医师日常查房、病情观察、生命体征/症状/检验检查复查随访及常规诊疗计划调整记录；\n"
        "   - 即使标题为空或仅写“记录”“病程记录”，只要正文是常规日常病情观察/查体/诊疗演进，必须判为 routine_daily_course。\n"
        "2. course_kind=\"non_routine_event_record\"（非常规专项记录）：\n"
        "   - 危急值记录/处理/处置记录；\n"
        "   - 输血前评估、输血后评价/效果评估记录；\n"
        "   - 有创操作/检查记录（如气管插管、气管切开、纤支镜检查及肺泡灌洗、中心静脉/股静脉/胸腹腔穿刺置管、清创缝合、胃肠镜检查等）；\n"
        "   - 上级医师查房、会诊记录、抢救记录、手术/术前/术后记录、转科/入ICU/出ICU记录、交接班记录、阶段小结、出院/死亡记录；\n"
        "   - 单纯专项用药评估（如 PPI/抗生素专项使用记录）或单纯医患沟通/知情告知签字记录。\n"
        "3. course_kind=\"uncertain\"：正文过短或信息不足以可靠区分是否为常规日常病程（宁可保守，不得猜测排除）。\n"
        "4. 当返回 non_routine_event_record 时，evidence_quote 必须从该文书的 title 或 content 中原样连续截取"
        "能直接证明其为非常规专项记录的关键短语（至少3个字）；否则留空。\n\n"
        f"待分类文书：\n{body}\n\n"
        '请只返回严格 JSON：{"results": [{"doc_id": "D1", "course_kind": "routine_daily_course|non_routine_event_record|uncertain", "evidence_quote": "原文片段或空"}]}'
    )


def daily_course_classification_response_format(
    chunk: Sequence[DailyCourseClassificationCandidate],
) -> dict[str, Any]:
    doc_ids = [doc.slot_id for doc in chunk]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_handover_daily_course_classification",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["results"],
                "properties": {
                    "results": {
                        "type": "array",
                        "maxItems": len(doc_ids),
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["doc_id", "course_kind", "evidence_quote"],
                            "properties": {
                                "doc_id": {"type": "string", "enum": doc_ids},
                                "course_kind": {
                                    "type": "string",
                                    "enum": [
                                        "routine_daily_course",
                                        "non_routine_event_record",
                                        "uncertain",
                                    ],
                                },
                                "evidence_quote": {"type": "string", "maxLength": 200},
                            },
                        },
                    }
                },
            },
        },
    }


def validate_daily_course_classification_payload(
    chunk: Sequence[DailyCourseClassificationCandidate],
    raw_payload: Mapping[str, Any] | None,
) -> frozenset[int]:
    """Python 硬边界校验：唯一槽位、显式非日常类型、原文逐字命中；异常全部 fail-closed 保留。"""
    if not isinstance(raw_payload, Mapping):
        return frozenset()
    raw_results = raw_payload.get("results")
    if not isinstance(raw_results, list):
        return frozenset()

    docs_by_id = {doc.slot_id: doc for doc in chunk}
    entries_by_doc: dict[str, list[Mapping[str, Any]]] = {}
    for entry in raw_results:
        if not isinstance(entry, Mapping):
            continue
        doc_id = entry.get("doc_id")
        if isinstance(doc_id, str) and doc_id in docs_by_id:
            entries_by_doc.setdefault(doc_id, []).append(entry)

    excluded: set[int] = set()
    for doc_id, entries in entries_by_doc.items():
        if len(entries) != 1:
            continue
        entry = entries[0]
        if entry.get("course_kind") != "non_routine_event_record":
            continue
        quote = entry.get("evidence_quote")
        if not isinstance(quote, str):
            continue
        doc = docs_by_id[doc_id]
        # 显式标准标题“日常病程记录”绝不通过模型排除。
        if doc.raw_title == CANONICAL_ROUTINE_DAILY_TITLE:
            continue
        norm_quote = _normalize_for_match(quote)
        if len(norm_quote) < MIN_QUOTE_NORM_LEN:
            continue
        haystack = _normalize_for_match(f"{doc.raw_title}\n{doc.raw_body}")
        if norm_quote not in haystack:
            continue
        excluded.add(doc.row_index)
    return frozenset(excluded)


def _supports_strict_schema(llm_client: Any) -> bool:
    if llm_client is None:
        return False
    flag = getattr(llm_client, "supports_strict_json_schema", None)
    if isinstance(flag, bool):
        return flag
    return hasattr(llm_client, "api_key") or hasattr(llm_client, "base_url") or hasattr(llm_client, "model")


def _extract_usage(response: Mapping[str, Any]) -> tuple[int, int, int, float]:
    usage = response.get("usage") if isinstance(response, Mapping) else None
    if not isinstance(usage, Mapping):
        usage = {}
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    api_time = float(response.get("api_time") or 0.0) if isinstance(response, Mapping) else 0.0
    return prompt, completion, total, api_time


def _extract_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, Mapping):
        for key in ("content", "text", "output_text", "response"):
            val = response.get(key)
            if isinstance(val, str):
                return val
        choices = response.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            message = choices[0].get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                return message["content"]
    return ""


async def classify_non_routine_daily_courses(
    candidates: Sequence[tuple[int, Mapping[str, Any]]],
    *,
    llm_client: Any,
) -> DailyCourseClassificationResult:
    """对非标准标题的病程候选行执行兜底 LLM 语义分类，返回确定可排除的非常规行索引。"""
    if not candidates or llm_client is None:
        return DailyCourseClassificationResult()
    chunks = build_daily_course_classification_chunks(candidates)
    if not chunks:
        return DailyCourseClassificationResult()

    excluded: set[int] = set()
    calls = prompt_tokens = completion_tokens = total_tokens = 0
    api_time = 0.0
    for chunk in chunks:
        calls += 1
        prompt = build_daily_course_classification_prompt(chunk)
        response_format = daily_course_classification_response_format(chunk)
        try:
            if _supports_strict_schema(llm_client):
                response = await llm_client.generate(
                    prompt,
                    response_format=response_format,
                    allow_length_retry=False,
                    **structured_output_kwargs(llm_client),
                )
            else:
                response = await llm_client.generate(prompt, allow_length_retry=False)
        except PatientPrivacyViolation:
            return DailyCourseClassificationResult(
                non_routine_indices=frozenset(),
                llm_call_count=calls,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                api_time=api_time,
                privacy_blocked=True,
            )
        except Exception as error:  # noqa: BLE001
            from ...llm_token_budget import is_budget_error
            from ..llm_prompt_privacy import is_luxian_0609_privacy_block

            if is_luxian_0609_privacy_block(error):
                return DailyCourseClassificationResult(
                    non_routine_indices=frozenset(),
                    llm_call_count=calls,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    api_time=api_time,
                    privacy_blocked=True,
                )
            if is_budget_error(error):
                raise
            continue

        up, uc, ut, utime = _extract_usage(response)
        prompt_tokens += up
        completion_tokens += uc
        total_tokens += ut
        api_time += utime
        raw_text = _extract_text(response).strip()
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I | re.S).strip()
        try:
            parsed = json.loads(raw_text)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, Mapping):
            excluded.update(validate_daily_course_classification_payload(chunk, parsed))

    return DailyCourseClassificationResult(
        non_routine_indices=frozenset(excluded),
        llm_call_count=calls,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        api_time=api_time,
    )
