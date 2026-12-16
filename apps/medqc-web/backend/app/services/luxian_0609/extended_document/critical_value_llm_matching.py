"""LX0609-06-04-01 / 06-04-02 危急值病程处置 LLM 语义匹配与程序硬边界校验。

显式主键快路径（无 PL/PH 危急值、或全部危急值事件均由 crisis_value_record 显式 report_id/test_id 解决）零模型调用；
仅当存在尚未由显式主键绑定的 PL/PH 危急值事件、且报告后 24 小时内存在有效可用病历文书
（危急值记录/处理记录、日常病程、上级查房、首次病程、抢救记录）时，由 LLM 负责临床语义匹配，
Python 仅守硬边界：
1. 绝不覆盖已有显式 report_id/test_id 绑定或主键冲突；
2. 仅接受经 usable_documents 放行、非模板占位、具备唯一有效 record_time/record_datetime 的文书；
3. 严格时间因果边界：文书书写时间必须在 [report_time, report_time + 24h] 内（复用 effective_disposition_elapsed_seconds）；
4. 引文逐字命中原文（NFKC 去空白子串核验），杜绝幻觉编造；
5. 模型未提供、输出非法或调用异常时严格 fail-closed 保留原待核状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import re
from typing import Any, Mapping, Sequence
import unicodedata

from ..extended_document_critical_value import (
    CriticalValueItem,
    effective_disposition_elapsed_seconds,
)
from ..llm_prompt_privacy import redact_luxian_0609_patient_privacy
from ..structured_output import structured_output_kwargs
from .shared import _clean


MATCH_WINDOW_SECONDS = 24 * 3600
MAX_EVENTS_PER_CHUNK = 10
MAX_DOC_CHARS = 4000
MIN_QUOTE_NORM_LEN = 4


def _normalize_for_match(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("－", "-")


@dataclass(frozen=True)
class CriticalValueEventCandidate:
    slot_id: str
    event_key: str
    report_time: datetime
    items: tuple[dict[str, str], ...]
    candidate_doc_ids: tuple[str, ...]


@dataclass(frozen=True)
class CriticalValueDocCandidate:
    slot_id: str
    ref: str
    source_key: str
    stamp: datetime
    title: str
    raw_body: str
    redacted_body: str
    notice_clock: str | None = None


@dataclass(frozen=True)
class CriticalValueMatchingChunk:
    events: tuple[CriticalValueEventCandidate, ...]
    docs: tuple[CriticalValueDocCandidate, ...]


@dataclass(frozen=True)
class CriticalValueMatchDecision:
    event_key: str
    status: str  # "matched" | "ambiguous"
    doc: CriticalValueDocCandidate | None = None
    report_time: datetime | None = None


def build_critical_value_matching_chunks(
    *,
    unmatched_events: Sequence[tuple[str, datetime, Sequence[tuple[Mapping[str, Any], CriticalValueItem]]]],
    candidate_docs: Sequence[tuple[str, str, datetime, str, str, str | None]],
) -> tuple[CriticalValueMatchingChunk, ...]:
    """为未由显式主键解决的危急值事件按 24 小时窗构造分块 LLM 匹配计划。

    unmatched_events: [(event_key, report_time, [(lab_row, item), ...]), ...]
    candidate_docs: [(source_key, ref, stamp, title, raw_body, notice_clock), ...]
    """
    if not unmatched_events or not candidate_docs:
        return ()

    # 先按每事件筛选报告后 24 小时内的候选文书；无任何窗内文书的事件不浪费模型调用。
    active_events: list[tuple[str, datetime, tuple[dict[str, str], ...], list[int]]] = []
    for event_key, report_time, pairs in unmatched_events:
        doc_indices: list[int] = []
        for doc_idx, (_src, _ref, stamp, _title, _body, _notice) in enumerate(candidate_docs):
            elapsed = effective_disposition_elapsed_seconds(stamp, report_time)
            if elapsed is not None and elapsed <= MATCH_WINDOW_SECONDS:
                doc_indices.append(doc_idx)
        if not doc_indices:
            continue
        item_summaries: list[dict[str, str]] = []
        seen_items: set[tuple[str, str, str]] = set()
        for row, item in pairs:
            name = _clean(item.item_name or row.get("item_name") or row.get("item_code"))
            result = _clean(row.get("result_value") or row.get("result"))
            unit = _clean(row.get("unit"))
            flag = _clean(item.display_flag)
            sig = (name, result, flag)
            if sig in seen_items:
                continue
            seen_items.add(sig)
            item_summaries.append(
                {
                    "item_name": redact_luxian_0609_patient_privacy(name)[:100],
                    "result": redact_luxian_0609_patient_privacy(result)[:80],
                    "unit": unit[:30],
                    "flag": flag[:16],
                }
            )
        active_events.append((event_key, report_time, tuple(item_summaries), doc_indices))

    if not active_events:
        return ()

    chunks: list[CriticalValueMatchingChunk] = []
    for start in range(0, len(active_events), MAX_EVENTS_PER_CHUNK):
        slice_events = active_events[start : start + MAX_EVENTS_PER_CHUNK]
        used_doc_indices = sorted({idx for _, _, _, d_ids in slice_events for idx in d_ids})
        doc_idx_to_slot: dict[int, str] = {}
        chunk_docs: list[CriticalValueDocCandidate] = []
        for local_i, global_idx in enumerate(used_doc_indices, 1):
            src, ref, stamp, title, raw_body, notice_clock = candidate_docs[global_idx]
            slot = f"D{local_i}"
            doc_idx_to_slot[global_idx] = slot
            redacted = redact_luxian_0609_patient_privacy(raw_body)
            if len(redacted) > MAX_DOC_CHARS:
                redacted = redacted[:MAX_DOC_CHARS]
            chunk_docs.append(
                CriticalValueDocCandidate(
                    slot_id=slot,
                    ref=ref,
                    source_key=src,
                    stamp=stamp,
                    title=redact_luxian_0609_patient_privacy(title)[:80],
                    raw_body=raw_body,
                    redacted_body=redacted,
                    notice_clock=notice_clock,
                )
            )
        chunk_events: list[CriticalValueEventCandidate] = []
        for local_e, (event_key, report_time, item_summaries, d_ids) in enumerate(slice_events, 1):
            chunk_events.append(
                CriticalValueEventCandidate(
                    slot_id=f"E{local_e}",
                    event_key=event_key,
                    report_time=report_time,
                    items=item_summaries,
                    candidate_doc_ids=tuple(doc_idx_to_slot[idx] for idx in d_ids),
                )
            )
        chunks.append(CriticalValueMatchingChunk(events=tuple(chunk_events), docs=tuple(chunk_docs)))
    return tuple(chunks)


def build_critical_value_matching_prompt(chunk: CriticalValueMatchingChunk) -> str:
    events_payload = [
        {
            "event_id": ev.slot_id,
            "report_time": ev.report_time.isoformat(sep=" "),
            "critical_items": list(ev.items),
            "candidate_doc_ids": list(ev.candidate_doc_ids),
        }
        for ev in chunk.events
    ]
    docs_payload = [
        {
            "doc_id": doc.slot_id,
            "source": doc.source_key,
            "record_time": doc.stamp.isoformat(sep=" "),
            "title": doc.title,
            "content": doc.redacted_body,
        }
        for doc in chunk.docs
    ]
    body = json.dumps({"events": events_payload, "documents": docs_payload}, ensure_ascii=False, indent=2)
    return (
        "你是医院临床病历质控语义核对助手。请逐个核对下方检验危急值事件（events），"
        "从各事件允许引用的报告后 24 小时内候选病历文书（candidate_doc_ids）中，"
        "找出**最早一篇**实际记录并评估或处置了该次危急值的文书，只输出严格 JSON：\n"
        "1. 有效记录范围：危急值处理记录、危急值记录、日常病程、上级查房记录、首次病程、抢救记录均可；"
        "允许临床标准同义表达与缩写（如钾离子/血钾/K+、二氧化碳分压/pCO2、氧分压/pO2、血小板/PLT、"
        "活化部分凝血活酶时间/APTT、pH/酸中毒、游离钙/Ca2+等），以及换行、标点或单位格式差异。\n"
        "2. 严格区分项目与数值：\n"
        "   - 绝不能把不同检验项目互相匹配（如血钠/血糖/胸水白细胞/培养阳性/影像危急值不能匹配血钾或血气）；\n"
        "   - 若文书明确写出了该检验项的具体数值且与本次危急值结果明显不一致（如报告血钾 2.8 而文书写血钾 2.7），不得匹配。\n"
        "3. 允许一文处理多个相邻危急值：若同一篇文书明确同时记录并处理了多个相邻危急值事件（例如同时记录血气 pH/pCO2 与血钾危急值），"
        "可分别匹配该文书，并为每个事件摘录对应的原文片段。\n"
        "4. 多份同项目同数值报告歧义：若两份相邻危急值报告的项目与数值完全相同，且文书内容和时间无法区分指向哪一份报告，"
        "对无法区分的事件返回 status=\"ambiguous\"。\n"
        "5. 若候选文书中没有记录该危急值，或仅为空泛计划/未查/无关内容，返回 status=\"not_found\"（doc_id 与 evidence_quote 留空）。\n"
        "6. 返回 status=\"matched\" 时：doc_id 必须在该事件的 candidate_doc_ids 列表内，且优先选择书写时间（record_time）最早的一篇；"
        "evidence_quote 必须从该文书 content 中原样连续截取（包含对应危急项目及异常/处理表述）。\n\n"
        f"待核对材料：\n{body}\n\n"
        '请只返回严格 JSON：{"results": [{"event_id": "E1", "status": "matched|not_found|ambiguous", "doc_id": "D1或空", "evidence_quote": "连续原文摘录或空"}]}'
    )


def critical_value_matching_response_format(chunk: CriticalValueMatchingChunk) -> dict[str, Any]:
    event_ids = [ev.slot_id for ev in chunk.events]
    doc_ids = ["", *(doc.slot_id for doc in chunk.docs)]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_critical_value_course_matching",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["results"],
                "properties": {
                    "results": {
                        "type": "array",
                        "maxItems": len(event_ids),
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["event_id", "status", "doc_id", "evidence_quote"],
                            "properties": {
                                "event_id": {"type": "string", "enum": event_ids},
                                "status": {"type": "string", "enum": ["matched", "not_found", "ambiguous"]},
                                "doc_id": {"type": "string", "enum": doc_ids},
                                "evidence_quote": {"type": "string", "maxLength": 400},
                            },
                        },
                    }
                },
            },
        },
    }


def validate_critical_value_chunk_payload(
    chunk: CriticalValueMatchingChunk,
    raw_payload: Mapping[str, Any] | None,
) -> tuple[CriticalValueMatchDecision, ...]:
    """Python 硬边界校验：候选窗归属、时间因果、原文逐字命中、去重防冲突。"""
    if not isinstance(raw_payload, Mapping):
        return ()
    raw_results = raw_payload.get("results")
    if not isinstance(raw_results, list):
        return ()

    events_by_id = {ev.slot_id: ev for ev in chunk.events}
    docs_by_id = {doc.slot_id: doc for doc in chunk.docs}

    # 同一 event_id 若重复出现则整体拒收该事件（fail-closed）。
    entries_by_event: dict[str, list[Mapping[str, Any]]] = {}
    for entry in raw_results:
        if not isinstance(entry, Mapping):
            continue
        eid = entry.get("event_id")
        if isinstance(eid, str) and eid in events_by_id:
            entries_by_event.setdefault(eid, []).append(entry)

    decisions: list[CriticalValueMatchDecision] = []
    for eid, entries in entries_by_event.items():
        if len(entries) != 1:
            continue
        entry = entries[0]
        ev = events_by_id[eid]
        status = entry.get("status")
        if status == "ambiguous":
            decisions.append(CriticalValueMatchDecision(event_key=ev.event_key, status="ambiguous", report_time=ev.report_time))
            continue
        if status != "matched":
            continue
        doc_id = entry.get("doc_id")
        quote = entry.get("evidence_quote")
        if not (isinstance(doc_id, str) and isinstance(quote, str)):
            continue
        if doc_id not in ev.candidate_doc_ids or doc_id not in docs_by_id:
            continue
        doc = docs_by_id[doc_id]
        # 二次复验时间因果硬边界（0 <= elapsed <= 24h）
        elapsed = effective_disposition_elapsed_seconds(doc.stamp, ev.report_time)
        if elapsed is None or elapsed > MATCH_WINDOW_SECONDS:
            continue
        # 原文逐字命中硬边界
        norm_quote = _normalize_for_match(quote)
        if len(norm_quote) < MIN_QUOTE_NORM_LEN or norm_quote not in _normalize_for_match(doc.raw_body):
            continue
        decisions.append(
            CriticalValueMatchDecision(
                event_key=ev.event_key,
                status="matched",
                doc=doc,
                report_time=ev.report_time,
            )
        )
    return tuple(decisions)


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


async def run_critical_value_llm_matching(
    chunks: Sequence[CriticalValueMatchingChunk],
    llm_client: Any,
) -> tuple[tuple[CriticalValueMatchDecision, ...], int, int, int, int, float]:
    """逐块执行危急值 LLM 语义匹配并做硬边界校验，返回 (decisions, calls, prompt_tok, comp_tok, total_tok, api_time)。"""
    if not chunks or llm_client is None:
        return (), 0, 0, 0, 0, 0.0
    all_decisions: list[CriticalValueMatchDecision] = []
    calls = prompt_tokens = completion_tokens = total_tokens = 0
    api_time = 0.0
    for chunk in chunks:
        calls += 1
        prompt = build_critical_value_matching_prompt(chunk)
        response_format = critical_value_matching_response_format(chunk)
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
        except Exception as error:  # noqa: BLE001
            from ...llm_token_budget import is_budget_error
            from ..llm_prompt_privacy import is_luxian_0609_privacy_block

            if is_luxian_0609_privacy_block(error) or is_budget_error(error):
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
            all_decisions.extend(validate_critical_value_chunk_payload(chunk, parsed))
    return tuple(all_decisions), calls, prompt_tokens, completion_tokens, total_tokens, api_time
