"""出院诊疗经过：最小语义事实抽取，Python校验引用并形成结果。"""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
import re
from typing import Any, Mapping

import jsonschema

from . import discharge_course_stages as stages
from .transfer_documentation import select_transfer_order_rows
from ..cache_document_source_adapter import matches_document_diagnoses
from ..course_quality.shared import response_json_payload
from ..evidence_material import EvidenceMaterialTruncated, EvidenceMaterialUnavailable
from ..llm_prompt_privacy import redact_luxian_0609_patient_privacy
from ..structured_output import structured_output_kwargs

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
SCHEMA = stages.VERSION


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


def _event_row(row: Mapping[str, Any], source: str) -> bool:
    """尚未回报结果的病理申请不构成住院事件，不作为缺项。"""
    if source == "pathology_exam_report":
        return any(str(row.get(key) or "").strip() for key in ("diagnosis", "microscope_findings", "record_content"))
    return True


def _transfer_order_rows(materials: Any, snapshot: Any) -> list[tuple[Any, Mapping[str, Any]]]:
    """正式转科医嘱（复用 10-02 转科判定的筛选口径）；医嘱不可读时返回空，退回文书事件。"""
    try:
        rows = materials.document_rows("inpat_nondrug_order", snapshot=snapshot)
    except (EvidenceMaterialTruncated, EvidenceMaterialUnavailable, ValueError):
        return []
    selected = {id(row) for row in select_transfer_order_rows([row for _, row in rows])}
    return [(ref, row) for ref, row in rows if id(row) in selected]


def _objective_events(docs: list[dict]) -> list[dict]:
    """程序按结构化来源逐份确定事件；事件坐标为该来源文书全文，重要性依据即其本身。"""
    events = []
    for d in docs:
        if d["source"] not in EVENT_SOURCES:
            continue
        kind, importance, label = EVENT_SOURCES[d["source"]]
        span = {"document_index": d["document_index"], "start": 0, "end": len(d["text"])}
        events.append({"event_id": len(events) + 1, "kind": kind, "label": label, **span,
                       "importance_kind": importance, "importance_refs": [dict(span)]})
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
        (child_scope or {}).get("status") not in {"table_missing", "empty_unconfirmed"}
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


_BLOCKED_SCOPE_STATES = frozenset({"table_missing", "columns_missing", "empty_unconfirmed", "not_supplied"})
# 医学质控证据的来源业务身份合同：按业务文书/事件主键判定唯一性，不依赖展示层私有常量，
# 也不将 source_version_key 等版本键当作独立业务文书身份，避免掩盖同文书多版本重复。
_SOURCE_BUSINESS_IDENTITY_FIELDS: Mapping[str, tuple[str, ...]] = {
    "discharge_record": ("document_id",),
    "surgery_record": ("document_id", "surgery_id", "id"),
    "pathology_exam_report": ("pathology_id", "pathology_exam_id", "report_id", "document_id", "id"),
    "bloodtrans_record": ("document_id", "event_id", "id"),
    "rescue_record": ("document_id", "id"),
    "transfer_out_record": ("document_id", "id"),
    "transfer_in_record": ("document_id", "id"),
    "crisis_value_record": ("document_id", "report_id", "event_id", "id"),
    "inpat_nondrug_order": ("order_id", "id"),
}
_EVENT_PLACEHOLDER_PATTERN = re.compile(
    r"^(?:"
    r"无|无手术|未手术|未行手术|无特殊|暂无|尚无|不详|略|空模板|模板|空白|null|none|na"
    r"|(?:请|待|未|暂未)(?:填写|输入|补充|完善|录入|记录|提供|描述)"
    r"(?:的|相关|具体|详细|手术|病理|输血|抢救|转科|危急值|内容|信息|资料|记录|名称|情况)*"
    r"|(?:暂无|尚无|无)(?:相关|具体|详细|手术|病理|输血|抢救|转科|危急值)?(?:内容|信息|资料|记录|名称|情况)"
    r")$",
    re.IGNORECASE,
)


