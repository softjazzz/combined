"""LX0609-12-01-02 病程复制检测：专项操作/检查/危急值/评估表单兜底 LLM 语义识别与硬边界校验。

结构化快路径零模型调用：
- 显式标准标题“日常病程记录”“日常病程”永不送模型、永不由模型排除；
- 无非标准标题/抬头专项候选进入高相似对时零模型调用；
- 仅当确定性初筛存在 >=70% 相似对且涉及非标准标题日常病程行时，才调用 LLM 区分：
  - ordinary_course_record：普通日常病程记录（经治医师日常查房、病情观察、症状体征演变、临时病情变化处置记录）
  - special_form_record：独立专项操作/检查/危急值/评估表单（有创操作或专科检查记录、危急值记录/处理/处置、输血评估/评价、专项用药使用记录、医患沟通/知情告知表单等）
  - uncertain：信息不足以可靠区分

Python 守确定性硬边界：
1. 绝不排除显式标准标题为“日常病程记录”“日常病程”的文书；
2. 仅对 LLM 判为 special_form_record 且满足原文逐字引用命中（NFKC 去空白子串核验，长度>=3）且无重复冲突的文书生效；
3. 无 llm_client、输出非法、调用异常或判为 uncertain 时严格 fail-closed 保留为普通病程参与复制比对。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Mapping, Sequence
import unicodedata

from ..llm_prompt_privacy import PatientPrivacyViolation, redact_luxian_0609_patient_privacy
from ..structured_output import structured_output_kwargs
from .shared import clean_text as _clean


CANONICAL_ORDINARY_DAILY_TITLES = frozenset({"日常病程记录", "日常病程"})
MAX_DOCS_PER_CHUNK = 20
MAX_DOC_CHARS = 800
MIN_QUOTE_NORM_LEN = 3


def _normalize_for_match(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("－", "-")


@dataclass(frozen=True)
class CopySpecialFormCandidate:
    slot_id: str
    row_index: int
    raw_title: str
    raw_body: str
    redacted_title: str
    redacted_body: str


@dataclass(frozen=True)
class CopySpecialFormClassificationResult:
    special_form_indices: frozenset[int] = frozenset()
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    privacy_blocked: bool = False


def build_special_form_classification_chunks(
    candidates: Sequence[tuple[int, Mapping[str, Any]]],
) -> tuple[tuple[CopySpecialFormCandidate, ...], ...]:
    """将待分类的非标准标题病程分块脱敏构造。"""
    if not candidates:
        return ()
    chunks: list[tuple[CopySpecialFormCandidate, ...]] = []
    for start in range(0, len(candidates), MAX_DOCS_PER_CHUNK):
        slice_rows = candidates[start : start + MAX_DOCS_PER_CHUNK]
        chunk_docs: list[CopySpecialFormCandidate] = []
        for local_i, (row_index, row) in enumerate(slice_rows, 1):
            raw_title = _clean(row.get("document_title"))
            raw_body = _clean(row.get("record_content") or row.get("content"))
            redacted_title = redact_luxian_0609_patient_privacy(raw_title)[:100]
            redacted_body = redact_luxian_0609_patient_privacy(raw_body)
            if len(redacted_body) > MAX_DOC_CHARS:
                redacted_body = redacted_body[:MAX_DOC_CHARS]
            chunk_docs.append(
                CopySpecialFormCandidate(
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


def build_special_form_classification_prompt(
    chunk: Sequence[CopySpecialFormCandidate],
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
        "你是医院临床病历质控语义分类助手。当前任务为核查“不合理复制病历”（LX0609-12-01-02），"
        "需要从混杂在日常病程表中的非标准标题文书里，区分哪些属于**普通日常病程记录**，"
        "哪些属于**独立专项表单/操作/检查/危急值/评估记录**（因属固定格式专项文书，不应混入普通病程复制比对）。\n"
        "请逐篇审阅下方 documents，对每篇文书返回严格 JSON：\n"
        "1. form_kind=\"ordinary_course_record\"（普通日常病程记录）：\n"
        "   - 经治/主管医师日常查房、病情观察、生命体征/症状/查体/检验复查随访、诊疗计划调整，或夜间发热/低血糖/尿少等临时病情变化处置病程；\n"
        "   - 即使标题写作“病程记录”“记录”“日常病程记录（危急值）”“日常病程记录（抗生素）”或为空，只要正文主体是常规日常查房或病情演变观察记录，必须判为 ordinary_course_record，不得因正文顺带提及检查、危急值或用药就判为专项表单。\n"
        "2. form_kind=\"special_form_record\"（独立专项表单/操作/检查/危急值/评估记录）：\n"
        "   - 有创操作或床旁专科检查记录（如纤支镜/纤维支气管镜检查及肺泡灌洗、气管插管、经皮气管切开、中心静脉/股静脉/胸腹腔穿刺置管、清创缝合、胃肠镜检查等）；\n"
        "   - 独立危急值记录/危急值处理/危急值处置专篇表单；\n"
        "   - 独立输血前评估、输血后评价/效果评估表单；\n"
        "   - 独立专项用药使用记录表单（如单纯 PPI 使用记录、抗生素专项使用记录、长期医嘱表单）；\n"
        "   - 单纯医患沟通/谈话/知情告知签字表单。\n"
        "3. form_kind=\"uncertain\"：正文过短或信息不足以可靠区分（宁可保守，不得猜测排除）。\n"
        "4. 当返回 special_form_record 时，evidence_quote 必须从该文书的 title 或 content 中原样连续截取"
        "能直接证明其为独立专项表单的关键短语（至少3个字）；否则留空。\n\n"
        f"待分类文书：\n{body}\n\n"
        '请只返回严格 JSON：{"results": [{"doc_id": "D1", "form_kind": "ordinary_course_record|special_form_record|uncertain", "evidence_quote": "原文片段或空"}]}'
    )


def special_form_classification_response_format(
    chunk: Sequence[CopySpecialFormCandidate],
) -> dict[str, Any]:
    doc_ids = [doc.slot_id for doc in chunk]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_copy_special_course_form_classification",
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
                            "required": ["doc_id", "form_kind", "evidence_quote"],
                            "properties": {
                                "doc_id": {"type": "string", "enum": doc_ids},
                                "form_kind": {
                                    "type": "string",
                                    "enum": [
                                        "ordinary_course_record",
                                        "special_form_record",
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


def validate_special_form_classification_payload(
    chunk: Sequence[CopySpecialFormCandidate],
    raw_payload: Mapping[str, Any] | None,
) -> frozenset[int]:
    """Python 硬边界校验：唯一槽位、标准标题保护、原文逐字命中；异常全部 fail-closed 保留。"""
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
        if entry.get("form_kind") != "special_form_record":
            continue
        quote = entry.get("evidence_quote")
        if not isinstance(quote, str):
            continue
        doc = docs_by_id[doc_id]
        # 显式标准日常病程标题绝不通过模型排除。
        if doc.raw_title in CANONICAL_ORDINARY_DAILY_TITLES:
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
    api_time = (
        float(
            response.get("_api_time")
            or response.get("api_time")
            or response.get("response_time")
            or 0.0
        )
        if isinstance(response, Mapping)
        else 0.0
    )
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


async def classify_special_course_forms_for_copy(
    candidates: Sequence[tuple[int, Mapping[str, Any]]],
    *,
    llm_client: Any,
) -> CopySpecialFormClassificationResult:
    """对非标准标题的日常病程候选执行兜底 LLM 专项表单分类，返回确定可排除的行索引。"""
    if not candidates or llm_client is None:
        return CopySpecialFormClassificationResult()
    chunks = build_special_form_classification_chunks(candidates)
    if not chunks:
        return CopySpecialFormClassificationResult()

    excluded: set[int] = set()
    calls = prompt_tokens = completion_tokens = total_tokens = 0
    api_time = 0.0
    for chunk in chunks:
        calls += 1
        prompt = build_special_form_classification_prompt(chunk)
        response_format = special_form_classification_response_format(chunk)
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
            return CopySpecialFormClassificationResult(
                special_form_indices=frozenset(),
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
                return SpecialFormClassificationResult(
                    excluded_indices=frozenset(),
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
            excluded.update(validate_special_form_classification_payload(chunk, parsed))

    return CopySpecialFormClassificationResult(
        special_form_indices=frozenset(excluded),
        llm_call_count=calls,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        api_time=api_time,
    )
