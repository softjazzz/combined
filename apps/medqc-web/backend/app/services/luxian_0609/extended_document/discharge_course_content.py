"""出院诊疗经过：最小语义事实抽取，Python校验引用并形成结果。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import asyncio
import json
import logging
import re
from typing import Any, Mapping, Sequence

import jsonschema

from app.services.material_review import material_review_active
from . import discharge_course_stages as stages
from .transfer_documentation import select_transfer_order_rows
from ..cache_document_source_adapter import matches_document_diagnoses
from ..course_quality.shared import response_json_payload
from ..evidence_material import EvidenceMaterialTruncated, EvidenceMaterialUnavailable
from ...qc_execution_errors import safe_model_output_reason
from ..llm_prompt_privacy import (
    LUXIAN_0609_REDACTION_PLACEHOLDER,
    classify_luxian_0609_llm_call_failure,
    describe_luxian_0609_llm_parse_failure,
    locate_luxian_0609_redacted_quote,
    redact_luxian_0609_patient_privacy,
)
from ..positive_evidence_admission import document_content_integrity_issue, document_validity_issue
from ..early_discharge_semantics import (
    evaluate_08_01_05_treatment_scheme_b,
    has_early_discharge_or_refusal_signal,
    resolve_shared_early_discharge_semantics,
)
from .discharge_documentation import discharge_narrative_issue
from ..structured_output import structured_output_kwargs, unwrap_complete_json_fence

logger = logging.getLogger(__name__)

RULE_ID = "LX0609-08-01-05"
FIELDS = stages.FIELDS
# 用户口径（2026-10-11）：重要住院事件由程序按结构化来源确定，模型只核对出院记录是否提到。
# 每个来源：(事件类型, 重要性依据, 客户可读名称)。
EVENT_SOURCES = {
    "surgery_record": ("surgery", "actual_procedure", "实际手术"),
    "pathology_exam_report": ("test", "diagnostic_basis", "病理结果"),
    "bloodtrans_record": ("treatment", "major_treatment", "输血"),
    "rescue_record": ("treatment", "major_treatment", "抢救"),
    "transfer_out_record": ("change", "major_change", "转科"),
    "transfer_in_record": ("change", "major_change", "转科"),
    "crisis_value_record": ("change", "major_change", "危急值"),
    # 转科优先按正式转科医嘱逐次确定：医嘱写明转入科室，转入/转出文书常只有标题和时间，
    # 且同一次转科会拆成转出、转入两份文书；读不到转科医嘱时才退回文书事件。
    "inpat_nondrug_order": ("change", "major_change", "转科"),
}
TRANSFER_DOCUMENT_SOURCES = ("transfer_out_record", "transfer_in_record")
SOURCES = ("discharge_record", *EVENT_SOURCES, "discharge_record_diagnosis")
# 历史已发布事实曾含病程来源（旧阶段 B），交付校验仍须可读。
PUBLISHED_SOURCES = (*SOURCES, "mr_bloodtrans", "daily_course_record", "senior_course_record")
PROTOCOL_ATTEMPTS = 2
MAX_INPUT_CHARS = 60000
MAX_DOCUMENTS = 80
MAX_PROMPT_CHARS = 180000
BASE_MAX_COMPLETION_TOKENS = 8192
MAX_COMPLETION_TOKENS_CAP = 16384
SCHEMA = stages.VERSION


def _stage_max_completion_tokens(
    stage: str,
    *,
    discharge_count: int,
    event_count: int,
    attempt: int,
    truncated_retry: bool = False,
) -> int:
    """按文书/事件规模合理配置输出预算，不截断原文；截断补核时适度放宽至受控上限。"""
    if stage == "C":
        estimated = 4096 + max(1, discharge_count) * max(1, event_count) * 160
        budget = max(BASE_MAX_COMPLETION_TOKENS, min(MAX_COMPLETION_TOKENS_CAP, estimated))
    else:
        budget = BASE_MAX_COMPLETION_TOKENS
    if truncated_retry or attempt > 0:
        return min(MAX_COMPLETION_TOKENS_CAP, max(budget, 12288 if stage == "A" else MAX_COMPLETION_TOKENS_CAP))
    return budget


def _raw_response_content(response: Any) -> Any:
    if not isinstance(response, Mapping):
        return None
    choices = response.get("choices")
    if isinstance(choices, (list, tuple)) and choices and isinstance(choices[0], Mapping):
        message = choices[0].get("message")
        if isinstance(message, Mapping) and message.get("content") is not None:
            return message.get("content")
    if response.get("content") is not None:
        return response.get("content")
    return response.get("text")


def _extract_stage_payload(response: Any) -> tuple[Any, bool]:
    """返回 (payload, raw_text_empty)。严格解析纯 JSON 或完整闭合 JSON 代码围栏。"""
    raw = _raw_response_content(response)
    if isinstance(raw, Mapping):
        return raw, False
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, True
    if isinstance(raw, str):
        unwrapped = unwrap_complete_json_fence(raw).strip()
        if unwrapped.startswith("{") and unwrapped.endswith("}"):
            try:
                parsed = json.loads(unwrapped)
                if isinstance(parsed, Mapping):
                    return parsed, False
            except (TypeError, ValueError):
                pass
    payload = response_json_payload(response) if isinstance(response, Mapping) else None
    return payload, False


def _record_080105_failure_diagnostics(
    *,
    snapshot: Any,
    execution_stage: str,
    error_subtype: str,
    model_called: bool,
    finish_reason: str = "unknown",
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    http_status: int | None = None,
    validation_codes: tuple[str, ...] = (),
    retry_triggered: bool = False,
    response_truncated: bool = False,
    evidence_verified: bool = False,
) -> None:
    from ...qc_workspace.execution_failure import (
        build_model_failure_diagnostics,
        current_diagnostic_snapshot_hash,
        record_model_failure_diagnostics,
    )

    snap_hash = str(getattr(snapshot, "snapshot_hash", "") or current_diagnostic_snapshot_hash() or "").strip()
    diag = build_model_failure_diagnostics(
        rule_id=RULE_ID,
        execution_stage=execution_stage,
        error_subtype=error_subtype,
        model_called=model_called,
        finish_reason=finish_reason,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        http_status=http_status,
        validation_codes=validation_codes,
        executor_type="llm",
        retry_triggered=retry_triggered,
        response_truncated=response_truncated,
        evidence_verified=evidence_verified,
    )
    if diag is not None:
        record_model_failure_diagnostics(snap_hash, RULE_ID, diag)


@dataclass(frozen=True)
class CourseOutcome:
    state: str
    reason: str
    refs: tuple[str, ...] = ()
    facts: Mapping[str, Any] | None = None
    llm_call_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    api_time: float = 0.0
    positive_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.facts is None:
            object.__setattr__(self, "facts", {
                "verification_kind": "discharge_course_pending", "state": self.state,
            })


def _text(row: Mapping[str, Any], source: str) -> str:
    fields = {
        "discharge_record": ("treatment_course", "record_content", "discharge_condition", "discharge_sympton_condition",
                             "admission_condition", "positive_assist_exam", "condition_transform", "discharge_order"),
        "discharge_record_diagnosis": ("diagnosis_type", "diagnosis_name", "diagnosis_code"),
        "surgery_record": ("surgery_name", "surgery_process", "record_content", "surgery_begin_time", "surgery_end_time"),
        "pathology_exam_report": ("specimen_name", "diagnosis", "microscope_findings", "record_content", "report_datetime"),
        "transfer_out_record": ("document_title", "transferout_department", "transferin_department",
                                "transfer_purpose", "transfer_date", "submit_datetime", "record_content"),
        "transfer_in_record": ("document_title", "transferout_department", "transferin_department",
                               "transfer_purpose", "transfer_date", "submit_datetime", "record_content"),
        "inpat_nondrug_order": ("order_name", "prescribed_datetime"),
        "crisis_value_record": ("document_title", "record_datetime", "dept_name", "record_content"),
    }.get(source, ("document_title", "record_time", "record_content"))
    return "\n".join(f"{key}：{row[key]}" for key in fields if str(row.get(key) or "").strip())


_segments = stages.segments


_PENDING_OR_VOID_PATHOLOGY_STATUSES = frozenset({
    "待报告", "未报告", "暂未回报", "待审核", "草稿", "作废", "已作废", "取消", "已取消", "撤销", "已撤销",
})
_PENDING_PATHOLOGY_TEXT_PATTERN = re.compile(
    r"(?:病理(?:结果)?(?:待|暂未|尚未|未)(?:回报|报告|出|回)|结果待(?:回报|报告|出)|标本已收.*待(?:回报|报告))"
)
_CANCELLED_SURGERY_TEXT_PATTERN = re.compile(
    r"(?:已取消手术|取消手术|手术取消|暂缓手术|终止手术|停手术|未实施|未行手术|未予手术)"
)
_REFUSED_TRANSFUSION_TEXT_PATTERN = re.compile(
    r"(?:未行输血|未输血|未予输血|取消输血|拒绝输血|患者拒绝[^。；;\n]{0,12}输血)"
)


def _discharge_event_cutoff(
    *,
    discharge_rows: Sequence[tuple[Any, Mapping[str, Any]]],
    materials: Any,
    snapshot: Any,
) -> datetime | None:
    """确定出院事件截断上限：取权威出院时间与出院记录完成时间的较晚值，避免对中间窗口自行定口径。"""
    from ..basic_timeliness_facts import parse_authoritative_datetime
    from ..source_evidence_reader import authoritative_document_time_value

    stamps: list[datetime] = []
    for _, row in discharge_rows:
        for key in ("discharge_time", "discharge_datetime"):
            dt = parse_authoritative_datetime(row.get(key))
            if dt is not None:
                stamps.append(dt)
        doc_dt = parse_authoritative_datetime(authoritative_document_time_value(row))
        if doc_dt is not None:
            stamps.append(doc_dt)
    try:
        reg_rows = materials.rows("inpat_registration") if materials.has_source("inpat_registration") else ()
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, ValueError):
        reg_rows = ()
    for row in reg_rows:
        dt = parse_authoritative_datetime(row.get("discharge_datetime") or row.get("discharge_time"))
        if dt is not None:
            stamps.append(dt)
    return max(stamps) if stamps else None


def _event_row(
    row: Mapping[str, Any],
    source: str,
    *,
    discharge_cutoff: datetime | None = None,
) -> bool:
    """排除未回报/出院后才回报的病理，以及明确取消未实施手术和拒绝未输血的非发生事件。"""
    from ..basic_timeliness_facts import parse_authoritative_datetime

    if source == "pathology_exam_report":
        status = str(row.get("report_status") or "").strip()
        if status in _PENDING_OR_VOID_PATHOLOGY_STATUSES:
            return False
        diag = str(row.get("diagnosis") or "").strip()
        micro = str(row.get("microscope_findings") or "").strip()
        body = str(row.get("record_content") or "").strip()
        if not (diag or micro or body):
            return False
        if not diag and not micro and _PENDING_PATHOLOGY_TEXT_PATTERN.search(body):
            return False
        if discharge_cutoff is not None:
            report_dt = parse_authoritative_datetime(row.get("report_datetime"))
            if report_dt is not None and report_dt > discharge_cutoff:
                return False
        return True
    if source == "surgery_record":
        has_performed_time_or_process = any(
            str(row.get(key) or "").strip()
            for key in (
                "surgery_begin_time",
                "surgery_end_time",
                "surgery_begin_datetime",
                "surgery_end_datetime",
                "surgery_process",
                "operation_process",
            )
        )
        body = str(row.get("record_content") or "").strip()
        if not has_performed_time_or_process and body and _CANCELLED_SURGERY_TEXT_PATTERN.search(body):
            return False
        return True
    if source == "bloodtrans_record":
        body = str(row.get("record_content") or "").strip()
        has_volume = bool(str(row.get("transfusion_volume") or "").strip())
        if not has_volume and body and _REFUSED_TRANSFUSION_TEXT_PATTERN.search(body):
            return False
        return True
    return True


_RAPID_TRANSFER_SUPERSEDE_WINDOW = timedelta(minutes=15)
_TRANSFER_IN_CORRELATION_WINDOW = timedelta(hours=2)


def _transfer_order_dest(row: Mapping[str, Any]) -> str:
    name = str(row.get("order_name") or "").strip()
    if name.startswith("转入"):
        return name[2:].strip()
    if name.startswith("转"):
        return name[1:].strip()
    return name


def _filter_superseded_transfer_orders(
    order_rows: list[tuple[Any, Mapping[str, Any]]],
    materials: Any,
    snapshot: Any,
) -> list[tuple[Any, Mapping[str, Any]]]:
    """同一转科时点 15 分钟内连续改开的转科医嘱，若有明确转入科室文书证实后者执行则排除前者。"""
    if len(order_rows) < 2:
        return order_rows
    from ..basic_timeliness_facts import parse_authoritative_datetime
    from ..source_evidence_reader import authoritative_document_time_value

    try:
        transfer_in_rows = [
            row for _, row in materials.document_rows("transfer_in_record", snapshot=snapshot)
        ]
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, ValueError):
        return order_rows
    if not transfer_in_rows:
        return order_rows

    parsed_in: list[tuple[datetime | None, str]] = []
    for row in transfer_in_rows:
        dept = str(row.get("transferin_department") or "").strip()
        if not dept:
            continue
        ts = parse_authoritative_datetime(
            row.get("transfer_date") or authoritative_document_time_value(row)
        )
        parsed_in.append((ts, dept.lower()))
    if not parsed_in:
        return order_rows

    order_meta = [
        (
            parse_authoritative_datetime(row.get("prescribed_datetime") or row.get("order_time")),
            _transfer_order_dest(row).lower(),
        )
        for _, row in order_rows
    ]
    superseded: set[int] = set()
    for i, (t_i, dest_i) in enumerate(order_meta):
        if t_i is None or not dest_i:
            continue
        for j, (t_j, dest_j) in enumerate(order_meta):
            if i == j or t_j is None or not dest_j or dest_i == dest_j:
                continue
            delta = t_j - t_i
            if not (timedelta(0) <= delta <= _RAPID_TRANSFER_SUPERSEDE_WINDOW):
                continue
            later_confirmed = any(
                dest_j in dept and dest_i not in dept
                and (ts is None or (t_i <= ts <= t_j + _TRANSFER_IN_CORRELATION_WINDOW))
                for ts, dept in parsed_in
            )
            earlier_confirmed = any(
                dest_i in dept
                and (ts is None or (t_i - timedelta(minutes=30) <= ts <= t_j + _TRANSFER_IN_CORRELATION_WINDOW))
                for ts, dept in parsed_in
            )
            if later_confirmed and not earlier_confirmed:
                superseded.add(i)
                break
    return [entry for idx, entry in enumerate(order_rows) if idx not in superseded]


def _transfer_order_rows(materials: Any, snapshot: Any) -> list[tuple[Any, Mapping[str, Any]]]:
    """正式转科医嘱（复用 10-02 转科判定的筛选口径）；医嘱不可读时返回空，退回文书事件。"""
    try:
        rows = materials.document_rows("inpat_nondrug_order", snapshot=snapshot)
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, ValueError):
        return []
    selected = {id(row) for row in select_transfer_order_rows([row for _, row in rows])}
    matched = [(ref, row) for ref, row in rows if id(row) in selected]
    return _filter_superseded_transfer_orders(matched, materials, snapshot)


def _is_authoritative_event_row(source: str, row: Mapping[str, Any]) -> bool:
    """确认客观临床事件行具备实质权威依据（防止仅含手术名称的未核实占位行误判为正式遗漏）。"""
    if source == "surgery_record":
        return any(
            str(row.get(key) or "").strip()
            for key in (
                "surgery_begin_time",
                "surgery_end_time",
                "surgery_begin_datetime",
                "surgery_end_datetime",
                "surgery_process",
                "operation_process",
                "record_content",
            )
        )
    return True


def _objective_events(docs: list[dict]) -> list[dict]:
    """程序按结构化来源逐份确定事件；事件坐标为该来源文书全文，重要性依据即其本身。"""
    events = []
    for d in docs:
        if d["source"] not in EVENT_SOURCES:
            continue
        kind, importance, label = EVENT_SOURCES[d["source"]]
        span = {"document_index": d["document_index"], "start": 0, "end": len(d["text"])}
        events.append({"event_id": len(events) + 1, "kind": kind, "label": label, **span,
                       "importance_kind": importance, "importance_refs": [dict(span)],
                       "authoritative_verified": bool(d.get("authoritative_verified", True))})
    return events


def content_state(facts: Mapping[str, Any]) -> str:
    """仅供执行阶段计算结果；交付校验只检查与这一事实组合是否自洽。"""
    states = [c["state"] for c in facts["checks"]]
    states.extend(m["state"] for event in facts["events"] for m in event["matches"])
    if "missing" in states:
        return "non_compliant"
    incomplete = any(v in {"failed", "uncertain"} for v in facts.get("review", {}).get("stages", {}).values())
    return "data_gap" if "uncertain" in states or incomplete else "compliant"


def _derived_discharge_diagnoses_from_parents(
    *,
    materials: Any,
    discharge_rows: list[tuple[Any, Mapping[str, Any]]] | tuple[tuple[Any, Mapping[str, Any]], ...],
    diagnosis_rows: list[tuple[Any, Mapping[str, Any]]] | tuple[tuple[Any, Mapping[str, Any]], ...],
) -> bool:
    """确认诊断子表未独立供给且逐行均可由已绑定的同一冻结出院记录复算。"""
    if not diagnosis_rows:
        return False
    child_scope = materials.scope("discharge_record_diagnosis") if hasattr(materials, "scope") else None
    parent_scope = materials.scope("discharge_record") if hasattr(materials, "scope") else None
    if (
        (child_scope or {}).get("status") not in {"table_missing", "empty_unconfirmed", "empty"}
        or (parent_scope or {}).get("status") not in {"available", "body_empty"}
    ):
        return False
    grouped: dict[int, list[Mapping[str, Any]]] = {}
    for _, row in diagnosis_rows:
        parents = [
            i
            for i, (_, discharge) in enumerate(discharge_rows)
            if row.get("document_id") and row.get("document_id") == discharge.get("document_id")
        ]
        if len(parents) != 1:
            return False
        grouped.setdefault(parents[0], []).append(row)
    return bool(grouped) and all(
        matches_document_diagnoses("discharge_record_diagnosis", discharge_rows[idx][1], child_rows)
        for idx, child_rows in grouped.items()
    )


async def evaluate_discharge_course_content(*, snapshot: Any, materials: Any, llm_client: Any) -> CourseOutcome:
    docs, refs = [], []
    automatic = material_review_active() or (hasattr(materials, "scope") and materials.scope("discharge_record") is not None)
    event_read_error = ""
    try:
        discharge_rows = materials.document_rows("discharge_record", snapshot=snapshot)
        if not discharge_rows:
            return CourseOutcome("not_applicable", "eligibility_not_met")
        if automatic:
            issue = discharge_narrative_issue([row for _, row in discharge_rows])
            if issue:
                return CourseOutcome("data_gap", issue)
        transfer_orders = _transfer_order_rows(materials, snapshot)
        for source in SOURCES:
            if source == "inpat_nondrug_order":
                rows = transfer_orders
            elif source in TRANSFER_DOCUMENT_SOURCES and transfer_orders:
                continue
            else:
                try:
                    rows = discharge_rows if source == "discharge_record" else materials.document_rows(source, snapshot=snapshot)
                except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable) as error:
                    if not automatic or source == "discharge_record":
                        raise
                    # 诊断子表仅辅助定位病理事件，不属于应核对的外部事件。
                    # 无病理记录且医院未提供子表时，仍可核对已读取的全部事件及出院正文。
                    if (source == "discharge_record_diagnosis" and material_review_active()
                            and isinstance(error, EvidenceMaterialUnavailable)
                            and any(o.source_key == source and o.query_state.value == "unavailable"
                                    for o in snapshot.observations)
                            and not any(doc["source"] == "pathology_exam_report" for doc in docs)):
                        continue
                    # 外部事件源不可读时仍可核对出院记录自身三项，不能由此确认整例合规。
                    if isinstance(error, EvidenceMaterialTruncated):
                        event_read_error = "source_truncated"
                    elif not event_read_error:
                        event_read_error = "source_unavailable"
                    continue
            derived_from_discharge = (
                source == "discharge_record_diagnosis"
                and _derived_discharge_diagnoses_from_parents(
                    materials=materials,
                    discharge_rows=discharge_rows,
                    diagnosis_rows=rows,
                )
            )
            discharge_cutoff = _discharge_event_cutoff(
                discharge_rows=discharge_rows,
                materials=materials,
                snapshot=snapshot,
            )
            for ref, row in rows:
                if not _event_row(row, source, discharge_cutoff=discharge_cutoff):
                    continue
                parent = None
                if source == "discharge_record_diagnosis":
                    parents = [i + 1 for i, (_, discharge) in enumerate(discharge_rows)
                               if row.get("document_id") and row.get("document_id") == discharge.get("document_id")]
                    if len(parents) != 1:
                        return CourseOutcome("data_gap", "source_readiness_unproven", tuple(refs))
                    parent = parents[0]
                text = redact_luxian_0609_patient_privacy(_text(row, source))
                if automatic and source in EVENT_SOURCES:
                    if document_content_integrity_issue(row, texts=(text,)):
                        event_read_error = "source_truncated"
                        continue
                    if document_validity_issue(row) or not text.strip():
                        event_read_error = event_read_error or "association_failed"
                        continue
                if not text.strip():
                    return CourseOutcome("data_gap", "source_readiness_unproven")
                if not derived_from_discharge:
                    refs.append(ref)
                docs.append({"document_index": len(docs) + 1, "source": source,
                             "authoritative_verified": _is_authoritative_event_row(source, row),
                             **({"parent_document_index": parent} if parent is not None else {}),
                             "document_ref": ref, "text": text})
    except EvidenceMaterialTruncated:
        return CourseOutcome("data_gap", "source_truncated")
    except (EvidenceMaterialUnavailable, ValueError):
        return CourseOutcome("data_gap", "source_unavailable")
    if len(docs) > MAX_DOCUMENTS or sum(len(d["text"]) for d in docs) > MAX_INPUT_CHARS:
        return CourseOutcome("data_gap", "source_truncated", tuple(refs))
    if llm_client is None:
        return CourseOutcome("data_gap", "source_readiness_unproven", tuple(refs))
    metrics = dict(llm_call_count=0, prompt_tokens=0, completion_tokens=0, total_tokens=0, api_time=0.0)

    stage_errors: dict[str, str] = {}
    stage_diagnostics: dict[str, dict[str, Any]] = {}
    discharge_count = sum(1 for d in docs if d["source"] == "discharge_record")

    async def call(stage, events=()):
        events = list(events)
        try:
            stage_prompt = stages.prompt(stage, docs, events)
            if stage == "C":
                # #13 B（用户确认口径）：结合诊疗主线判断事件临床重要性，允许等价概括表达，
                # 不强制复述短暂已纠正的非主线单一危急值/异常（不放宽危急值专项规则）。
                # 插入到“以下为受控资料：”之前，保持尾部受控 JSON 载荷结构完整。
                importance_note = (
                    "补充核验口径（#13 B）：判断出院诊疗经过是否遗漏住院重要事件时，请结合本次诊疗主线评估临床重要性："
                    "重大病情变化、抢救、大手术、输血、病理结果、转科、重大诊疗调整及影响预后的关键事件应当体现（临床等价概括表述视为已覆盖）；"
                    "对于短暂、已迅速纠正且非主要临床转折点的单一危急值或一过性异常，不强制在出院诊疗经过中逐条复述。\n"
                )
                marker = "以下为受控资料：\n"
                if marker in stage_prompt:
                    stage_prompt = stage_prompt.replace(marker, importance_note + marker, 1)
                else:
                    stage_prompt = importance_note + stage_prompt
            if len(stage_prompt) > MAX_PROMPT_CHARS:
                return None, "failed"
            options = {}
            supports_schema = getattr(llm_client, "supports_strict_json_schema", None)
            if callable(supports_schema) and supports_schema():
                options["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": "discharge_course_" + stage, "strict": True,
                    "schema": stages.schema(stage, docs, events)}}
        except (ValueError, TypeError, KeyError, jsonschema.ValidationError):
            return None, "failed"
        # 用户口径（2026-10-11）：协议违规或输出截断可确定识别时至多受控补核 1 次，仍失败才拒收；传输错误不重试。
        # 原样重发常得到相同输出，重试时仅附上脱敏的合同违规/精简指令。
        attempt_prompt = stage_prompt
        truncated_retry = False
        stage_fail_code = "discharge_course_stage_a_failed" if stage == "A" else "discharge_course_stage_c_failed"
        for attempt in range(PROTOCOL_ATTEMPTS):
            metrics["llm_call_count"] += 1
            call_max_tokens = _stage_max_completion_tokens(
                stage,
                discharge_count=discharge_count,
                event_count=len(events),
                attempt=attempt,
                truncated_retry=truncated_retry,
            )
            try:
                call_kwargs = {
                    **structured_output_kwargs(llm_client),
                    "max_completion_tokens": call_max_tokens,
                    "allow_length_retry": False,
                    "enable_thinking": False,
                    **options,
                }
                response = await llm_client.generate(attempt_prompt, **call_kwargs)
            except Exception as exc:
                from ...qc_workspace.execution_failure import extract_http_status_from_error

                subtype = "model_timeout" if isinstance(exc, TimeoutError) else classify_luxian_0609_llm_call_failure(exc)
                stage_errors[stage] = subtype
                http_status = extract_http_status_from_error(exc)
                stage_diagnostics[stage] = {
                    "execution_stage": "model_call",
                    "error_subtype": subtype,
                    "model_called": True,
                    "finish_reason": "unknown",
                    "prompt_tokens": metrics["prompt_tokens"],
                    "completion_tokens": metrics["completion_tokens"],
                    "http_status": http_status,
                    "validation_codes": (stage_fail_code,),
                    "retry_triggered": attempt > 0,
                    "response_truncated": False,
                    "evidence_verified": False,
                }
                logger.warning(
                    "LX0609 discharge_course_stage_call_failed rule_id=%s stage=%s attempt=%d/%d "
                    "error_subtype=%s http_status=%s docs=%d events=%d",
                    RULE_ID, stage, attempt + 1, PROTOCOL_ATTEMPTS,
                    subtype, http_status, discharge_count, len(events),
                )
                return None, "failed"
            from ...qc_workspace.execution_failure import extract_finish_reason_from_response

            finish_reason = extract_finish_reason_from_response(response)
            resp_pt = 0
            resp_ct = 0
            try:
                usage = response.get("usage") or {}
                resp_pt = int(usage.get("prompt_tokens") or 0)
                resp_ct = int(usage.get("completion_tokens") or 0)
                for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    metrics[key] += int(usage.get(key) or 0)
                metrics["api_time"] += float(response.get("_api_time") or response.get("response_time") or 0)
                if safe_model_output_reason(response) == "model_output_truncated":
                    logger.warning(
                        "LX0609 discharge_course_stage_truncated rule_id=%s stage=%s attempt=%d/%d "
                        "finish_reason=%s max_completion_tokens=%d prompt_tokens=%d completion_tokens=%d "
                        "docs=%d events=%d",
                        RULE_ID, stage, attempt + 1, PROTOCOL_ATTEMPTS,
                        finish_reason, call_max_tokens, resp_pt, resp_ct,
                        discharge_count, len(events),
                    )
                    if attempt + 1 < PROTOCOL_ATTEMPTS:
                        truncated_retry = True
                        attempt_prompt = stages.retry_prompt(
                            stage_prompt,
                            ValueError("model_output_truncated"),
                            None,
                            stage=stage,
                            max_prompt_chars=MAX_PROMPT_CHARS,
                            concise_on_truncation=True,
                        )
                        continue
                    stage_errors[stage] = "model_output_truncated"
                    stage_diagnostics[stage] = {
                        "execution_stage": "response_parse",
                        "error_subtype": "model_output_truncated",
                        "model_called": True,
                        "finish_reason": "length" if finish_reason == "unknown" else finish_reason,
                        "prompt_tokens": resp_pt,
                        "completion_tokens": resp_ct,
                        "validation_codes": ("output_truncated", stage_fail_code),
                        "retry_triggered": attempt > 0,
                        "response_truncated": True,
                        "evidence_verified": False,
                    }
                    return None, "failed"
                payload, raw_empty = _extract_stage_payload(response)
                if payload is None:
                    raise stages._StageViolation(
                        ValueError("empty model response" if raw_empty else "invalid json payload"),
                        [stages.RETRY_HINTS["empty model response" if raw_empty else "invalid json payload"]],
                        validation_code="empty_response" if raw_empty else "json_decode_error",
                        execution_stage="response_parse",
                    )
                return stages.validate_response(stage, payload, docs, events), "complete"
            except (ValueError, TypeError, KeyError, AttributeError, jsonschema.ValidationError) as error:
                exec_stage, validation_code, _ = stages.classify_validation_error(error, stage=stage)
                safe_detail = describe_luxian_0609_llm_parse_failure(error, response)
                logger.warning(
                    "LX0609 discharge_course_stage_validation_failed rule_id=%s stage=%s attempt=%d/%d "
                    "execution_stage=%s validation_code=%s finish_reason=%s prompt_tokens=%d "
                    "completion_tokens=%d docs=%d events=%d detail=%s",
                    RULE_ID, stage, attempt + 1, PROTOCOL_ATTEMPTS,
                    exec_stage, validation_code, finish_reason, resp_pt, resp_ct,
                    discharge_count, len(events), safe_detail,
                )
                if attempt + 1 == PROTOCOL_ATTEMPTS or not isinstance(response, Mapping):
                    subtype = safe_model_output_reason(response)
                    stage_errors[stage] = subtype
                    codes = tuple(dict.fromkeys((
                        validation_code,
                        *(("format_repair_failed",) if attempt > 0 else ()),
                        stage_fail_code,
                    )))
                    stage_diagnostics[stage] = {
                        "execution_stage": exec_stage,
                        "error_subtype": subtype,
                        "model_called": True,
                        "finish_reason": finish_reason,
                        "prompt_tokens": resp_pt,
                        "completion_tokens": resp_ct,
                        "validation_codes": codes,
                        "retry_triggered": attempt > 0,
                        "response_truncated": subtype == "model_output_truncated",
                        "evidence_verified": False,
                    }
                    return None, "failed"
                previous = _raw_response_content(response)
                truncated_retry = False
                attempt_prompt = stages.retry_prompt(
                    stage_prompt,
                    error,
                    previous,
                    stage=stage,
                    max_prompt_chars=MAX_PROMPT_CHARS,
                )
        return None, "failed"

    events = _objective_events(docs)
    discharges = [d for d in docs if d["source"] == "discharge_record"]
    if events:
        (a, a_state), (c, c_state) = await asyncio.gather(call("A"), call("C", events))
    else:
        (a, a_state), (c, c_state) = await call("A"), (None, "skipped")
    checks, conflicts = a if a is not None else ([
        {"document_index": d["document_index"], "field": f, "state": "uncertain", "start": None, "end": None}
        for d in discharges for f in FIELDS], [])
    matches, c_conflicts = c if c is not None else ([
        [{"document_index": d["document_index"], "state": "uncertain", "start": None, "end": None}
         for d in discharges] for _ in events], [])
    docs_by_index = {d["document_index"]: d for d in docs}
    # 方案 B（LX0609-08-01-05 补充口径）：仅作用于“具体诊疗措施（treatment）”单一要素。
    # 患者主动提前出院且实际仅完成诊断性检查检验时，共享受控医学语义核验可认定 treatment=present；
    # 严禁改判整条规则为不适用，病情演变/疗效转归/结构化重要事件均保持完全独立核查，
    # 且严格保护 S02/S03/S04/S05/S07/S08/S09/S12/S14。
    early_discharge_gap_reason = ""
    early_discharge_tech_error = ""
    early_discharge_diag: dict[str, Any] | None = None
    early_treatment_forced_missing_refs: list[str] = []
    if discharges and has_early_discharge_or_refusal_signal([d["text"] for d in discharges]):
        early_assessment = await resolve_shared_early_discharge_semantics(
            snapshot=snapshot,
            materials=materials,
            discharge_docs=discharges,
            llm_client=llm_client,
        )
        metrics["llm_call_count"] += early_assessment.llm_call_count
        metrics["prompt_tokens"] += early_assessment.prompt_tokens
        metrics["completion_tokens"] += early_assessment.completion_tokens
        metrics["total_tokens"] += early_assessment.total_tokens
        metrics["api_time"] += early_assessment.api_time
        scheme_b_action, scheme_b_reason = evaluate_08_01_05_treatment_scheme_b(early_assessment)
        if scheme_b_action == "upgrade_present":
            span = early_assessment.grounded_diagnostic_workup_span or early_assessment.grounded_self_discharge_span
            for check in checks:
                if check["field"] != "treatment":
                    continue
                target_doc = docs_by_index.get(check["document_index"])
                if target_doc is None:
                    continue
                doc_text = target_doc["text"]
                start = span.start if (span is not None and span.document_index == check["document_index"]) else None
                end = span.end if (span is not None and span.document_index == check["document_index"]) else None
                if (
                    not isinstance(start, int)
                    or not isinstance(end, int)
                    or not (0 <= start < end <= len(doc_text))
                ):
                    quote_text = span.quote if span is not None else ""
                    pos = doc_text.find(quote_text) if quote_text else -1
                    if pos >= 0 and quote_text:
                        start, end = pos, pos + len(quote_text)
                    elif quote_text and LUXIAN_0609_REDACTION_PLACEHOLDER.search(quote_text):
                        redacted_span = locate_luxian_0609_redacted_quote(quote_text, doc_text)
                        if redacted_span is not None and 0 <= redacted_span[0] < redacted_span[1] <= len(doc_text):
                            start, end = redacted_span
                        else:
                            segs = [s for s in stages.segments(doc_text) if s["text"].strip()]
                            if segs:
                                start, end = int(segs[0]["start"]), int(segs[0]["end"])
                    else:
                        segs = [s for s in stages.segments(doc_text) if s["text"].strip()]
                        if segs:
                            start, end = int(segs[0]["start"]), int(segs[0]["end"])
                if isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(doc_text):
                    check["state"] = "present"
                    check["start"] = start
                    check["end"] = end
                    check["basis"] = stages.clean_basis(
                        "患者主动提前出院，住院期间仅完成所列检查检验，出院记录已具体记载检查项目及提前终止诊疗经过，无已实施重要治疗遗漏证据"
                    )
                    excerpt = stages.compact_excerpt(doc_text[start:end])
                    if excerpt:
                        check["excerpt"] = excerpt
                    # 同步清理该 check 原可能携带的冲突项，保证与 present 合同自洽。
                    check_idx = checks.index(check)
                    conflicts = [c for c in conflicts if c.get("check_index") != check_idx]
        elif scheme_b_action == "force_missing":
            tx_quote = (
                stages.compact_excerpt(early_assessment.grounded_actual_treatment_span.quote, limit=48)
                if early_assessment.grounded_actual_treatment_span is not None
                else ""
            )
            forced_basis = stages.clean_basis(
                f"临床资料证实住院期间已实施重要治疗（{tx_quote}），但出院记录未如实记载具体治疗措施"
                if tx_quote
                else "临床资料证实住院期间已实施重要治疗措施，但出院记录未如实记载"
            )
            for idx_c, check in enumerate(checks):
                if check["field"] != "treatment":
                    continue
                check["state"] = "missing"
                check["start"] = None
                check["end"] = None
                check["basis"] = forced_basis
                check.pop("excerpt", None)
                conflicts = [c for c in conflicts if c.get("check_index") != idx_c]
                dref = docs_by_index[check["document_index"]]["document_ref"]
                if dref not in early_treatment_forced_missing_refs:
                    early_treatment_forced_missing_refs.append(dref)
        elif scheme_b_action == "deny_exemption":
            # S02 保护：若患者确系仅完成检查检验且出院记录仅笼统表述（未具体列明检查项目），
            # 即使 Stage A 宽松标为 present，也不得放行，仍须判为缺失。
            if (
                early_assessment.status == "resolved"
                and early_assessment.self_discharge_status == "confirmed"
                and early_assessment.actual_treatment_status == "diagnostic_only_confirmed"
                and not early_assessment.diagnostic_workup_concretely_documented
            ):
                for idx_c, check in enumerate(checks):
                    if check["field"] != "treatment" or check["state"] != "present":
                        continue
                    check["state"] = "missing"
                    check["start"] = None
                    check["end"] = None
                    check["basis"] = stages.clean_basis(
                        "患者主动出院但出院记录仅笼统表述检查过程，未具体写明实际完成的检查检验项目"
                    )
                    check.pop("excerpt", None)
                    conflicts = [c for c in conflicts if c.get("check_index") != idx_c]
                    dref = docs_by_index[check["document_index"]]["document_ref"]
                    if dref not in early_treatment_forced_missing_refs:
                        early_treatment_forced_missing_refs.append(dref)
        elif scheme_b_action == "block_source_gap":
            early_discharge_gap_reason = scheme_b_reason or "source_readiness_unproven"
        elif scheme_b_action == "block_technical_error":
            raw_early_reason = scheme_b_reason or "model_invalid_output"
            if raw_early_reason == "evidence_grounding_failed":
                early_discharge_tech_error = "model_invalid_output"
            elif raw_early_reason == "model_client_unavailable":
                early_discharge_tech_error = "model_configuration_error"
            else:
                early_discharge_tech_error = raw_early_reason
            early_vcode = early_assessment.validation_code or (
                "evidence_grounding_failed"
                if raw_early_reason == "evidence_grounding_failed"
                else "output_truncated"
                if raw_early_reason == "model_output_truncated"
                else "early_discharge_validation_failed"
            )
            early_discharge_diag = {
                "execution_stage": early_assessment.failure_stage or (
                    "evidence_validation" if raw_early_reason == "evidence_grounding_failed" else "response_parse"
                ),
                "error_subtype": early_discharge_tech_error,
                "model_called": early_assessment.llm_call_count > 0,
                "finish_reason": early_assessment.finish_reason or "unknown",
                "prompt_tokens": early_assessment.prompt_tokens,
                "completion_tokens": early_assessment.completion_tokens,
                "http_status": early_assessment.http_status,
                "validation_codes": tuple(dict.fromkeys((early_vcode, "early_discharge_validation_failed"))),
                "retry_triggered": early_assessment.retry_triggered,
                "response_truncated": early_discharge_tech_error == "model_output_truncated",
                "evidence_verified": False,
            }
    # #13 B / P0-2：当 discharge_record 完整有效且前提客观临床事件来自权威记录（非 uncertain）时，
    # 解除 automatic 模式下把 Stage C 明确 missing 无条件降级为 unresolved -> linkage_unresolved 的锁死。
    discharges_complete = bool(discharges) and all(
        bool(str(d.get("text") or "").strip()) and len(str(d.get("text") or "").strip()) >= 20
        for d in discharges
    )
    published_events, unresolved, event_indexes = [], [], {}
    c_missing_discharge_refs: list[str] = []
    for i, e in enumerate(events):
        has_c_missing = any(match["state"] == "missing" for match in matches[i])
        authoritative_event = (
            e.get("importance_kind") not in {"uncertain", "", None}
            and bool(e.get("importance_refs"))
            and bool(e.get("authoritative_verified", False))
        )
        if automatic and has_c_missing and not (discharges_complete and authoritative_event):
            unresolved.append({
                "kind": e["kind"], "document_index": e["document_index"],
                "start": e["start"], "end": e["end"],
                "importance_kind": "uncertain", "importance_refs": e["importance_refs"],
            })
            continue
        if automatic and has_c_missing and discharges_complete and authoritative_event:
            for match in matches[i]:
                if match["state"] == "missing":
                    dref = docs_by_index[match["document_index"]]["document_ref"]
                    if dref not in c_missing_discharge_refs:
                        c_missing_discharge_refs.append(dref)
        event_indexes[i] = len(published_events)
        event_entry = {
            "document_index": e["document_index"],
            "kind": e["kind"],
            "start": e["start"],
            "end": e["end"],
            "matches": matches[i],
        }
        source_doc = docs_by_index.get(e["document_index"])
        if source_doc is not None:
            excerpt = stages.compact_excerpt(source_doc["text"][e["start"]:e["end"]])
            if excerpt:
                event_entry["excerpt"] = excerpt
        published_events.append(event_entry)
    if unresolved:
        c_conflicts = [
            {**entry, "event_index": event_indexes[entry["event_index"]]}
            for entry in c_conflicts if entry["event_index"] in event_indexes
        ]
        if not published_events:
            c_state = "skipped"
    facts = {
        "verification_kind": "discharge_course_content",
        "checks": checks,
        "events": published_events,
        "documents": [{"document_index": d["document_index"], "source": d["source"],
                       **({"parent_document_index": d["parent_document_index"]} if "parent_document_index" in d else {}),
                       "document_ref": d["document_ref"], "text_length": len(d["text"])} for d in docs],
        "review": {"schema_version": SCHEMA, "stages": {"A": a_state, "B": "uncertain" if unresolved else "complete", "C": c_state},
                   "event_basis": [{"event_index": event_indexes[i], "importance_kind": e["importance_kind"],
                                    "anchors": e["importance_refs"]} for i, e in enumerate(events) if i in event_indexes],
                   "unresolved_events": unresolved, "conflicts": conflicts + c_conflicts},
    }
    state = content_state(facts)
    reason = {"compliant": "requirement_satisfied", "non_compliant": "requirement_violated",
              "data_gap": "source_readiness_unproven"}[state]
    positive_refs = tuple(dict.fromkeys((
        *(docs_by_index[check["document_index"]]["document_ref"]
          for check in checks if check["state"] == "missing" and automatic),
        *early_treatment_forced_missing_refs,
        *c_missing_discharge_refs,
    )))
    has_independent_non_treatment_defect = any(
        check["field"] != "treatment" and check["state"] == "missing" for check in checks
    ) or any(
        match["state"] == "missing" for event in published_events for match in event["matches"]
    )
    if early_discharge_tech_error and not has_independent_non_treatment_defect:
        if early_discharge_diag is not None:
            _record_080105_failure_diagnostics(snapshot=snapshot, **early_discharge_diag)
        return CourseOutcome("technical_error", early_discharge_tech_error, tuple(refs), facts, **metrics)
    if early_discharge_gap_reason and not has_independent_non_treatment_defect:
        return CourseOutcome("data_gap", early_discharge_gap_reason, tuple(refs), **metrics)
    if material_review_active() and stage_errors and not positive_refs:
        # A 的独立缺陷继续交付，其余情况区分模型故障与语义不确定。
        failed_stage = "A" if "A" in stage_errors else "C"
        diag = stage_diagnostics.get(failed_stage)
        if diag is not None:
            _record_080105_failure_diagnostics(snapshot=snapshot, **diag)
        return CourseOutcome("technical_error", stage_errors[failed_stage], tuple(refs), facts, **metrics)
    if event_read_error and not positive_refs:
        return CourseOutcome("data_gap", event_read_error, tuple(refs), **metrics)
    if unresolved and state == "data_gap":
        reason = "linkage_unresolved"
    return CourseOutcome(state, reason, tuple(refs), facts, positive_refs=positive_refs, **metrics)