def _has_substantive_event_text(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    compact = re.sub(r"[\W_]+", "", text)
    return bool(compact) and not _EVENT_PLACEHOLDER_PATTERN.fullmatch(compact)


def _is_substantive_event_row(source: str, row: Mapping[str, Any]) -> bool:
    """确认结构化事件行包含可证实实际临床事件的实质信息，拒绝仅有时间或占位词的空壳记录。"""
    if source == "surgery_record":
        return any(_has_substantive_event_text(row.get(k)) for k in ("surgery_name", "surgery_process", "record_content"))
    if source == "pathology_exam_report":
        return any(_has_substantive_event_text(row.get(k)) for k in ("diagnosis", "microscope_findings", "record_content"))
    if source in {"bloodtrans_record", "rescue_record", "crisis_value_record"}:
        return _has_substantive_event_text(row.get("record_content"))
    if source == "inpat_nondrug_order":
        return _has_substantive_event_text(row.get("order_name"))
    if source in TRANSFER_DOCUMENT_SOURCES:
        if any(_has_substantive_event_text(row.get(k)) for k in ("transferout_department", "transferin_department", "transfer_purpose", "record_content")):
            return True
        return _has_substantive_event_text(row.get("document_title")) and any(
            str(row.get(k) or "").strip() for k in ("transfer_date", "submit_datetime")
        )
    return False


def _business_identity_pairs(source: str, row: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    fields = _SOURCE_BUSINESS_IDENTITY_FIELDS.get(source, ())
    return tuple(
        (field, cleaned)
        for field in fields
        if (cleaned := str(row.get(field) or "").strip())
    )


def _source_scope_is_usable(materials: Any, source: str) -> bool:
    if not hasattr(materials, "scope"):
        return True
    scope = materials.scope(source)
    if scope is None:
        return True
    return scope.get("status") not in _BLOCKED_SCOPE_STATES


def _positive_defect_refs(
    *,
    facts: Mapping[str, Any],
    docs: list[dict[str, Any]],
    refs: list[str],
    bound_sources: set[str],
    materials: Any,
    is_empty_discharge_shell: Any = None,
) -> tuple[str, ...]:
    """仅当事实中全部缺失指控均由唯一、非空壳且实质成立的已取得文书独立证成时返回正向引用。"""
    if any(not _source_scope_is_usable(materials, source) for source in bound_sources):
        return ()
    refs_set = set(refs)
    docs_by_index = {d["document_index"]: d for d in docs}
    identity_counts: dict[tuple[str, str, str], int] = {}
    for d in docs:
        source = d["source"]
        if source not in _SOURCE_BUSINESS_IDENTITY_FIELDS:
            continue
        for field, value in _business_identity_pairs(source, d["row"]):
            key = (source, field, value)
            identity_counts[key] = identity_counts.get(key, 0) + 1

    def _has_unique_business_identity(source: str, row: Mapping[str, Any]) -> bool:
        pairs = _business_identity_pairs(source, row)
        return bool(pairs) and all(identity_counts.get((source, field, value)) == 1 for field, value in pairs)

    def _valid_discharge(doc: Mapping[str, Any] | None) -> bool:
        if doc is None or doc["source"] != "discharge_record":
            return False
        if doc["document_ref"] not in refs_set:
            return False
        if not _source_scope_is_usable(materials, "discharge_record"):
            return False
        if callable(is_empty_discharge_shell) and is_empty_discharge_shell(doc["row"]):
            return False
        return _has_unique_business_identity("discharge_record", doc["row"])

    def _valid_event(doc: Mapping[str, Any] | None) -> bool:
        if doc is None or doc["source"] not in EVENT_SOURCES:
            return False
        if doc["document_ref"] not in refs_set:
            return False
        if not _source_scope_is_usable(materials, doc["source"]):
            return False
        if not _has_unique_business_identity(doc["source"], doc["row"]):
            return False
        return _is_substantive_event_row(doc["source"], doc["row"])

    positive: list[str] = []
    for check in facts.get("checks", ()):
        if check.get("state") == "missing":
            discharge_doc = docs_by_index.get(check.get("document_index"))
            if not _valid_discharge(discharge_doc):
                return ()
            positive.append(discharge_doc["document_ref"])
    for event in facts.get("events", ()):
        event_doc = docs_by_index.get(event.get("document_index"))
        for match in event.get("matches", ()):
            if match.get("state") == "missing":
                discharge_doc = docs_by_index.get(match.get("document_index"))
                if not (_valid_discharge(discharge_doc) and _valid_event(event_doc)):
                    return ()
                positive.append(discharge_doc["document_ref"])
                positive.append(event_doc["document_ref"])
    return tuple(dict.fromkeys(positive))


async def evaluate_discharge_course_content(
    *,
    snapshot: Any,
    materials: Any,
    llm_client: Any,
    is_empty_discharge_shell: Any = None,
) -> CourseOutcome:
    docs, refs, bound_sources = [], [], set()
    try:
        discharge_rows = materials.document_rows("discharge_record", snapshot=snapshot)
        if not discharge_rows:
            return CourseOutcome("not_applicable", "eligibility_not_met")
        transfer_orders = _transfer_order_rows(materials, snapshot)
        for source in SOURCES:
            if source == "inpat_nondrug_order":
                rows = transfer_orders
            elif source in TRANSFER_DOCUMENT_SOURCES and transfer_orders:
                continue
            else:
                rows = discharge_rows if source == "discharge_record" else materials.document_rows(source, snapshot=snapshot)
            derived_from_discharge = (
                source == "discharge_record_diagnosis"
                and _derived_discharge_diagnoses_from_parents(
                    materials=materials,
                    discharge_rows=discharge_rows,
                    diagnosis_rows=rows,
                )
            )
            for ref, row in rows:
                if not _event_row(row, source):
                    continue
                parent = None
                if source == "discharge_record_diagnosis":
                    parents = [i + 1 for i, (_, discharge) in enumerate(discharge_rows)
                               if row.get("document_id") and row.get("document_id") == discharge.get("document_id")]
                    if len(parents) != 1:
                        return CourseOutcome("data_gap", "source_readiness_unproven", tuple(refs))
                    parent = parents[0]
                text = redact_luxian_0609_patient_privacy(_text(row, source))
                if not text.strip():
                    return CourseOutcome("data_gap", "source_readiness_unproven")
                if not derived_from_discharge:
                    refs.append(ref)
                    bound_sources.add(source)
                docs.append({"document_index": len(docs) + 1, "source": source,
                             **({"parent_document_index": parent} if parent is not None else {}),
                             "document_ref": ref, "text": text, "row": row})
    except EvidenceMaterialTruncated:
        return CourseOutcome("data_gap", "source_truncated")
    except (EvidenceMaterialUnavailable, ValueError):
        return CourseOutcome("data_gap", "source_unavailable")
    if len(docs) > MAX_DOCUMENTS or sum(len(d["text"]) for d in docs) > MAX_INPUT_CHARS:
        return CourseOutcome("data_gap", "source_truncated", tuple(refs))
    if llm_client is None:
        return CourseOutcome("data_gap", "source_readiness_unproven", tuple(refs))
    metrics = dict(llm_call_count=0, prompt_tokens=0, completion_tokens=0, total_tokens=0, api_time=0.0)

    async def call(stage, events=()):
        events = list(events)
        try:
            stage_prompt = stages.prompt(stage, docs, events)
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
        # 用户口径（2026-10-11）：协议违规可确定识别时重试 1 次，仍违规才拒收；传输错误不重试。
        # 原样重发常得到相同输出，重试时附上违反的合同条款。
        attempt_prompt = stage_prompt
        for attempt in range(PROTOCOL_ATTEMPTS):
            metrics["llm_call_count"] += 1
            try:
                call_kwargs = {
                    **structured_output_kwargs(llm_client),
                    "max_completion_tokens": 8192,
                    "allow_length_retry": False,
                    "enable_thinking": False,
                    **options,
                }
                response = await llm_client.generate(attempt_prompt, **call_kwargs)
            except Exception:
                # 其他阶段已完成事实仍然保留。
                return None, "failed"
            try:
                usage = response.get("usage") or {}
                for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    metrics[key] += int(usage.get(key) or 0)
                metrics["api_time"] += float(response.get("_api_time") or response.get("response_time") or 0)
                payload = response_json_payload(response)
                return stages.validate_response(stage, payload, docs, events), "complete"
            except (ValueError, TypeError, KeyError, AttributeError, jsonschema.ValidationError) as error:
                if attempt + 1 == PROTOCOL_ATTEMPTS:
                    return None, "failed"
                choices = response.get("choices")
                previous = (choices[0].get("message", {}).get("content") if choices
                            else response.get("content", response.get("text")))
                attempt_prompt = stages.retry_prompt(stage_prompt, error, previous)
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
    published_events = []
    for i, e in enumerate(events):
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
    facts = {
        "verification_kind": "discharge_course_content",
        "checks": checks,
        "events": published_events,
        "documents": [{"document_index": d["document_index"], "source": d["source"],
                       **({"parent_document_index": d["parent_document_index"]} if "parent_document_index" in d else {}),
                       "document_ref": d["document_ref"], "text_length": len(d["text"])} for d in docs],
        "review": {"schema_version": SCHEMA, "stages": {"A": a_state, "B": "complete", "C": c_state},
                   "event_basis": [{"event_index": i, "importance_kind": e["importance_kind"],
                                    "anchors": e["importance_refs"]} for i, e in enumerate(events)],
                   "unresolved_events": [], "conflicts": conflicts + c_conflicts},
    }
    state = content_state(facts)
    reason = {"compliant": "requirement_satisfied", "non_compliant": "requirement_violated",
              "data_gap": "source_readiness_unproven"}[state]
    positive_refs = (
        _positive_defect_refs(
            facts=facts,
            docs=docs,
            refs=refs,
            bound_sources=bound_sources,
            materials=materials,
            is_empty_discharge_shell=is_empty_discharge_shell,
        )
        if state == "non_compliant"
        else ()
    )
    return CourseOutcome(state, reason, tuple(refs), facts, positive_refs=positive_refs, **metrics)
