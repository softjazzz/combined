"""LX0609-10-02-01 / 10-02-02 转科事件与转入/转出文书的兜底 LLM 语义关联与硬边界校验。

遵循「结构化快路径（0 调用）+ 兜底 LLM 语义 + Python 守硬边界」：
- 仅在确定性转科关联返回 ``association_failed`` 且提供 ``llm_client`` 时触发；
- 提示词输入经 ``redact_luxian_0609_patient_privacy`` 脱敏，输出受严格 JSON Schema 约束；
- Python 强制守住确定性硬边界：
  1. 全量覆盖全部候选转科医嘱（不遗漏、不重复）；
  2. 医嘱覆盖/改派（``superseded_order``）仅允许在 30 分钟短窗内、中间无转入/转出文书、
     且替代医嘱已匹配文书并用逐字原文引文证明实际转科路径时成立；
  3. 转入/转出文书严格一对一唯一归属（不同事件不得复用同一文书）；
  4. 严格时间因果边界（转入记录 >= 医嘱时刻；转出记录 >= 医嘱时刻 - 24h）及原文逐字 quote 定位；
  5. 模型不可用、调用异常或输出校验不通过时严格 fail-closed，保留原 ``association_failed``。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import re
from typing import Any, Mapping, Sequence
import unicodedata

from ..basic_timeliness_facts import parse_authoritative_date, parse_authoritative_datetime
from ..llm_prompt_privacy import redact_luxian_0609_patient_privacy
from ..source_evidence_reader import authoritative_document_time_value
from ..structured_output import structured_output_kwargs, supports_strict_json_schema
from .shared import _clean


MAX_SUPERSEDED_ORDER_GAP = timedelta(minutes=30)
EARLY_TRANSFER_OUT_WINDOW = timedelta(hours=24)
MAX_DOC_EXCERPT_CHARS = 1800
MIN_QUOTE_NORM_LEN = 4


def _normalize_for_match(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).replace("－", "-")


def _doc_raw_text(row: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in (
        "document_title",
        "transferout_department",
        "transferin_department",
        "transfer_purpose",
        "record_content",
        "content",
        "treatment_course",
        "transfer_treatment_plan",
    ):
        value = _clean(row.get(key))
        if value and value not in parts:
            parts.append(value)
    return "\n".join(parts)


def _doc_excerpt(row: Mapping[str, Any]) -> str:
    """提取转科文书的脱敏摘要，保留首段转科路径与尾部转科目的/计划。"""
    raw = _clean(row.get("record_content") or row.get("content"))
    purpose = _clean(row.get("transfer_purpose"))
    plan = _clean(row.get("transfer_treatment_plan"))
    if len(raw) <= MAX_DOC_EXCERPT_CHARS:
        body = raw
    else:
        head = raw[:1100]
        tail = raw[-600:]
        body = f"{head}\n...\n{tail}"
    extras = []
    if purpose and purpose not in body:
        extras.append(f"转科目的：{purpose}")
    if plan and plan not in body:
        extras.append(f"转科诊疗计划：{plan[:300]}")
    combined = "\n".join([body, *extras]).strip()
    return redact_luxian_0609_patient_privacy(combined)


@dataclass(frozen=True)
class TransferOrderSlot:
    slot_id: str
    order_time: datetime
    order_name: str
    target_department: str
    row: Mapping[str, Any]


@dataclass(frozen=True)
class TransferDocSlot:
    slot_id: str
    kind: str  # "transfer_in" | "transfer_out"
    record_time: datetime | None
    transfer_date_raw: Any
    title: str
    in_dept: str
    out_dept: str
    raw_text: str
    redacted_excerpt: str
    row: Mapping[str, Any]


@dataclass(frozen=True)
class TransferAssociationInput:
    orders: tuple[TransferOrderSlot, ...]
    transfer_ins: tuple[TransferDocSlot, ...]
    transfer_outs: tuple[TransferDocSlot, ...]


@dataclass(frozen=True)
class TransferEventAssociation:
    order: TransferOrderSlot
    transfer_in: TransferDocSlot | None
    transfer_out: TransferDocSlot | None
    superseded_orders: tuple[TransferOrderSlot, ...] = ()


@dataclass(frozen=True)
class TransferAssociationPlan:
    events: tuple[TransferEventAssociation, ...]


@dataclass(frozen=True)
class TransferLlmAssociationResult:
    plan: TransferAssociationPlan | None
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0


def build_transfer_association_input(
    *,
    ordered_orders: Sequence[tuple[datetime, str, Mapping[str, Any]]],
    transfer_in_rows: Sequence[Mapping[str, Any]],
    transfer_out_rows: Sequence[Mapping[str, Any]],
) -> TransferAssociationInput | None:
    if not ordered_orders:
        return None
    order_slots = tuple(
        TransferOrderSlot(
            slot_id=f"O{index}",
            order_time=moment,
            order_name=redact_luxian_0609_patient_privacy(
                _clean(row.get("order_name") or row.get("record_content"))
            )[:120],
            target_department=redact_luxian_0609_patient_privacy(target)[:80],
            row=row,
        )
        for index, (moment, target, row) in enumerate(ordered_orders, start=1)
    )
    in_slots = tuple(
        TransferDocSlot(
            slot_id=f"I{index}",
            kind="transfer_in",
            record_time=parse_authoritative_datetime(authoritative_document_time_value(row)),
            transfer_date_raw=row.get("transfer_date"),
            title=redact_luxian_0609_patient_privacy(_clean(row.get("document_title")))[:80],
            in_dept=redact_luxian_0609_patient_privacy(_clean(row.get("transferin_department")))[:80],
            out_dept=redact_luxian_0609_patient_privacy(_clean(row.get("transferout_department")))[:80],
            raw_text=_doc_raw_text(row),
            redacted_excerpt=_doc_excerpt(row),
            row=row,
        )
        for index, row in enumerate(transfer_in_rows, start=1)
    )
    out_slots = tuple(
        TransferDocSlot(
            slot_id=f"U{index}",
            kind="transfer_out",
            record_time=parse_authoritative_datetime(authoritative_document_time_value(row)),
            transfer_date_raw=row.get("transfer_date"),
            title=redact_luxian_0609_patient_privacy(_clean(row.get("document_title")))[:80],
            in_dept=redact_luxian_0609_patient_privacy(_clean(row.get("transferin_department")))[:80],
            out_dept=redact_luxian_0609_patient_privacy(_clean(row.get("transferout_department")))[:80],
            raw_text=_doc_raw_text(row),
            redacted_excerpt=_doc_excerpt(row),
            row=row,
        )
        for index, row in enumerate(transfer_out_rows, start=1)
    )
    return TransferAssociationInput(
        orders=order_slots,
        transfer_ins=in_slots,
        transfer_outs=out_slots,
    )


def build_transfer_association_prompt(data: TransferAssociationInput) -> str:
    payload = {
        "orders": [
            {
                "order_slot": item.slot_id,
                "order_time": item.order_time.isoformat(sep=" "),
                "order_name": item.order_name,
                "target_department": item.target_department,
            }
            for item in data.orders
        ],
        "transfer_in_docs": [
            {
                "doc_slot": doc.slot_id,
                "record_time": doc.record_time.isoformat(sep=" ") if doc.record_time else None,
                "title": doc.title,
                "transferin_department": doc.in_dept,
                "transferout_department": doc.out_dept,
                "excerpt": doc.redacted_excerpt,
            }
            for doc in data.transfer_ins
        ],
        "transfer_out_docs": [
            {
                "doc_slot": doc.slot_id,
                "record_time": doc.record_time.isoformat(sep=" ") if doc.record_time else None,
                "title": doc.title,
                "transferin_department": doc.in_dept,
                "transferout_department": doc.out_dept,
                "excerpt": doc.redacted_excerpt,
            }
            for doc in data.transfer_outs
        ],
    }
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    return (
        "你是医院病历质控中的转科事件与文书语义关联核对器。请结合下方转科医嘱（orders）与候选转入记录（transfer_in_docs）、"
        "转出记录（transfer_out_docs），完成逐条转科医嘱的语义归属，只输出严格 JSON：\n"
        "1. 识别院内同科别名或全称/简称（例如“ICU”与“重症医学科（ICU）”、“外二科”与“普通外科/普外科”等），"
        "依据文书正文中的实际转出科室、转入科室、转科原因与时间线判断每份文书归属哪一次转科事件。\n"
        "2. 识别短时间内被覆盖/改派的转科医嘱：仅当两条转科医嘱相隔很短（30分钟内）、中间无任何转科文书、"
        "且实际转入/转出文书明确记载患者直接由原科室转入后一条医嘱的目标科室（说明前一条医嘱未执行即被改派）时，"
        "前一条标 disposition=\"superseded_order\"、superseded_by_order_slot 填后一条医嘱编号，"
        "并在 superseded_evidence_quote 中原样截取后一条医嘱对应文书中证明实际转科路径的连续原文。\n"
        "3. 若两次转科是真实发生的两次不同转科（即使同一天内相隔数小时，如先转外科手术、术后再转ICU，或次日由ICU转回外科），"
        "必须各自标为 disposition=\"effective_event\"，绝不能合并。\n"
        "4. 每份转入文书（I*）和每份转出文书（U*）至多只能归属一个 effective_event，严禁跨事件复用同一文书；"
        "若某次真实转科事件在给定候选中缺少对应转入记录或转出记录，对应槽位必须留空字符串 \"\"，不得把其他次转科的文书硬配给它。\n"
        "5. 凡匹配了 transfer_in_slot 或 transfer_out_slot，必须在对应的 transfer_in_quote / transfer_out_quote "
        "中从该文书 excerpt 原样连续截取一段证明该次转科归属的原文（至少4个非空白字符）。\n"
        "6. orders 数组必须按原顺序覆盖每一条输入医嘱恰好一次。\n\n"
        f"待核对材料：\n{body}\n\n"
        '请只输出严格 JSON：{"orders":[{"order_slot":"O1","disposition":"effective_event|superseded_order",'
        '"superseded_by_order_slot":"","superseded_evidence_quote":"","transfer_in_slot":"","transfer_in_quote":"",'
        '"transfer_out_slot":"","transfer_out_quote":""}]}'
    )


def transfer_association_response_format(data: TransferAssociationInput) -> dict[str, Any]:
    order_ids = [item.slot_id for item in data.orders]
    in_ids = ["", *(doc.slot_id for doc in data.transfer_ins)]
    out_ids = ["", *(doc.slot_id for doc in data.transfer_outs)]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "luxian_0609_transfer_event_association",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["orders"],
                "properties": {
                    "orders": {
                        "type": "array",
                        "minItems": len(order_ids),
                        "maxItems": len(order_ids),
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": [
                                "order_slot",
                                "disposition",
                                "superseded_by_order_slot",
                                "superseded_evidence_quote",
                                "transfer_in_slot",
                                "transfer_in_quote",
                                "transfer_out_slot",
                                "transfer_out_quote",
                            ],
                            "properties": {
                                "order_slot": {"type": "string", "enum": order_ids},
                                "disposition": {
                                    "type": "string",
                                    "enum": ["effective_event", "superseded_order"],
                                },
                                "superseded_by_order_slot": {
                                    "type": "string",
                                    "enum": ["", *order_ids],
                                },
                                "superseded_evidence_quote": {"type": "string", "maxLength": 300},
                                "transfer_in_slot": {"type": "string", "enum": in_ids},
                                "transfer_in_quote": {"type": "string", "maxLength": 300},
                                "transfer_out_slot": {"type": "string", "enum": out_ids},
                                "transfer_out_quote": {"type": "string", "maxLength": 300},
                            },
                        },
                    }
                },
            },
        },
    }


def _quote_grounded(quote: Any, doc: TransferDocSlot) -> bool:
    if not isinstance(quote, str):
        return False
    norm_quote = _normalize_for_match(quote)
    if len(norm_quote) < MIN_QUOTE_NORM_LEN:
        return False
    return norm_quote in _normalize_for_match(doc.raw_text)


def _transfer_date_value(raw: Any):
    dt = parse_authoritative_datetime(raw)
    return dt.date() if dt is not None else parse_authoritative_date(raw)


def _doc_causally_compatible(doc: TransferDocSlot, *, order_time: datetime) -> bool:
    if doc.record_time is None:
        return False
    tdate = _transfer_date_value(doc.transfer_date_raw)
    if tdate is not None:
        if tdate < order_time.date() or tdate > (order_time + timedelta(hours=24)).date():
            return False
        if doc.kind == "transfer_in" and doc.record_time.date() < tdate:
            return False
    if doc.kind == "transfer_in":
        return doc.record_time >= order_time
    # 转出记录允许在转科医嘱前不超过 24 小时提前书写。
    return doc.record_time >= order_time - EARLY_TRANSFER_OUT_WINDOW


def validate_transfer_association_payload(
    data: TransferAssociationInput,
    raw_payload: Mapping[str, Any] | None,
) -> TransferAssociationPlan | None:
    """Python 确定性硬边界校验；任一边界不满足均返回 None（fail-closed）。"""
    if not isinstance(raw_payload, Mapping):
        return None
    raw_orders = raw_payload.get("orders")
    if not isinstance(raw_orders, list) or len(raw_orders) != len(data.orders):
        return None

    orders_by_id = {item.slot_id: item for item in data.orders}
    ins_by_id = {doc.slot_id: doc for doc in data.transfer_ins}
    outs_by_id = {doc.slot_id: doc for doc in data.transfer_outs}

    entries_by_id: dict[str, Mapping[str, Any]] = {}
    for entry in raw_orders:
        if not isinstance(entry, Mapping):
            return None
        slot_id = entry.get("order_slot")
        if not isinstance(slot_id, str) or slot_id not in orders_by_id or slot_id in entries_by_id:
            return None
        entries_by_id[slot_id] = entry

    if set(entries_by_id) != set(orders_by_id):
        return None

    used_in_ids: set[str] = set()
    used_out_ids: set[str] = set()
    effective_docs_by_order: dict[str, tuple[TransferDocSlot | None, TransferDocSlot | None]] = {}
    superseded_by_target: dict[str, list[TransferOrderSlot]] = {}

    # 第一遍：校验所有 effective_event 的一对一文书归属、时间因果与逐字引文。
    for order_slot in data.orders:
        entry = entries_by_id[order_slot.slot_id]
        disposition = entry.get("disposition")
        if disposition not in {"effective_event", "superseded_order"}:
            return None
        if disposition != "effective_event":
            continue
        if _clean(entry.get("superseded_by_order_slot")):
            return None
        in_slot_id = entry.get("transfer_in_slot")
        out_slot_id = entry.get("transfer_out_slot")
        if not isinstance(in_slot_id, str) or not isinstance(out_slot_id, str):
            return None

        matched_in: TransferDocSlot | None = None
        if in_slot_id:
            if in_slot_id not in ins_by_id or in_slot_id in used_in_ids:
                return None
            cand_in = ins_by_id[in_slot_id]
            if not _doc_causally_compatible(cand_in, order_time=order_slot.order_time):
                return None
            if not _quote_grounded(entry.get("transfer_in_quote"), cand_in):
                return None
            used_in_ids.add(in_slot_id)
            matched_in = cand_in

        matched_out: TransferDocSlot | None = None
        if out_slot_id:
            if out_slot_id not in outs_by_id or out_slot_id in used_out_ids:
                return None
            cand_out = outs_by_id[out_slot_id]
            if not _doc_causally_compatible(cand_out, order_time=order_slot.order_time):
                return None
            if not _quote_grounded(entry.get("transfer_out_quote"), cand_out):
                return None
            used_out_ids.add(out_slot_id)
            matched_out = cand_out

        effective_docs_by_order[order_slot.slot_id] = (matched_in, matched_out)

    if not effective_docs_by_order:
        return None

    # 第二遍：校验 superseded_order 硬边界（30分钟短窗、无中间文书、替代医嘱文书逐字引文证实）。
    all_doc_times = tuple(
        doc.record_time
        for doc in (*data.transfer_ins, *data.transfer_outs)
        if doc.record_time is not None
    )
    for order_slot in data.orders:
        entry = entries_by_id[order_slot.slot_id]
        if entry.get("disposition") != "superseded_order":
            continue
        if _clean(entry.get("transfer_in_slot")) or _clean(entry.get("transfer_out_slot")):
            return None
        target_id = entry.get("superseded_by_order_slot")
        if (
            not isinstance(target_id, str)
            or target_id == order_slot.slot_id
            or target_id not in effective_docs_by_order
        ):
            return None
        target_order = orders_by_id[target_id]
        gap = target_order.order_time - order_slot.order_time
        if gap < timedelta(0) or gap > MAX_SUPERSEDED_ORDER_GAP:
            return None
        # 两条医嘱之间不得出现任何转入或转出记录。
        if any(order_slot.order_time < doc_time < target_order.order_time for doc_time in all_doc_times):
            return None
        target_docs = tuple(doc for doc in effective_docs_by_order[target_id] if doc is not None)
        if not target_docs:
            return None
        sup_quote = entry.get("superseded_evidence_quote")
        if not any(_quote_grounded(sup_quote, doc) for doc in target_docs):
            return None
        superseded_by_target.setdefault(target_id, []).append(order_slot)

    events = tuple(
        TransferEventAssociation(
            order=order_slot,
            transfer_in=effective_docs_by_order[order_slot.slot_id][0],
            transfer_out=effective_docs_by_order[order_slot.slot_id][1],
            superseded_orders=tuple(superseded_by_target.get(order_slot.slot_id, ())),
        )
        for order_slot in data.orders
        if order_slot.slot_id in effective_docs_by_order
    )
    return TransferAssociationPlan(events=events)


def _extract_usage(response: Any) -> tuple[int, int, int, float]:
    usage = response.get("usage") if isinstance(response, Mapping) else None
    if not isinstance(usage, Mapping):
        usage = {}
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    api_time = (
        float(response.get("_api_time") or response.get("api_time") or response.get("response_time") or 0.0)
        if isinstance(response, Mapping)
        else 0.0
    )
    return prompt, completion, total, api_time


def _extract_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, Mapping):
        choices = response.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            message = choices[0].get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str) and message["content"].strip():
                return message["content"]
        for key in ("content", "text", "output_text", "response"):
            val = response.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return ""


async def run_transfer_llm_association(
    *,
    ordered_orders: Sequence[tuple[datetime, str, Mapping[str, Any]]],
    transfer_in_rows: Sequence[Mapping[str, Any]],
    transfer_out_rows: Sequence[Mapping[str, Any]],
    llm_client: Any,
) -> TransferLlmAssociationResult:
    """对确定性关联失败的转科事件调用兜底 LLM 语义关联并做硬边界校验。"""
    if llm_client is None:
        return TransferLlmAssociationResult(plan=None)
    data = build_transfer_association_input(
        ordered_orders=ordered_orders,
        transfer_in_rows=transfer_in_rows,
        transfer_out_rows=transfer_out_rows,
    )
    if data is None:
        return TransferLlmAssociationResult(plan=None)

    prompt = build_transfer_association_prompt(data)
    response_format = transfer_association_response_format(data)
    try:
        if supports_strict_json_schema(llm_client):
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
        return TransferLlmAssociationResult(plan=None, llm_call_count=1)

    prompt_tokens, completion_tokens, total_tokens, api_time = _extract_usage(response)
    raw_text = _extract_text(response).strip()
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I | re.S).strip()
    try:
        parsed = json.loads(raw_text)
    except (TypeError, ValueError):
        return TransferLlmAssociationResult(
            plan=None,
            llm_call_count=1,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            api_time=api_time,
        )
    plan = (
        validate_transfer_association_payload(data, parsed)
        if isinstance(parsed, Mapping)
        else None
    )
    return TransferLlmAssociationResult(
        plan=plan,
        llm_call_count=1,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        api_time=api_time,
    )
