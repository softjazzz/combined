"""LX0609 生产质控整改第一批：正向文书证据绑定全链路合成验收测试。

覆盖范围：
- LX0609-09-01-02（抢救记录内容完整性）：补齐单篇完备正文缺陷 positive_document_refs，且已有抢救记录时不绑定未消费的空抢救医嘱表。
- LX0609-08-01-05（出院诊疗经过内容完整性）：补齐已取得非空壳出院记录（及阶段 C 对应正向事件文书）的 positive_document_refs。
- LX0609-12-01-01（首次病程与入院记录不合理复制）：补齐唯一成对结构化栏目完全复制的 positive_document_refs。
- LX0609-06-02-02（病理取材相关记录）：明确保持暂不可修，验证其在 cdm-auto-v1 下继续由覆盖门控保护为 data_gap。

所有生产协议场景均使用真实 automatic_material_scope.describe_source 构造全部主备来源范围，
激活 case-material-v1 + cdm-auto-v1 上下文，贯穿：
  Snapshot + MaterialStore -> 原生执行入口 -> RuleDecision
  -> bind_and_reduce_luxian_0609_rule_decisions -> aggregate_luxian_0609_results(canonical)
  -> envelope_item_from_rule_result（医生端展示事实与脱敏 source_ref）。
全部使用合成文书与模型替身，不访问数据库、不连接现场、不调用真实模型。
"""

from __future__ import annotations

from inspect import isawaitable
import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_ctx
from app.services.luxian_0609.cache_document_source_adapter import document_diagnoses
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_material import (
    EvidenceMaterialTruncated,
    EvidenceMaterialUnavailable,
    Luxian0609EvidenceMaterialStore,
    build_material_document_refs,
    build_material_snapshot_ref,
)
from app.services.luxian_0609.evidence_snapshot import (
    EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
    Luxian0609EvidenceSnapshot,
    SourceCompleteness,
    SourceObservation,
)
from app.services.luxian_0609.extended_document import discharge_course_stages as dc_stages
from app.services.luxian_0609.extended_document.discharge_course_content import (
    RULE_ID as RULE_080105,
    SCHEMA as DC_SCHEMA,
    SOURCES as DC_SOURCES,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.native_tumor_pathology_execution import (
    execute_luxian_0609_native_tumor_pathology_rules,
)
from app.services.luxian_0609.positive_evidence_admission import (
    assess_positive_clinical_event,
    document_validity_issue,
)
from app.services.luxian_0609.rescue_record_completeness import (
    RESCUE_COMPLETENESS_RULE_ID as RULE_090102,
    RESCUE_CONTENT_FIELDS,
)
from app.services.luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY as RESCUE_ORDER_KEY,
    SnapshotSourceRows,
)
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.luxian_0609.source_registry import (
    SOURCE_REGISTRY_VERSION,
    resolve_luxian_0609_physical_source_entry,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
from app.services.qc_workspace.canonical_result_store import envelope_item_from_rule_result


RULE_060202 = "LX0609-06-02-02"
RULE_120101 = "LX0609-12-01-01"

SOURCE_COLUMNS: dict[str, tuple[str, ...]] = {
    "rescue_record": ("institute_id", "patient_id", "visit_id", "document_id", "document_title", "record_time", "record_content"),
    RESCUE_ORDER_KEY: ("institute_id", "patient_id", "visit_id", "order_id", "order_name", "order_status", "status_state"),
    "discharge_record": (
        "institute_id", "patient_id", "visit_id", "document_id", "document_title",
        "treatment_course", "discharge_order", "record_content", "discharge_datetime",
    ),
    "discharge_record_diagnosis": ("institute_id", "patient_id", "visit_id", "document_id", "diagnosis_no", "diagnosis_type", "diagnosis_name"),
    "surgery_record": ("institute_id", "patient_id", "visit_id", "document_id", "surgery_name", "surgery_process", "record_content"),
    "pathology_exam_master": ("institute_id", "patient_id", "visit_id", "pathology_id", "specimen_name", "request_datetime"),
    "pathology_exam_report": ("institute_id", "patient_id", "visit_id", "pathology_id", "specimen_name", "diagnosis", "microscope_findings", "record_content", "report_datetime"),
    "bloodtrans_record": ("institute_id", "patient_id", "visit_id", "document_id", "record_time", "record_content"),
    "transfer_out_record": ("institute_id", "patient_id", "visit_id", "document_id", "document_title", "submit_datetime", "record_content"),
    "transfer_in_record": ("institute_id", "patient_id", "visit_id", "document_id", "document_title", "submit_datetime", "record_content"),
    "crisis_value_record": ("institute_id", "patient_id", "visit_id", "document_id", "document_title", "record_datetime", "record_content"),
    "inpat_nondrug_order": ("institute_id", "patient_id", "visit_id", "order_id", "order_name", "order_status", "prescribed_datetime"),
    "death_record": ("institute_id", "patient_id", "visit_id", "document_id", "death_datetime", "record_content"),
    "inpat_registration": ("institute_id", "patient_id", "visit_id", "admission_datetime", "discharge_datetime", "discharge_outcome"),
    "admission_record": ("institute_id", "patient_id", "visit_id", "document_id", "document_title", "history_of_present_illness", "record_content"),
    "first_course_record": ("institute_id", "patient_id", "visit_id", "document_id", "document_title", "case_characteristic", "record_content"),
    "daily_course_record": ("institute_id", "patient_id", "visit_id", "document_id", "document_title", "record_time", "record_content"),
    "postsurg_firstcourse_record": ("institute_id", "patient_id", "visit_id", "document_id", "record_content"),
    "surgery_application": ("institute_id", "patient_id", "visit_id", "application_id", "surgery_name"),
    "anesthesia_record": ("institute_id", "patient_id", "visit_id", "document_id", "record_content"),
}


def _describe_scopes(
    source_keys: Sequence[str],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    status_overrides: Mapping[str, str] | None = None,
    protocol_mode: str = "cdm-auto-v1",
) -> dict[str, dict[str, Any]] | None:
    """使用真实 automatic_material_scope.describe_source 构造全量来源范围；legacy 返回 None。"""
    if protocol_mode == "legacy":
        return None
    overrides = dict(status_overrides or {})
    scopes: dict[str, dict[str, Any]] = {}
    for key in source_keys:
        rows = list(rows_by_source.get(key, ()))
        base_status = overrides.get(key, "structure_ready")
        # 若子表被显式标记 table_missing/columns_missing，真实 describe_source 按表状态返回
        scope = auto_scope.describe_source(SOURCE_COLUMNS.get(key, ()), rows, status=base_status)
        if protocol_mode == "counterfactual_complete":
            # 反事实对照：仅用于验证下游门控差异，不代表生产可达
            scope = {**scope, "coverage": "complete", "can_judge_clinical_absence": True}
        scopes[key] = scope
    return scopes


def _build_session(
    *,
    source_keys: Sequence[str],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    protocol_mode: str = "cdm-auto-v1",
    status_overrides: Mapping[str, str] | None = None,
    truncated_sources: frozenset[str] = frozenset(),
    unavailable_sources: frozenset[str] = frozenset(),
) -> tuple[Luxian0609EvidenceSnapshot, Luxian0609EvidenceMaterialStore, dict[str, dict[str, Any]] | None]:
    scopes = _describe_scopes(
        source_keys,
        rows_by_source,
        status_overrides=status_overrides,
        protocol_mode=protocol_mode,
    )
    observations: list[SourceObservation] = []
    materials: dict[str, SnapshotSourceRows] = {}
    all_refs: list[str] = []
    for source_key in source_keys:
        query_version = resolve_luxian_0609_physical_source_entry(source_key).query_version
        if source_key in unavailable_sources:
            observations.append(
                SourceObservation.create(
                    source_key=source_key,
                    query_state=QueryStatus.UNAVAILABLE,
                    completeness=SourceCompleteness.UNPROVEN,
                    record_count=None,
                    query_version=query_version,
                    snapshot_ref=build_material_snapshot_ref(
                        source_key=source_key,
                        query_version=query_version,
                        query_state=QueryStatus.UNAVAILABLE,
                        completeness=SourceCompleteness.UNPROVEN,
                        document_refs=(),
                    ),
                    reason_code="SOURCE_UNAVAILABLE",
                )
            )
            continue
        source_rows = tuple(dict(row) for row in rows_by_source.get(source_key, ()))
        is_truncated = source_key in truncated_sources
        if is_truncated and not source_rows:
            source_rows = ({"document_id": f"TRUNC-{source_key}"},)
        scope = None if scopes is None else scopes[source_key]
        material_rows = SnapshotSourceRows.create(
            source_key=source_key,
            rows=source_rows,
            truncated=is_truncated,
            limit_rows=200,
            material_scope=dict(scope) if scope is not None else None,
        )
        materials[source_key] = material_rows
        refs = build_material_document_refs(source_key, material_rows.rows)
        all_refs.extend(refs)
        query_state = QueryStatus.AVAILABLE if material_rows.rows else QueryStatus.EMPTY
        completeness = SourceCompleteness.TRUNCATED if is_truncated else SourceCompleteness.COMPLETE
        observations.append(
            SourceObservation.create(
                source_key=source_key,
                query_state=query_state,
                completeness=completeness,
                record_count=len(material_rows.rows),
                query_version=query_version,
                snapshot_ref=build_material_snapshot_ref(
                    source_key=source_key,
                    query_version=query_version,
                    query_state=query_state,
                    completeness=completeness,
                    document_refs=refs,
                    material_scope=material_rows.material_scope,
                ),
            )
        )
    snapshot = Luxian0609EvidenceSnapshot.create(
        institute_id="SYNTH-INST",
        patient_id="SYNTH-PAT",
        visit_id="SYNTH-VISIT",
        snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=observations,
        facts=(),
        document_refs=tuple(all_refs),
        created_at="2026-12-10T12:00:00+08:00",
    )
    store = Luxian0609EvidenceMaterialStore.create(snapshot=snapshot, sources=materials)
    return snapshot, store, scopes


def _activate_protocol(scopes: Mapping[str, Mapping[str, Any]] | None):
    if scopes is None:
        return snapshot_ctx.activate({"protocol": "case-material-v1", "schema": "public"})
    return snapshot_ctx.activate(
        {
            "protocol": "case-material-v1",
            "schema": "cdm",
            "automatic_material": {
                "protocol": auto_scope.PROTOCOL,
                "sources": {k: dict(v) for k, v in scopes.items()},
            },
        }
    )


def _finalize_to_envelope(
    *,
    rule_id: str,
    raw_decision,
    customer_display_facts: Mapping[str, Any],
    snapshot: Luxian0609EvidenceSnapshot,
    materials: Luxian0609EvidenceMaterialStore,
):
    [reduced] = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=(raw_decision,),
        expected_rule_ids=(rule_id,),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    finalized = finalize_luxian_0609_reduced_customer_result(
        decision=reduced,
        raw_customer_display_facts=customer_display_facts.get(rule_id),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
    )
    [canonical] = aggregate_luxian_0609_results(
        wrapper_rules=[get_luxian_0609_rule(rule_id)],
        execution_results=[],
        reduced_decisions=(),
        canonical_results=(finalized,),
        delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
    )
    envelope = envelope_item_from_rule_result(
        canonical,
        hmac_key="synthetic-test-hmac-key",
    )
    return reduced, canonical, envelope


# ===========================================================================
# 1. LX0609-09-01-02 (抢救记录内容完整性)
# ===========================================================================

RESCUE_SNIPPETS = {
    "condition_change": "病情变化：突发呼吸困难伴血氧下降。",
    "rescue_time": "抢救时间：2026-12-05 09:15。",
    "rescue_measures": "抢救措施：立即予高流量吸氧并建立静脉通路。",
    "rescue_outcome": "抢救结果：血氧恢复至98%，生命体征平稳。",
    "participant_names": "参加人员姓名：张测试医师。",
    "participant_titles": "张测试医师专业技术职称：主治医师。",
}


def _rescue_row(document_id: str | None = "RES-001", *, missing: Sequence[str] = (), body: str | None = None, **extra):
    content = (
        body
        if body is not None
        else "\n".join(val for key, val in RESCUE_SNIPPETS.items() if key not in missing)
    )
    return {
        "document_id": document_id,
        "document_title": "抢救记录",
        "record_time": "2026-12-05 10:00:00",
        "record_content": content,
        **extra,
    }


def _rescue_llm_payload(snapshot, materials, *, missing_by_id: Mapping[str, Sequence[str]] = ()):
    items = []
    missing_map = dict(missing_by_id or {})
    try:
        doc_rows = materials.document_rows("rescue_record", snapshot=snapshot)
    except (EvidenceMaterialUnavailable, EvidenceMaterialTruncated):
        return {"schema_version": "lx0609-rescue-content-v1", "documents": []}
    id_counts: dict[str, int] = {}
    for _, row in doc_rows:
        doc_id = str(row.get("document_id") or "").strip()
        if doc_id:
            id_counts[doc_id] = id_counts.get(doc_id, 0) + 1
    for ref, row in doc_rows:
        body = row.get("record_content") or ""
        if (
            not body.strip()
            or row.get("content_truncated")
            or row.get("content_complete") is False
            or document_validity_issue(row)
            or assess_positive_clinical_event("rescue_record", row).state != "occurred"
        ):
            continue
        doc_id = str(row.get("document_id") or "").strip()
        if not doc_id or id_counts.get(doc_id) != 1:
            continue
        fields = {}
        for key, quote in RESCUE_SNIPPETS.items():
            if key in missing_map.get(doc_id, ()):
                fields[key] = {"state": "absent", "start": 0, "end": len(body), "quote": None}
            elif quote in body:
                start = body.index(quote)
                fields[key] = {"state": "present", "start": start, "end": start + len(quote), "quote": quote}
            else:
                fields[key] = {"state": "absent", "start": 0, "end": len(body), "quote": None}
        items.append({"document_ref": ref, "fields": fields})
    return {"schema_version": "lx0609-rescue-content-v1", "documents": items}


class _RescueStubLLM:
    def __init__(self, payload: Mapping[str, Any]):
        self.payload = payload
        self.calls: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs) -> dict[str, Any]:
        self.calls.append(prompt)
        return {
            "content": json.dumps(self.payload, ensure_ascii=False),
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            "response_time": 0.1,
        }


async def _run_090102(
    *,
    rescue_rows: Sequence[Mapping[str, Any]] = (),
    order_rows: Sequence[Mapping[str, Any]] = (),
    missing_by_id: Mapping[str, Sequence[str]] | None = None,
    protocol_mode: str = "cdm-auto-v1",
    status_overrides: Mapping[str, str] | None = None,
    truncated_sources: frozenset[str] = frozenset(),
    unavailable_sources: frozenset[str] = frozenset(),
    metrics_out: dict[str, Any] | None = None,
):
    sources = ("rescue_record", RESCUE_ORDER_KEY)
    rows_by_source = {"rescue_record": list(rescue_rows), RESCUE_ORDER_KEY: list(order_rows)}
    snapshot, materials, scopes = _build_session(
        source_keys=sources,
        rows_by_source=rows_by_source,
        protocol_mode=protocol_mode,
        status_overrides=status_overrides,
        truncated_sources=truncated_sources,
        unavailable_sources=unavailable_sources,
    )
    llm = _RescueStubLLM(_rescue_llm_payload(snapshot, materials, missing_by_id=missing_by_id or {}))
    with _activate_protocol(scopes):
        executed = execute_luxian_0609_native_basic_timeliness(
            rule_ids=(RULE_090102,),
            decision_rule_ids=(RULE_090102,),
            evidence_payload=None,
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=llm,
        )
        if isawaitable(executed):
            executed = await executed
        [raw] = executed.decisions
        reduced, canonical, envelope = _finalize_to_envelope(
            rule_id=RULE_090102,
            raw_decision=raw,
            customer_display_facts=dict(executed.customer_display_facts),
            snapshot=snapshot,
            materials=materials,
        )
    if metrics_out is not None:
        metrics_out.update(
            llm_call_count=executed.llm_call_count,
            stub_calls=len(llm.calls),
            scopes=scopes,
            consumed_sources=tuple(obs.source_key for obs in snapshot.observations),
        )
    return snapshot, materials, raw, reduced, canonical, envelope


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["cdm-auto-v1", "legacy"])
async def test_090102_compliant_with_empty_rescue_orders_survives_cdm_auto(protocol_mode):
    """场景 1/13/14：完整抢救记录且抢救医嘱表 0 行，不应因绑定未消费空医嘱表降级为 data_gap。"""
    snapshot, materials, raw, reduced, canonical, envelope = await _run_090102(
        rescue_rows=[_rescue_row("RES-1")],
        order_rows=[],
        protocol_mode=protocol_mode,
    )
    assert raw.reason_code == "requirement_satisfied"
    assert raw.positive_document_refs == ()
    assert reduced.final_state.value == "compliant"
    assert canonical["status"] == "compliant"
    assert envelope["status"] == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["cdm-auto-v1", "legacy"])
async def test_090102_single_doc_missing_field_delivers_non_compliant_with_positive_ref(protocol_mode):
    """场景 2/3/13/14：coverage=unknown 下单篇完备抢救记录缺参加人员职称，输出确定问题及脱敏 source_ref。"""
    snapshot, materials, raw, reduced, canonical, envelope = await _run_090102(
        rescue_rows=[_rescue_row("RES-DEFECT", missing=("participant_titles",))],
        order_rows=[],
        missing_by_id={"RES-DEFECT": ("participant_titles",)},
        protocol_mode=protocol_mode,
    )
    [(doc_ref, _)] = materials.document_rows("rescue_record", snapshot=snapshot)
    assert raw.reason_code == "requirement_violated"
    assert raw.positive_document_refs == (doc_ref,)
    assert reduced.final_state.value == "non_compliant"
    assert reduced.reason_code == "requirement_violated"
    assert envelope["status"] == "non_compliant"
    assert envelope["evidence"]
    assert envelope["evidence"][0]["source_ref"].startswith("src_")


@pytest.mark.asyncio
async def test_090102_two_distinct_rescue_records_only_binds_defective_doc():
    """场景 11：两份不同抢救记录，规范明确禁止跨篇拼接；仅缺陷篇进入 positive_document_refs。"""
    snapshot, materials, raw, reduced, _canonical, envelope = await _run_090102(
        rescue_rows=[
            _rescue_row("RES-OK"),
            _rescue_row("RES-BAD", missing=("rescue_outcome",)),
        ],
        missing_by_id={"RES-BAD": ("rescue_outcome",)},
        protocol_mode="cdm-auto-v1",
    )
    by_id = {row["document_id"]: ref for ref, row in materials.document_rows("rescue_record", snapshot=snapshot)}
    assert raw.positive_document_refs == (by_id["RES-BAD"],)
    assert reduced.final_state.value == "non_compliant"
    assert envelope["status"] == "non_compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,kwargs,expected_reason",
    [
        ("zero_rows_both_not_applicable_gap", {"rescue_rows": [], "order_rows": []}, "source_readiness_unproven"),
        ("missing_record_after_order_gap", {"rescue_rows": [], "order_rows": [{"order_id": "O1", "status_state": "effective"}]}, "source_readiness_unproven"),
        ("table_missing", {"rescue_rows": [], "status_overrides": {"rescue_record": "table_missing"}, "unavailable_sources": frozenset({"rescue_record"})}, "source_unavailable"),
        ("columns_missing", {"rescue_rows": [_rescue_row("R1", missing=("participant_titles",))], "missing_by_id": {"R1": ("participant_titles",)}, "status_overrides": {"rescue_record": "columns_missing"}}, "source_readiness_unproven"),
        ("truncated", {"rescue_rows": [_rescue_row("R1")], "truncated_sources": frozenset({"rescue_record"})}, "source_truncated"),
        ("empty_body", {"rescue_rows": [_rescue_row("R1", body="")]}, "required_field_missing"),
        ("missing_document_id", {"rescue_rows": [_rescue_row("", missing=("participant_titles",))], "missing_by_id": {"": ("participant_titles",)}}, "source_readiness_unproven"),
        (
            "duplicate_document_id_ambiguous",
            {
                "rescue_rows": [
                    _rescue_row("DUP-1", missing=("participant_titles",)),
                    _rescue_row("DUP-1"),
                ],
                "missing_by_id": {"DUP-1": ("participant_titles",)},
            },
            "source_readiness_unproven",
        ),
    ],
)
async def test_090102_missing_truncated_empty_unidentified_or_ambiguous_stays_data_gap(case_name, kwargs, expected_reason):
    """场景 4/5/6/7/8/9/10/12：缺记录、缺表/缺列、截断、空正文、无身份、重复 document_id 均不得放行。"""
    _snapshot, _materials, raw, reduced, _canonical, envelope = await _run_090102(
        protocol_mode="cdm-auto-v1",
        **kwargs,
    )
    assert raw.positive_document_refs == (), case_name
    assert reduced.final_state.value == "data_gap", case_name
    assert reduced.reason_code == expected_reason, case_name
    assert envelope["status"] == "data_gap", case_name


@pytest.mark.asyncio
async def test_090102_legacy_empty_sources_stays_not_applicable():
    """场景 12/13：旧协议零行保持 not_applicable，不改变旧协议语义。"""
    _snapshot, _materials, _raw, reduced, _canonical, envelope = await _run_090102(
        rescue_rows=[],
        order_rows=[],
        protocol_mode="legacy",
    )
    assert reduced.final_state.value == "not_applicable"
    assert envelope["status"] == "not_applicable"


# ===========================================================================
# 2. LX0609-08-01-05 (出院诊疗经过内容完整性)
# ===========================================================================

DC_TEXT = "入院后予头孢曲松抗感染治疗。发热消退，咳嗽较前减轻。出院时体温正常、能自主活动。"
DC_SURGERY = "腹腔镜胆囊切除术。"
DC_BASIS = {
    "treatment": {"present": "已写明抗感染方案", "missing": "未写明诊疗措施"},
    "evolution": {"present": "已写明发热消退演变", "missing": "未写明病情演变"},
    "outcome": {"present": "已写明出院转归", "missing": "未写明疗效转归"},
}


def _dc_atom(state: str = "present", span: int = 1):
    return {
        "state": state,
        "span_id": span if state != "missing" else None,
        "conflict_span_id": span if state == "uncertain" else None,
        "conflict_kind": "meaning" if state == "uncertain" else "none",
    }


def _dc_payload(
    *,
    discharge_count: int = 1,
    missing_by_doc: Mapping[int, str] | None = None,
    event_count: int = 0,
    event_missing_docs: Sequence[int] = (),
):
    missing_map = dict(missing_by_doc or {})
    discharges = []
    for doc_idx in range(1, discharge_count + 1):
        miss = missing_map.get(doc_idx)
        discharges.append(
            {
                "document_index": doc_idx,
                "fields": {
                    field: {
                        **_dc_atom("missing" if miss == field else "present", span_idx),
                        "basis": DC_BASIS[field]["missing" if miss == field else "present"],
                    }
                    for span_idx, field in enumerate(dc_stages.FIELDS, 1)
                },
            }
        )
    events = []
    for ev_id in range(1, event_count + 1):
        events.append(
            {
                "event_id": ev_id,
                "matches": [
                    {
                        "document_index": doc_idx,
                        **_dc_atom("missing" if doc_idx in event_missing_docs else "present", 1),
                    }
                    for doc_idx in range(1, discharge_count + 1)
                ],
            }
        )
    return {
        "A": {"schema_version": f"{DC_SCHEMA}-A", "discharges": discharges},
        "C": {"schema_version": f"{DC_SCHEMA}-C", "events": events},
    }


class _DCStubLLM:
    def __init__(self, payloads: Mapping[str, Any]):
        self.payloads = payloads
        self.calls: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs) -> dict[str, Any]:
        self.calls.append(prompt)
        stage = prompt.splitlines()[0][-1]
        return {
            "content": json.dumps(self.payloads[stage], ensure_ascii=False),
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            "response_time": 0.1,
        }


async def _run_080105(
    *,
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    llm_payload: Mapping[str, Any] | None = None,
    protocol_mode: str = "cdm-auto-v1",
    status_overrides: Mapping[str, str] | None = None,
    truncated_sources: frozenset[str] = frozenset(),
    unavailable_sources: frozenset[str] = frozenset(),
    metrics_out: dict[str, Any] | None = None,
):
    all_sources = tuple(dict.fromkeys((*DC_SOURCES, "death_record", "inpat_registration")))
    snapshot, materials, scopes = _build_session(
        source_keys=all_sources,
        rows_by_source=rows_by_source,
        protocol_mode=protocol_mode,
        status_overrides=status_overrides,
        truncated_sources=truncated_sources,
        unavailable_sources=unavailable_sources,
    )
    client = _DCStubLLM(llm_payload or _dc_payload())
    with _activate_protocol(scopes):
        executed = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_080105,),
            decision_rule_ids=(RULE_080105,),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=client,
        )
        [raw] = executed.decisions
        reduced, canonical, envelope = _finalize_to_envelope(
            rule_id=RULE_080105,
            raw_decision=raw,
            customer_display_facts=dict(executed.customer_display_facts),
            snapshot=snapshot,
            materials=materials,
        )
    if metrics_out is not None:
        metrics_out.update(
            llm_call_count=executed.llm_call_count,
            stub_calls=len(client.calls),
            scopes=scopes,
            consumed_sources=tuple(obs.source_key for obs in snapshot.observations),
        )
    return snapshot, materials, raw, reduced, canonical, envelope


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["cdm-auto-v1", "legacy"])
async def test_080105_compliant_with_derived_diagnosis_remains_compliant(protocol_mode):
    """场景 1/13/14：完整出院记录 + 派生诊断在双协议下均保持 compliant。"""
    discharge = {
        "document_id": "DIS-OK",
        "document_title": "出院记录",
        "treatment_course": DC_TEXT,
        "record_content": f"诊疗经过：{DC_TEXT}\n出院诊断：1. 社区获得性肺炎。",
    }
    derived = document_diagnoses("discharge_record_diagnosis", (discharge,))
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], "discharge_record_diagnosis": derived},
        status_overrides={"discharge_record_diagnosis": "table_missing"},
        protocol_mode=protocol_mode,
    )
    assert raw.positive_document_refs == ()
    assert reduced.final_state.value == "compliant"
    assert envelope["status"] == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["cdm-auto-v1", "legacy"])
async def test_080105_stage_a_missing_field_delivers_non_compliant(protocol_mode):
    """场景 2/3/13/14：阶段 A 缺病情演变在 cdm-auto-v1 下输出确定问题与出院记录 source_ref。"""
    discharge = {
        "document_id": "DIS-MISS-A",
        "document_title": "出院记录",
        "treatment_course": DC_TEXT,
        "record_content": f"诊疗经过：{DC_TEXT}\n出院诊断：1. 社区获得性肺炎。",
    }
    derived = document_diagnoses("discharge_record_diagnosis", (discharge,))
    snap, mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], "discharge_record_diagnosis": derived},
        llm_payload=_dc_payload(missing_by_doc={1: "evolution"}),
        status_overrides={"discharge_record_diagnosis": "table_missing"},
        protocol_mode=protocol_mode,
    )
    [(dis_ref, _)] = mat.document_rows("discharge_record", snapshot=snap)
    assert raw.reason_code == "requirement_violated"
    assert raw.positive_document_refs == (dis_ref,)
    assert reduced.final_state.value == "non_compliant"
    assert envelope["status"] == "non_compliant"
    assert any(item["source_ref"].startswith("src_") for item in envelope["evidence"])


@pytest.mark.asyncio
async def test_080105_stage_c_omitted_surgery_event_binds_both_discharge_and_event_refs():
    """场景 2/3/14：阶段 C 已取得具备正向执行依据的实际手术但出院记录未提及，同时绑定出院与手术文书。"""
    discharge = {"document_id": "DIS-C1", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    surgery = {
        "document_id": "SURG-C1",
        "surgery_name": DC_SURGERY,
        "surgery_begin_time": "2026-12-02 09:00:00",
        "surgery_end_time": "2026-12-02 10:20:00",
        "surgery_process": "全麻下行腹腔镜胆囊切除术，术中见胆囊充血水肿，顺利切除胆囊，术毕安返病房。",
        "record_content": "全麻下行腹腔镜胆囊切除术，术中见胆囊充血水肿，顺利切除胆囊，术毕安返病房。",
    }
    snap, mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], "surgery_record": [surgery]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    [(dis_ref, _)] = mat.document_rows("discharge_record", snapshot=snap)
    [(surg_ref, _)] = mat.document_rows("surgery_record", snapshot=snap)
    assert raw.positive_document_refs == (dis_ref, surg_ref)
    assert reduced.final_state.value == "non_compliant"
    assert envelope["status"] == "non_compliant"
    assert len(envelope["evidence"]) == 2
    assert all(item["source_ref"].startswith("src_") for item in envelope["evidence"])


@pytest.mark.asyncio
async def test_080105_mixed_full_and_empty_shell_discharge_does_not_emit_defect_for_shell():
    """场景 8：混合 1 份完整出院记录 + 1 份仅含模板出院医嘱的空壳行时，空壳行不得作为正向缺陷证据。"""
    full_row = {"document_id": "DIS-FULL", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    shell_row = {"document_id": "DIS-SHELL", "treatment_course": "", "record_content": "", "discharge_order": "出院医嘱："}
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [full_row, shell_row]},
        llm_payload=_dc_payload(discharge_count=2, missing_by_doc={2: "evolution"}),
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == ()
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "source_readiness_unproven"
    assert envelope["status"] == "data_gap"


@pytest.mark.asyncio
async def test_080105_corrupted_derived_diagnosis_under_table_missing_still_fails_closed():
    """场景 6：诊断子表 table_missing 且行内容无法由父文书复算时，即使阶段 A 判缺失也不得绕过缺表门控。"""
    discharge = {
        "document_id": "DIS-TAMPER",
        "treatment_course": DC_TEXT,
        "record_content": f"诊疗经过：{DC_TEXT}\n出院诊断：1. 社区获得性肺炎。",
    }
    tampered_diag = [
        {"document_id": "DIS-TAMPER", "diagnosis_no": "1", "diagnosis_type": "出院诊断", "diagnosis_name": "篡改诊断"}
    ]
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], "discharge_record_diagnosis": tampered_diag},
        llm_payload=_dc_payload(missing_by_doc={1: "evolution"}),
        status_overrides={"discharge_record_diagnosis": "table_missing"},
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == ()
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "source_readiness_unproven"
    assert envelope["status"] == "data_gap"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,rows_by_source,llm_payload,extra,expected_reason",
    [
        ("zero_discharge_rows", {}, None, {}, "source_readiness_unproven"),
        (
            "discharge_table_missing",
            {},
            None,
            {"status_overrides": {"discharge_record": "table_missing"}, "unavailable_sources": frozenset({"discharge_record"})},
            "source_unavailable",
        ),
        (
            "discharge_truncated",
            {"discharge_record": [{"document_id": "D1", "treatment_course": DC_TEXT, "record_content": DC_TEXT}]},
            None,
            {"truncated_sources": frozenset({"discharge_record"})},
            "source_truncated",
        ),
        (
            "empty_shell_only",
            {"discharge_record": [{"document_id": "D1", "treatment_course": "", "record_content": "", "discharge_order": "出院医嘱："}]},
            None,
            {},
            "source_readiness_unproven",
        ),
        (
            "foreign_diagnosis_parent_mismatch",
            {
                "discharge_record": [{"document_id": "D1", "treatment_course": DC_TEXT, "record_content": DC_TEXT}],
                "discharge_record_diagnosis": [{"document_id": "FOREIGN-DOC", "diagnosis_name": "肺炎"}],
            },
            None,
            {},
            "source_readiness_unproven",
        ),
        (
            "event_without_identity",
            {
                "discharge_record": [{"document_id": "D1", "treatment_course": DC_TEXT, "record_content": DC_TEXT}],
                "surgery_record": [{"surgery_name": DC_SURGERY, "record_content": DC_SURGERY}],
            },
            _dc_payload(event_count=1, event_missing_docs=(1,)),
            {},
            "source_readiness_unproven",
        ),
        (
            "duplicate_discharge_document_id_ambiguous",
            {
                "discharge_record": [
                    {"document_id": "DUP-DIS", "treatment_course": DC_TEXT, "record_content": DC_TEXT},
                    {"document_id": "DUP-DIS", "treatment_course": DC_TEXT + "补充", "record_content": DC_TEXT + "补充"},
                ]
            },
            _dc_payload(discharge_count=2, missing_by_doc={1: "evolution"}),
            {},
            "source_readiness_unproven",
        ),
        (
            "death_case_not_applicable_unproven_under_auto",
            {
                "discharge_record": [],
                "death_record": [{"document_id": "DEATH-1", "death_datetime": "2026-12-08 10:00:00", "record_content": "死亡记录"}],
            },
            None,
            {},
            "source_readiness_unproven",
        ),
    ],
)
async def test_080105_gap_and_safety_boundaries(case_name, rows_by_source, llm_payload, extra, expected_reason):
    """场景 4/5/6/7/8/9/10/12：零行、缺表、截断、空壳、跨文书错配、无身份事件、重复 ID、死亡不适用均守住边界。"""
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source=rows_by_source,
        llm_payload=llm_payload,
        protocol_mode="cdm-auto-v1",
        **extra,
    )
    assert raw.positive_document_refs == (), case_name
    assert reduced.final_state.value == "data_gap", case_name
    assert reduced.reason_code == expected_reason, case_name
    assert envelope["status"] == "data_gap", case_name


@pytest.mark.asyncio
async def test_080105_two_distinct_non_shell_discharges_binds_only_defective_doc():
    """场景 11：两份不同编号非空壳出院记录，规范逐份核对；仅缺陷篇进入 positive_document_refs。"""
    d1 = {"document_id": "DIS-1", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    d2 = {"document_id": "DIS-2", "treatment_course": DC_TEXT + "补充说明。", "record_content": DC_TEXT + "补充说明。"}
    snap, mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [d1, d2]},
        llm_payload=_dc_payload(discharge_count=2, missing_by_doc={2: "outcome"}),
        protocol_mode="cdm-auto-v1",
    )
    by_id = {row["document_id"]: ref for ref, row in mat.document_rows("discharge_record", snapshot=snap)}
    assert raw.positive_document_refs == (by_id["DIS-2"],)
    assert reduced.final_state.value == "non_compliant"
    assert envelope["status"] == "non_compliant"


# ===========================================================================
# 3. LX0609-12-01-01 (首次病程与入院记录不合理复制)
# ===========================================================================

COPY_TEXT = "患者3天前无明显诱因出现咳嗽、咯痰伴发热，最高体温38.6度，外院抗感染效果欠佳，今来我院就诊收住入院。"
DIFF_TEXT = "老年男性，急性起病，咳嗽发热3天，双肺闻及湿啰音，血常规提示白细胞升高，拟社区获得性肺炎收入院。"


async def _run_120101(
    *,
    admission_rows: Sequence[Mapping[str, Any]] = (),
    first_course_rows: Sequence[Mapping[str, Any]] = (),
    protocol_mode: str = "cdm-auto-v1",
    status_overrides: Mapping[str, str] | None = None,
    truncated_sources: frozenset[str] = frozenset(),
    unavailable_sources: frozenset[str] = frozenset(),
    metrics_out: dict[str, Any] | None = None,
):
    sources = ("admission_record", "first_course_record")
    rows_by_source = {
        "admission_record": list(admission_rows),
        "first_course_record": list(first_course_rows),
    }
    snapshot, materials, scopes = _build_session(
        source_keys=sources,
        rows_by_source=rows_by_source,
        protocol_mode=protocol_mode,
        status_overrides=status_overrides,
        truncated_sources=truncated_sources,
        unavailable_sources=unavailable_sources,
    )
    with _activate_protocol(scopes):
        executed = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(RULE_120101,),
            decision_rule_ids=(RULE_120101,),
            wrapper_rules=[get_luxian_0609_rule(RULE_120101)],
            evidence_payload=None,
            llm_client=None,
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )
        [raw] = executed.decisions
        reduced, canonical, envelope = _finalize_to_envelope(
            rule_id=RULE_120101,
            raw_decision=raw,
            customer_display_facts=dict(executed.customer_display_facts),
            snapshot=snapshot,
            materials=materials,
        )
    if metrics_out is not None:
        metrics_out.update(
            llm_call_count=executed.llm_call_count,
            stub_calls=0,
            scopes=scopes,
            consumed_sources=tuple(obs.source_key for obs in snapshot.observations),
        )
    return snapshot, materials, raw, reduced, canonical, envelope


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol_mode", ["cdm-auto-v1", "legacy"])
async def test_120101_structured_columns_non_identical_is_compliant(protocol_mode):
    """场景 1/13/14：结构化栏目不同内容在双协议下均为 compliant，不产生 positive_document_refs。"""
    _snap, _mat, raw, reduced, _can, envelope = await _run_120101(
        admission_rows=[{"document_id": "A1", "history_of_present_illness": COPY_TEXT, "record_content": f"现病史：{COPY_TEXT}"}],
        first_course_rows=[{"document_id": "F1", "case_characteristic": DIFF_TEXT, "record_content": f"病例特点：{DIFF_TEXT}"}],
        protocol_mode=protocol_mode,
    )
    assert raw.positive_document_refs == ()
    assert reduced.final_state.value == "compliant"
    assert envelope["status"] == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_record_content", [True, False])
async def test_120101_structured_columns_exact_copy_delivers_non_compliant_under_cdm_auto(with_record_content):
    """场景 2/3/14：结构化栏目完全复制（含 record_content 有正文与 body_empty 两种真实 CDM 形态）均输出确定问题。"""
    snap, mat, raw, reduced, _can, envelope = await _run_120101(
        admission_rows=[{
            "document_id": "A-STRUCT",
            "history_of_present_illness": COPY_TEXT,
            "record_content": f"现病史：{COPY_TEXT}" if with_record_content else "",
        }],
        first_course_rows=[{
            "document_id": "F-STRUCT",
            "case_characteristic": COPY_TEXT,
            "record_content": f"病例特点：{COPY_TEXT}" if with_record_content else "",
        }],
        protocol_mode="cdm-auto-v1",
    )
    [(adm_ref, _)] = mat.document_rows("admission_record", snapshot=snap)
    [(fc_ref, _)] = mat.document_rows("first_course_record", snapshot=snap)
    assert raw.reason_code == "requirement_violated"
    assert raw.positive_document_refs == (adm_ref, fc_ref)
    assert reduced.final_state.value == "non_compliant"
    assert envelope["status"] == "non_compliant"
    assert len(envelope["evidence"]) == 2
    assert all(item["source_ref"].startswith("src_") for item in envelope["evidence"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,adm_rows,fc_rows,extra,expected_reason",
    [
        ("zero_rows_missing_first_course", [{"document_id": "A1", "history_of_present_illness": COPY_TEXT, "record_content": COPY_TEXT}], [], {}, "source_readiness_unproven"),
        ("table_missing", [], [], {"status_overrides": {"admission_record": "table_missing"}, "unavailable_sources": frozenset({"admission_record"})}, "source_unavailable"),
        ("columns_missing", [{"document_id": "A1", "history_of_present_illness": COPY_TEXT}], [{"document_id": "F1", "case_characteristic": COPY_TEXT}], {"status_overrides": {"first_course_record": "columns_missing"}}, "source_readiness_unproven"),
        ("truncated", [{"document_id": "A1", "history_of_present_illness": COPY_TEXT, "record_content": COPY_TEXT}], [{"document_id": "F1", "case_characteristic": COPY_TEXT, "record_content": COPY_TEXT}], {"truncated_sources": frozenset({"first_course_record"})}, "source_truncated"),
        ("empty_body_and_empty_structured", [{"document_id": "A1", "history_of_present_illness": "", "record_content": ""}], [{"document_id": "F1", "case_characteristic": "", "record_content": ""}], {}, "required_field_missing"),
        ("placeholder_structured_value", [{"document_id": "A1", "history_of_present_illness": "待填写现病史", "record_content": COPY_TEXT}], [{"document_id": "F1", "case_characteristic": "待填写现病史", "record_content": COPY_TEXT}], {}, "required_field_missing"),
        ("missing_document_id", [{"document_id": "", "history_of_present_illness": COPY_TEXT, "record_content": COPY_TEXT}], [{"document_id": "F1", "case_characteristic": COPY_TEXT, "record_content": COPY_TEXT}], {}, "source_readiness_unproven"),
        (
            "multiple_first_course_records_non_unique_or_overturnable",
            [{"document_id": "A1", "history_of_present_illness": COPY_TEXT, "record_content": COPY_TEXT}],
            [
                {"document_id": "F1", "case_characteristic": COPY_TEXT, "record_content": COPY_TEXT},
                {"document_id": "F2", "case_characteristic": DIFF_TEXT, "record_content": DIFF_TEXT},
            ],
            {},
            "source_readiness_unproven",
        ),
    ],
)
async def test_120101_safety_boundaries_stay_data_gap_under_cdm_auto(case_name, adm_rows, fc_rows, extra, expected_reason):
    """场景 4/5/6/7/8/9/10/11/12：缺文书、缺表/缺列、截断、空正文、占位词、空 ID、多份首程关联不唯一均守住待核。"""
    _snap, _mat, raw, reduced, _can, envelope = await _run_120101(
        admission_rows=adm_rows,
        first_course_rows=fc_rows,
        protocol_mode="cdm-auto-v1",
        **extra,
    )
    assert raw.positive_document_refs == (), case_name
    assert reduced.final_state.value == "data_gap", case_name
    assert reduced.reason_code == expected_reason, case_name
    assert envelope["status"] == "data_gap", case_name


@pytest.mark.asyncio
async def test_120101_legacy_counterpart_preserves_not_applicable_and_non_compliant():
    """场景 12/13：旧协议对照保持零行 not_applicable 与结构化复制 non_compliant。"""
    _, _, _, na_reduced, _, _ = await _run_120101(admission_rows=[], first_course_rows=[], protocol_mode="legacy")
    assert na_reduced.final_state.value == "not_applicable"
    _, _, _, nc_reduced, _, _ = await _run_120101(
        admission_rows=[{"document_id": "A1", "history_of_present_illness": COPY_TEXT, "record_content": COPY_TEXT}],
        first_course_rows=[{"document_id": "F1", "case_characteristic": COPY_TEXT, "record_content": COPY_TEXT}],
        protocol_mode="legacy",
    )
    assert nc_reduced.final_state.value == "non_compliant"


# ===========================================================================
# 4. LX0609-06-02-02 (病理取材相关记录) — 明确保持暂不可修（场景 B/C 保护对照）
# ===========================================================================

class _PathologyNotDocumentedLLM:
    async def generate(self, prompt: str, **_kwargs) -> dict[str, Any]:
        from app.services.luxian_0609.pathology_documentation_extraction import SCHEMA_VERSION
        payload_in = json.loads(prompt.split("INPUT_JSON=", 1)[1])
        event_ids = [ev["event"] for ev in payload_in["pathology_events"]]
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "schema_version": SCHEMA_VERSION,
                                "events": [
                                    {"event": ev_id, "state": "not_documented", "document": None, "quote": None}
                                    for ev_id in event_ids
                                ],
                            },
                            ensure_ascii=False,
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            "response_time": 0.1,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "protocol_mode,expected_state",
    [
        ("cdm-auto-v1", "data_gap"),
        ("legacy", "non_compliant"),
        # 反事实：仅人工开启完整覆盖时才可判定全集未记录
        ("counterfactual_complete", "non_compliant"),
    ],
)
async def test_060202_remains_blocked_under_cdm_auto_because_unseen_surgery_can_overturn(
    protocol_mode, expected_state
):
    """确认 LX0609-06-02-02 属场景 C（无外键证明病理来自当前唯一手术），在 cdm-auto-v1 下必须保持 data_gap。"""
    sources = (
        "pathology_exam_master",
        "pathology_exam_report",
        "surgery_record",
        "daily_course_record",
        "postsurg_firstcourse_record",
        "surgery_application",
        "anesthesia_record",
    )
    rows_by_source = {
        "pathology_exam_master": [{"pathology_id": "PATH-1", "specimen_name": "胃窦黏膜活检", "request_datetime": "2026-12-03 10:00:00"}],
        "pathology_exam_report": [{"pathology_id": "PATH-1", "specimen_name": "胃窦黏膜活检", "diagnosis": "慢性萎缩性胃炎", "report_datetime": "2026-12-05 15:00:00", "record_content": "胃窦黏膜慢性萎缩性胃炎。"}],
        "surgery_record": [{"document_id": "SURG-1", "surgery_name": "腹腔镜胆囊切除术", "surgery_process": "常规切除胆囊，止血关腹。", "record_content": "常规切除胆囊，止血关腹。"}],
        "daily_course_record": [],
        "postsurg_firstcourse_record": [],
        "surgery_application": [],
        "anesthesia_record": [],
    }
    snapshot, materials, scopes = _build_session(
        source_keys=sources,
        rows_by_source=rows_by_source,
        protocol_mode=protocol_mode,
    )
    with _activate_protocol(scopes):
        executed = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=(RULE_060202,),
            decision_rule_ids=(RULE_060202,),
            wrapper_rules=[get_luxian_0609_rule(RULE_060202)],
            institute_id="SYNTH-INST",
            patient_id="SYNTH-PAT",
            visit_id="SYNTH-VISIT",
            source_schema="cdm",
            evidence_payload=None,
            llm_client=_PathologyNotDocumentedLLM(),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )
        [raw] = executed.decisions
        reduced, _can, envelope = _finalize_to_envelope(
            rule_id=RULE_060202,
            raw_decision=raw,
            customer_display_facts=dict(executed.customer_display_facts),
            snapshot=snapshot,
            materials=materials,
        )
    assert raw.positive_document_refs == ()
    assert reduced.final_state.value == expected_state
    assert envelope["status"] == expected_state
    if protocol_mode == "cdm-auto-v1":
        assert reduced.reason_code == "source_readiness_unproven"


@pytest.mark.asyncio
async def test_mixed_valid_defective_doc_and_unidentified_companion_preserves_envelope_evidence():
    """对抗回归：有效 ID 缺陷文书与无 ID 伴随文书同住院混排时，医生端仍保留有效脱敏 source_ref 证据。"""
    _, _, raw_09, red_09, _, env_09 = await _run_090102(
        rescue_rows=[_rescue_row("RES-VALID", missing=("participant_titles",)), _rescue_row("")],
        missing_by_id={"RES-VALID": ("participant_titles",)},
        protocol_mode="cdm-auto-v1",
    )
    assert red_09.final_state.value == "non_compliant"
    assert len(raw_09.positive_document_refs) == 1
    assert len(env_09["evidence"]) == 1
    assert env_09["evidence"][0]["source_ref"].startswith("src_")

    _, _, raw_08, red_08, _, env_08 = await _run_080105(
        rows_by_source={
            "discharge_record": [{"document_id": "DIS-VALID", "treatment_course": DC_TEXT, "record_content": DC_TEXT}],
            "surgery_record": [{"surgery_name": DC_SURGERY, "record_content": DC_SURGERY}],
        },
        llm_payload=_dc_payload(missing_by_doc={1: "evolution"}, event_count=1, event_missing_docs=()),
        protocol_mode="cdm-auto-v1",
    )
    assert red_08.final_state.value == "non_compliant"
    assert len(raw_08.positive_document_refs) == 1
    assert len(env_08["evidence"]) == 1
    assert env_08["evidence"][0]["source_ref"].startswith("src_")


@pytest.mark.asyncio
async def test_forged_or_cross_visit_positive_document_ref_is_rejected_by_binding():
    """场景 9：伪造或跨住院文书引用作为 positive_document_refs 时，decision_binding 必须拒绝。"""
    from dataclasses import replace

    snapshot, materials, raw, _, _, _ = await _run_090102(
        rescue_rows=[_rescue_row("RES-FORGE", missing=("participant_titles",))],
        missing_by_id={"RES-FORGE": ("participant_titles",)},
        protocol_mode="cdm-auto-v1",
    )
    forged_ref = "f" * 64
    forged = replace(raw, fact_refs=(*raw.fact_refs, forged_ref), positive_document_refs=(forged_ref,))
    [rejected] = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=(forged,),
        expected_rule_ids=(RULE_090102,),
        snapshot=snapshot,
        evidence_materials=materials,
    )
    assert rejected.final_state.value == "technical_error"
    assert rejected.reason_code == "snapshot_mismatch"


# ===========================================================================
# 5. Codex PR #182 独立复审 5 项 P1 永久反例回归（全部验证到医生端文案与证据归属）
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placeholder",
    [
        "请输入病历内容",
        "暂无相关资料",
        "请填写相关内容",
        "请在此输入病历内容",
        "此处填写现病史",
        "暂无相关病历资料",
        "记录内容待补充",
    ],
)
@pytest.mark.parametrize("via_body", [False, True])
async def test_p1_1_120101_template_placeholders_never_produce_copy_defect(placeholder, via_body):
    """P1-1：结构化栏目与正文提取栏目的相同模板占位文本，在 cdm-auto-v1 下必须保持 data_gap。"""
    if via_body:
        adm_row = {"document_id": "A-PH", "history_of_present_illness": "", "record_content": f"现病史：{placeholder}\n既往史：体健。"}
        fc_row = {"document_id": "F-PH", "case_characteristic": "", "record_content": f"病例特点：{placeholder}\n诊断依据：待查。"}
    else:
        adm_row = {"document_id": "A-PH", "history_of_present_illness": placeholder, "record_content": COPY_TEXT}
        fc_row = {"document_id": "F-PH", "case_characteristic": placeholder, "record_content": DIFF_TEXT}
    _snap, _mat, raw, reduced, _can, envelope = await _run_120101(
        admission_rows=[adm_row],
        first_course_rows=[fc_row],
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == ()
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "required_field_missing"
    assert envelope["status"] == "data_gap"
    assert "缺少入院记录现病史或首次病程记录病例特点" in str(envelope.get("conclusion") or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,rows",
    [
        ("empty_document_id_complete_rescue", [_rescue_row("")]),
        (
            "duplicate_document_id_different_times_complete_rescue",
            [
                _rescue_row("RES-DUP", record_time="2026-12-05 09:30:00"),
                _rescue_row("RES-DUP", record_time="2026-12-06 14:20:00"),
            ],
        ),
    ],
)
async def test_p1_2_090102_missing_or_duplicate_document_id_never_outputs_compliant(case_name, rows):
    """P1-2：抢救记录缺失或重复 document_id 时，不得输出 compliant（也不得出现无证据或证据数不符的合规结论）。"""
    _snap, _mat, raw, reduced, canonical, envelope = await _run_090102(
        rescue_rows=rows,
        order_rows=[],
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == (), case_name
    assert reduced.final_state.value == "data_gap", case_name
    assert reduced.reason_code == "source_readiness_unproven", case_name
    assert canonical["status"] == "data_gap", case_name
    assert envelope["status"] == "data_gap", case_name
    assert "均有可验证记录" not in str(envelope.get("conclusion") or "")


@pytest.mark.asyncio
async def test_p1_2_090102_two_distinct_complete_rescues_compliant_with_matching_evidence_count():
    """P1-2 正对照：两份编号唯一且完整的抢救记录正常合规，证据数量与核对份数严格一致。"""
    _snap, _mat, _raw, reduced, _can, envelope = await _run_090102(
        rescue_rows=[
            _rescue_row("RES-OK-1", record_time="2026-12-05 09:30:00"),
            _rescue_row("RES-OK-2", record_time="2026-12-06 14:20:00"),
        ],
        order_rows=[],
        protocol_mode="cdm-auto-v1",
    )
    assert reduced.final_state.value == "compliant"
    assert envelope["status"] == "compliant"
    assert len(envelope["evidence"]) == 2
    assert all(item["source_ref"].startswith("src_") for item in envelope["evidence"])


@pytest.mark.asyncio
async def test_p1_3_090102_unbindable_rescue_defect_never_leaks_into_findings_or_missing_fields():
    """P1-3：第一篇有效编号缺职称（含抢救措施），第二篇空编号缺抢救措施时，确定问题与文案绝不指控抢救措施缺失。"""
    snap, mat, raw, reduced, canonical, envelope = await _run_090102(
        rescue_rows=[
            _rescue_row("RES-VALID", missing=("participant_titles",)),
            _rescue_row("", missing=("rescue_measures",)),
        ],
        missing_by_id={"RES-VALID": ("participant_titles",), "": ("rescue_measures",)},
        protocol_mode="cdm-auto-v1",
    )
    valid_ref = next(ref for ref, row in mat.document_rows("rescue_record", snapshot=snap) if row["document_id"] == "RES-VALID")
    assert raw.positive_document_refs == (valid_ref,)
    assert reduced.final_state.value == "non_compliant"
    assert canonical["customer_display_facts"]["missing_fields"] == ["participant_titles"]
    assert envelope["status"] == "non_compliant"
    assert len(envelope["evidence"]) == 1
    assert envelope["evidence"][0]["source_ref"].startswith("src_")
    doctor_text = f"{envelope.get('conclusion', '')} {envelope.get('findings', '')} {envelope.get('suggestion', '')}"
    assert "专业技术职称" in doctor_text
    assert "抢救措施" not in str(envelope.get("conclusion") or "")
    assert "抢救措施" not in str(envelope.get("findings") or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,surgery_row",
    [
        (
            "time_only_surgery_shell",
            {"document_id": "SURG-TIME-ONLY", "surgery_begin_time": "2026-12-03 09:00:00", "surgery_name": "", "surgery_process": "", "record_content": ""},
        ),
        (
            "placeholder_name_surgery_shell",
            {"document_id": "SURG-NONE", "surgery_name": "无", "surgery_process": "", "record_content": ""},
        ),
    ],
)
async def test_p1_4_080105_time_only_or_placeholder_surgery_never_proves_stage_c_defect(case_name, surgery_row):
    """P1-4：仅有手术时间或占位名称“无”的手术记录不得作为出院记录漏写手术的确定问题依据。"""
    discharge = {"document_id": "DIS-P14", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], "surgery_record": [surgery_row]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == (), case_name
    assert reduced.final_state.value == "data_gap", case_name
    assert reduced.reason_code == "source_readiness_unproven", case_name
    assert envelope["status"] == "data_gap", case_name


@pytest.mark.asyncio
async def test_p1_4_080105_stage_a_defect_plus_shell_surgery_missing_fails_closed_for_consistency():
    """P1-4 + P1-3 一致性保护：阶段 A 缺项叠加阶段 C 空壳手术漏写指控时，拒绝混出未核实手术指控。"""
    discharge = {"document_id": "DIS-MIX", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    shell_surgery = {"document_id": "SURG-SHELL", "surgery_name": "无", "record_content": ""}
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], "surgery_record": [shell_surgery]},
        llm_payload=_dc_payload(missing_by_doc={1: "evolution"}, event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == ()
    assert reduced.final_state.value == "data_gap"
    assert envelope["status"] == "data_gap"


@pytest.mark.asyncio
async def test_p1_5_080105_duplicate_event_id_and_multi_version_discharge_are_blocked():
    """P1-5：重复手术 document_id 与同 document_id 不同 source_version_key 的出院记录均不得放行确定问题。"""
    discharge = {"document_id": "DIS-OK-1", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    dup_surgeries = [
        {"document_id": "SURG-DUP", "surgery_name": "腹腔镜胆囊切除术", "record_content": "腹腔镜胆囊切除术过程。"},
        {"document_id": "SURG-DUP", "surgery_name": "胆总管探查术", "record_content": "胆总管探查术过程。"},
    ]
    _s1, _m1, raw1, red1, _c1, env1 = await _run_080105(
        rows_by_source={"discharge_record": [discharge], "surgery_record": dup_surgeries},
        llm_payload=_dc_payload(event_count=2, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert raw1.positive_document_refs == ()
    assert red1.final_state.value == "data_gap"
    assert red1.reason_code == "source_readiness_unproven"
    assert env1["status"] == "data_gap"

    versioned_discharges = [
        {"document_id": "DIS-SAME-ID", "source_version_key": "discharge_record::DIS-SAME-ID::v1", "treatment_course": DC_TEXT, "record_content": DC_TEXT},
        {"document_id": "DIS-SAME-ID", "source_version_key": "discharge_record::DIS-SAME-ID::v2", "treatment_course": DC_TEXT + "修订版。", "record_content": DC_TEXT + "修订版。"},
    ]
    _s2, _m2, raw2, red2, _c2, env2 = await _run_080105(
        rows_by_source={"discharge_record": versioned_discharges},
        llm_payload=_dc_payload(discharge_count=2, missing_by_doc={1: "evolution"}),
        protocol_mode="cdm-auto-v1",
    )
    assert raw2.positive_document_refs == ()
    assert red2.final_state.value == "data_gap"
    assert red2.reason_code == "source_readiness_unproven"
    assert env2["status"] == "data_gap"


# ===========================================================================
# 6. Codex PR #182 第二轮复审 4 项 P1 永久反例与正对照回归
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,event_source,event_row",
    [
        (
            "surgery_cancelled_text",
            "surgery_record",
            {"document_id": "SURG-CAN", "surgery_name": "腹腔镜胆囊切除术", "record_content": "手术已取消，未行手术。"},
        ),
        (
            "surgery_label_none_text",
            "surgery_record",
            {"document_id": "SURG-LBL-NONE", "record_content": "手术名称：无。"},
        ),
        (
            "surgery_cancelled_status",
            "surgery_record",
            {"document_id": "SURG-ST-CAN", "surgery_name": "腹腔镜胆囊切除术", "surgery_status": "已取消", "record_content": "拟行腹腔镜胆囊切除术。"},
        ),
        (
            "rescue_not_performed_text",
            "rescue_record",
            {"document_id": "RES-NO", "record_content": "未进行抢救。"},
        ),
        (
            "bloodtrans_not_performed_text",
            "bloodtrans_record",
            {"document_id": "BT-NO", "record_content": "未输血。"},
        ),
        (
            "pathology_report_not_yet_issued",
            "pathology_exam_report",
            {"pathology_id": "PATH-PEND", "diagnosis": "报告尚未出具。", "record_content": "报告尚未出具。"},
        ),
    ],
)
async def test_r2_p1_1_080105_cancelled_negated_or_pending_events_never_prove_defect(
    case_name, event_source, event_row
):
    """二轮 P1-1：已取消、明确未发生或报告尚未出具的事件记录，不得作为出院记录漏写重要事件的确定问题依据。"""
    discharge = {"document_id": "DIS-R2-1", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], event_source: [event_row]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == (), case_name
    assert reduced.final_state.value == "data_gap", case_name
    assert reduced.reason_code == "source_readiness_unproven", case_name
    assert envelope["status"] == "data_gap", case_name


@pytest.mark.asyncio
async def test_r2_p1_1_080105_real_surgery_mentioning_no_prior_surgery_or_no_transfusion_remains_valid():
    """二轮 P1-1 正对照：真实手术记录提及“既往无手术史”“术中未输血”时，不应被误判为取消/未手术。"""
    discharge = {"document_id": "DIS-REAL-S", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    real_surgery = {
        "document_id": "SURG-REAL-1",
        "surgery_name": "腹腔镜胆囊切除术",
        "surgery_process": "患者既往无手术史。今日在全麻下行腹腔镜胆囊切除术，术中未输血，术后安返病房。",
        "record_content": "患者既往无手术史。今日在全麻下行腹腔镜胆囊切除术，术中未输血，术后安返病房。",
    }
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], "surgery_record": [real_surgery]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert len(raw.positive_document_refs) == 2
    assert reduced.final_state.value == "non_compliant"
    assert envelope["status"] == "non_compliant"
    assert len(envelope["evidence"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["请输入病历内容", "请在此处填写抢救记录"])
async def test_r2_p1_3_090102_template_prompt_rescue_body_is_data_gap_not_six_missing(body):
    """二轮 P1-3：抢救记录仅有模板填写提示语时，不得调用模型或输出缺少全部六项内容。"""
    _snap, _mat, raw, reduced, _can, envelope = await _run_090102(
        rescue_rows=[_rescue_row("RES-TEMPLATE", body=body)],
        order_rows=[],
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == ()
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "required_field_missing"
    assert envelope["status"] == "data_gap"
    assert "缺少" not in str(envelope.get("conclusion") or "")


@pytest.mark.asyncio
async def test_r2_p1_4_120101_single_doc_truncated_structured_or_body_stays_data_gap():
    """二轮 P1-4：来源查询完整但单篇结构化栏目或正文含截断标记/标志时，12-01-01 不得判复制病历。"""
    truncated_text = f"{COPY_TEXT}[截断]"
    _s1, _m1, raw1, red1, _c1, env1 = await _run_120101(
        admission_rows=[{"document_id": "A-TR1", "history_of_present_illness": truncated_text, "record_content": truncated_text}],
        first_course_rows=[{"document_id": "F-TR1", "case_characteristic": truncated_text, "record_content": truncated_text}],
        protocol_mode="cdm-auto-v1",
    )
    assert raw1.positive_document_refs == ()
    assert red1.final_state.value == "data_gap"
    assert env1["status"] == "data_gap"

    _s2, _m2, raw2, red2, _c2, env2 = await _run_120101(
        admission_rows=[{"document_id": "A-TR2", "history_of_present_illness": "", "record_content": f"现病史：{COPY_TEXT}", "content_truncated": True}],
        first_course_rows=[{"document_id": "F-TR2", "case_characteristic": "", "record_content": f"病例特点：{COPY_TEXT}"}],
        protocol_mode="cdm-auto-v1",
    )
    assert raw2.positive_document_refs == ()
    assert red2.final_state.value == "data_gap"
    assert env2["status"] == "data_gap"


# ===========================================================================
# 7. Codex 第三轮独立复审 4 项 P1（12 个独立反例）永久回归 + 6 项正向对照 + 边界核验
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,event_source,event_row",
    [
        (
            "CE01_surgery_refused_cancelled",
            "surgery_record",
            {"document_id": "S1", "surgery_name": "胆囊切除术", "record_content": "患者拒绝，取消原定手术。"},
        ),
        (
            "CE02_surgery_planned_pending_consent",
            "surgery_record",
            {"document_id": "S1", "record_content": "拟明日行腹腔镜胆囊切除术，待家属签字。"},
        ),
        (
            "CE03_rescue_family_refused_no_measures",
            "rescue_record",
            {"document_id": "S1", "record_content": "家属拒绝心肺复苏，未采取抢救措施。"},
        ),
        (
            "CE04_bloodtrans_planned_not_started",
            "bloodtrans_record",
            {"document_id": "S1", "record_content": "计划输血，尚未开始。"},
        ),
        (
            "CE05_pathology_result_pending",
            "pathology_exam_report",
            {"document_id": "S1", "pathology_id": "S1", "record_content": "病理结果待定。"},
        ),
    ],
)
async def test_r3_p1_1_codex_ce01_to_ce05_080105_non_occurred_events_stay_data_gap(
    case_id, event_source, event_row
):
    """三轮 P1-1（反例 01-05）：取消/拒绝/计划/待定事件不得通过 positive_document_refs 输出漏写确定问题。"""
    discharge = {"document_id": "D1", "record_content": DC_TEXT, "treatment_course": DC_TEXT}
    metrics: dict[str, Any] = {}
    snap, _mat, raw, reduced, canonical, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], event_source: [event_row]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.qc_direction.value == "defect", case_id
    assert raw.positive_document_refs == (), case_id
    assert len(raw.fact_refs) >= 2, case_id
    assert event_source in metrics["consumed_sources"] and "discharge_record" in metrics["consumed_sources"], case_id
    assert metrics["scopes"][event_source]["coverage"] == "unknown", case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert reduced.reason_code == "source_readiness_unproven", case_id
    assert reduced.guard_origin_reason_code == "requirement_violated", case_id
    assert canonical["status"] == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    assert envelope["reason_code"] == "source_readiness_unproven", case_id
    doctor_text = f"{envelope.get('conclusion', '')} {envelope.get('findings', '')}"
    assert "出院记录未提及住院期间的" not in doctor_text, case_id
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 2, case_id
    assert all(ref in snap.document_refs for ref in raw.fact_refs if ref in snap.document_refs), case_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,template_val",
    [
        ("CE06_discharge_template_input_prompt", "请输入病历内容"),
        ("CE07_discharge_template_no_data", "暂无相关病历资料"),
        ("CE08_discharge_template_label_pending", "诊疗经过：待填写"),
    ],
)
async def test_r3_p1_2_codex_ce06_to_ce08_080105_template_discharge_stops_before_llm(
    case_id, template_val
):
    """三轮 P1-2（反例 06-08）：出院记录仅有模板提示词时，在模型调用前提前停止并返回 data_gap（0 次模型调用）。"""
    pay = _dc_payload()
    for field_name, obj in pay["A"]["discharges"][0]["fields"].items():
        obj.update(_dc_atom("missing"), basis=DC_BASIS[field_name]["missing"])
    metrics: dict[str, Any] = {}
    _snap, _mat, raw, reduced, canonical, envelope = await _run_080105(
        rows_by_source={"discharge_record": [{"document_id": "D", "record_content": template_val, "treatment_course": template_val}]},
        llm_payload=pay,
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.evidence_state.value == "data_gap", case_id
    assert raw.qc_direction.value == "unknown", case_id
    assert raw.positive_document_refs == (), case_id
    assert len(raw.fact_refs) >= 1, case_id
    assert "discharge_record" in metrics["consumed_sources"], case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert reduced.reason_code == "source_readiness_unproven", case_id
    assert canonical["status"] == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    assert envelope["reason_code"] == "source_readiness_unproven", case_id
    doctor_text = f"{envelope.get('conclusion', '')} {envelope.get('findings', '')}"
    assert "未明确记录" not in doctor_text, case_id
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 0, case_id
    assert envelope.get("evidence") == [], case_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,adm_extra,fc_extra",
    [
        ("CE09_admission_void_status", {"document_status": "已作废"}, {}),
        ("CE10_admission_void_title", {"document_title": "入院记录（已作废）"}, {}),
        ("R4_first_course_void_status", {}, {"document_status": "已作废"}),
        ("R4_first_course_void_title", {}, {"document_title": "首次病程记录（已作废）"}),
        ("R4_status_title_conflict_submitted_void_title", {"document_status": "已提交", "document_title": "入院记录（已作废）"}, {}),
        ("R4_status_title_conflict_save_void_title", {"document_status": "Save", "document_title": "入院记录（已作废）"}, {}),
    ],
)
async def test_r3_p1_3_codex_ce09_ce10_120101_void_or_conflicting_docs_stay_data_gap(
    case_id, adm_extra, fc_extra
):
    """三轮 P1-3（反例 09-10 及双端/冲突扩展）：作废状态、作废标题及状态-标题冲突在两端均不得输出复制病历确定问题。"""
    metrics: dict[str, Any] = {}
    _snap, _mat, raw, reduced, canonical, envelope = await _run_120101(
        admission_rows=[{"document_id": "A", "history_of_present_illness": COPY_TEXT, **adm_extra}],
        first_course_rows=[{"document_id": "F", "case_characteristic": COPY_TEXT, **fc_extra}],
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.evidence_state.value == "data_gap", case_id
    assert raw.qc_direction.value == "unknown", case_id
    assert raw.positive_document_refs == (), case_id
    assert len(raw.fact_refs) >= 1, case_id
    assert set(metrics["consumed_sources"]) == {"admission_record", "first_course_record"}, case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert canonical["status"] == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    doctor_text = f"{envelope.get('conclusion', '')} {envelope.get('findings', '')}"
    assert "完全相同" not in doctor_text, case_id
    assert metrics["llm_call_count"] == 0, case_id
    assert all(item["source_ref"].startswith("src_") for item in envelope.get("evidence") or []), case_id


@pytest.mark.asyncio
@pytest.mark.parametrize("fc_text,expected_status", [(COPY_TEXT, "non_compliant"), (DIFF_TEXT, "compliant")])
async def test_r4_p1_3_120101_save_status_remains_neutral(fc_text, expected_status):
    """三轮 P1-3 约束：document_status='Save' 不被擅自定义为草稿或终版，正常标题下维持既有复制/不复制判定。"""
    _snap, _mat, raw, reduced, _can, envelope = await _run_120101(
        admission_rows=[{"document_id": "A-SAVE", "document_title": "入院记录", "document_status": "Save", "history_of_present_illness": COPY_TEXT}],
        first_course_rows=[{"document_id": "F-SAVE", "document_title": "首次病程记录", "document_status": "Save", "case_characteristic": fc_text}],
        protocol_mode="cdm-auto-v1",
    )
    assert reduced.final_state.value == expected_status
    assert envelope["status"] == expected_status
    if expected_status == "non_compliant":
        assert len(raw.positive_document_refs) == 2
        assert len(envelope["evidence"]) == 2
    else:
        assert raw.positive_document_refs == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,body",
    [
        ("CE11_rescue_not_performed", "未进行抢救。"),
        ("CE12_rescue_cancelled", "本次抢救已取消。"),
        ("R4_rescue_family_refused", "家属拒绝心肺复苏，未采取抢救措施。"),
        ("R4_rescue_ordinary_round_note_no_proof", "患者一般情况可，今日查房无特殊不适，继续原方案观察。"),
    ],
)
async def test_r3_p1_4_codex_ce11_ce12_090102_non_occurred_rescue_stops_before_llm(case_id, body):
    """三轮 P1-4（反例 11-12 及无正向依据对照）：未实施/取消/拒绝/无抢救依据记录在模型前停止（0 调用），输出 data_gap。"""
    metrics: dict[str, Any] = {}
    _snap, _mat, raw, reduced, canonical, envelope = await _run_090102(
        rescue_rows=[_rescue_row("R", body=body)],
        missing_by_id={"R": tuple(RESCUE_SNIPPETS)},
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.evidence_state.value == "data_gap", case_id
    assert raw.qc_direction.value == "unknown", case_id
    assert raw.positive_document_refs == (), case_id
    assert len(raw.fact_refs) >= 1, case_id
    assert "rescue_record" in metrics["consumed_sources"], case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert reduced.reason_code == "source_readiness_unproven", case_id
    assert canonical["status"] == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    assert envelope["reason_code"] == "source_readiness_unproven", case_id
    doctor_text = f"{envelope.get('conclusion', '')} {envelope.get('findings', '')}"
    assert "缺少" not in doctor_text, case_id
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 0, case_id


@pytest.mark.asyncio
async def test_r4_p1_4_090102_mixed_valid_defective_and_cancelled_rescue_isolates_defect():
    """三轮 P1-4 多篇混合：真实缺职称抢救记录 + 已取消抢救记录并存时，仅对有效篇调用模型并绑定有效篇证据，不污染缺项。"""
    metrics: dict[str, Any] = {}
    snap, mat, raw, reduced, canonical, envelope = await _run_090102(
        rescue_rows=[
            _rescue_row("RES-REAL-DEF", missing=("participant_titles",)),
            _rescue_row("RES-CANCELLED", body="本次抢救已取消。"),
        ],
        missing_by_id={"RES-REAL-DEF": ("participant_titles",), "RES-CANCELLED": tuple(RESCUE_SNIPPETS)},
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    valid_ref = next(ref for ref, row in mat.document_rows("rescue_record", snapshot=snap) if row["document_id"] == "RES-REAL-DEF")
    assert raw.positive_document_refs == (valid_ref,)
    assert reduced.final_state.value == "non_compliant"
    assert canonical["customer_display_facts"]["missing_fields"] == ["participant_titles"]
    assert envelope["status"] == "non_compliant"
    assert len(envelope["evidence"]) == 1
    assert envelope["evidence"][0]["source_ref"].startswith("src_")
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 1
    assert "专业技术职称" in str(envelope.get("conclusion") or "")
    assert "抢救措施" not in str(envelope.get("conclusion") or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,event_source,event_row",
    [
        (
            "POS01_performed_surgery_with_no_intraop_transfusion_and_intraop_diagnosis",
            "surgery_record",
            {
                "document_id": "SURG-POS-1",
                "surgery_name": "腹腔镜胆囊切除术",
                "surgery_process": "全麻下行腹腔镜胆囊切除术，术中考虑急性化脓性胆囊炎，术中出血约20ml，术中未输血，手术顺利，术毕安返病房。",
                "record_content": "全麻下行腹腔镜胆囊切除术，术中考虑急性化脓性胆囊炎，术中出血约20ml，术中未输血，手术顺利，术毕安返病房。",
            },
        ),
        (
            "POS02_no_prior_surgery_history_current_performed_surgery",
            "surgery_record",
            {
                "document_id": "SURG-POS-2",
                "surgery_name": "腹腔镜阑尾切除术",
                "surgery_begin_time": "2026-12-02 09:00:00",
                "surgery_end_time": "2026-12-02 10:15:00",
                "record_content": "患者既往无手术史。今日在全麻下行腹腔镜阑尾切除术，术后安返病房。",
            },
        ),
        (
            "POS03_performed_rescue_episode",
            "rescue_record",
            {
                "document_id": "RES-POS-3",
                "record_content": "2026-12-03 08:20患者突发呼吸困难、血氧降至78%，立即给予高流量吸氧、静脉推注甲强龙40mg及心电监护，经抢救后呼吸困难缓解，生命体征稳定。",
            },
        ),
        (
            "POS04_completed_blood_transfusion",
            "bloodtrans_record",
            {
                "document_id": "BT-POS-4",
                "record_content": "2026-12-04 14:00静脉输注去白细胞悬浮红细胞2U，输血过程顺利，无输血不良反应。",
            },
        ),
        (
            "POS05_formal_pathology_result",
            "pathology_exam_report",
            {
                "pathology_id": "PATH-POS-5",
                "report_status": "已审核",
                "diagnosis": "（胆囊）慢性胆囊炎伴胆固醇性息肉。",
                "record_content": "病理诊断：（胆囊）慢性胆囊炎伴胆固醇性息肉。",
            },
        ),
        (
            "POS06_confirmed_transfer_event_with_departments",
            "transfer_out_record",
            {
                "document_id": "TR-POS-6",
                "transferout_department": "普外科",
                "transferin_department": "ICU",
                "transfer_date": "2026-12-04 16:00:00",
                "record_content": "患者术后血流动力学不稳，于2026-12-04 16:00由普外科转入ICU继续监护治疗。",
            },
        ),
    ],
)
async def test_r4_p1_1_080105_six_positive_controls_deliver_bound_non_compliant(
    case_id, event_source, event_row
):
    """四轮正对照（6类真实正向事件）：具备实际发生正向证据的事件漏写时，在 cdm-auto-v1 下可绑定双证据输出 non_compliant。"""
    discharge = {"document_id": "DIS-POS", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    _snap, _mat, raw, reduced, canonical, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], event_source: [event_row]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert len(raw.positive_document_refs) == 2, case_id
    assert reduced.final_state.value == "non_compliant", case_id
    assert canonical["status"] == "non_compliant", case_id
    assert envelope["status"] == "non_compliant", case_id
    assert len(envelope["evidence"]) == 2, case_id
    assert all(item["source_ref"].startswith("src_") for item in envelope["evidence"]), case_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,event_source,event_row",
    [
        (
            "LOW01_bare_surgery_name_without_execution_proof",
            "surgery_record",
            {"document_id": "SURG-LOW-1", "surgery_name": "腹腔镜胆囊切除术。", "record_content": "腹腔镜胆囊切除术。"},
        ),
        (
            "LOW02_recommended_surgery_in_discussion",
            "surgery_record",
            {"document_id": "SURG-LOW-2", "record_content": "术前讨论：建议在全麻下行腹腔镜胆囊切除术。"},
        ),
        (
            "LOW03_transfer_title_and_timestamp_only",
            "transfer_out_record",
            {"document_id": "TR-LOW-3", "document_title": "转出记录", "submit_datetime": "2026-12-04 10:00:00"},
        ),
        (
            "LOW04_bare_new_transfer_order_without_completion",
            "inpat_nondrug_order",
            {"order_id": "ORD-LOW-4", "order_name": "转入心内科", "order_status": "新开", "prescribed_datetime": "2026-12-04 10:00:00"},
        ),
        (
            "LOW05_bare_executing_transfer_order_without_completion",
            "inpat_nondrug_order",
            {"order_id": "ORD-LOW-5", "order_name": "转入心内科", "order_status": "执行", "prescribed_datetime": "2026-12-04 10:00:00"},
        ),
        (
            "LOW06_bloodtrans_crossmatch_reserve_only",
            "bloodtrans_record",
            {"document_id": "BT-LOW-6", "record_content": "已交叉配血备去白细胞悬浮红细胞2U。"},
        ),
        (
            "LOW07_pathology_specimen_received_only",
            "pathology_exam_report",
            {"pathology_id": "PATH-LOW-7", "record_content": "标本已收样，正在制片。"},
        ),
    ],
)
async def test_r4_p1_1_080105_low_evidence_events_stay_data_gap(case_id, event_source, event_row):
    """四轮负对照：仅含名称/标题时间/建议/新开医嘱/配血备血/收样提示等低证据强度记录，均保留 data_gap。"""
    discharge = {"document_id": "DIS-LOW", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], event_source: [event_row]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == (), case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert reduced.reason_code == "source_readiness_unproven", case_id
    assert envelope["status"] == "data_gap", case_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,discharge_row",
    [
        ("SHELL01_discharge_order_only", {"document_id": "D-ORD", "discharge_order": "出院后注意休息，按时服药，门诊随诊。"}),
        ("SHELL02_discharge_datetime_only", {"document_id": "D-TIME", "discharge_datetime": "2026-12-05 10:00:00"}),
        ("SHELL03_discharge_id_only", {"document_id": "D-ID"}),
        ("SHELL04_discharge_void_status", {"document_id": "D-VOID-ST", "document_status": "已作废", "treatment_course": DC_TEXT, "record_content": DC_TEXT}),
        ("SHELL05_discharge_void_title", {"document_id": "D-VOID-TT", "document_title": "出院记录（已作废）", "treatment_course": DC_TEXT, "record_content": DC_TEXT}),
    ],
)
async def test_r4_p1_2_080105_order_only_time_only_id_only_and_void_discharge_stop_before_llm(
    case_id, discharge_row
):
    """四轮 P1-2 扩展：仅出院医嘱、仅出院时间、仅文书编号、以及作废出院记录均在模型前停止（0 调用）并返回 data_gap。"""
    metrics: dict[str, Any] = {}
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge_row]},
        llm_payload=_dc_payload(missing_by_doc={1: "evolution"}),
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.positive_document_refs == (), case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 0, case_id



@pytest.mark.asyncio
async def test_r2_p1_4_080105_single_doc_truncated_discharge_or_event_stays_data_gap():
    """二轮 P1-4：来源查询完整但单篇出院记录正文截断（含 [截断] 且 content_truncated=True）或事件截断时，必须待核。"""
    trunc_discharge = {
        "document_id": "DIS-TRUNC-1",
        "treatment_course": f"{DC_TEXT}[截断]",
        "record_content": f"诊疗经过：{DC_TEXT}[截断]",
        "content_truncated": True,
    }
    _s1, _m1, raw1, red1, _c1, env1 = await _run_080105(
        rows_by_source={"discharge_record": [trunc_discharge]},
        llm_payload=_dc_payload(missing_by_doc={1: "outcome"}),
        protocol_mode="cdm-auto-v1",
    )
    assert raw1.positive_document_refs == ()
    assert red1.final_state.value == "data_gap"
    assert red1.reason_code == "source_truncated"
    assert env1["status"] == "data_gap"

    full_discharge = {"document_id": "DIS-OK-T", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    trunc_surgery = {
        "document_id": "SURG-TRUNC-1",
        "surgery_name": DC_SURGERY,
        "record_content": f"{DC_SURGERY}[内容截断]",
        "content_truncated": True,
    }
    _s2, _m2, raw2, red2, _c2, env2 = await _run_080105(
        rows_by_source={"discharge_record": [full_discharge], "surgery_record": [trunc_surgery]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert raw2.positive_document_refs == ()
    assert red2.final_state.value == "data_gap"
    assert env2["status"] == "data_gap"


# ===========================================================================
# 7. Codex 第三轮独立复审 4 项 P1（12 个独立反例）永久回归 + 6 项正向对照 + 边界核验
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,event_source,event_row",
    [
        (
            "CE01_surgery_refused_cancelled",
            "surgery_record",
            {"document_id": "S1", "surgery_name": "胆囊切除术", "record_content": "患者拒绝，取消原定手术。"},
        ),
        (
            "CE02_surgery_planned_pending_consent",
            "surgery_record",
            {"document_id": "S1", "record_content": "拟明日行腹腔镜胆囊切除术，待家属签字。"},
        ),
        (
            "CE03_rescue_family_refused_no_measures",
            "rescue_record",
            {"document_id": "S1", "record_content": "家属拒绝心肺复苏，未采取抢救措施。"},
        ),
        (
            "CE04_bloodtrans_planned_not_started",
            "bloodtrans_record",
            {"document_id": "S1", "record_content": "计划输血，尚未开始。"},
        ),
        (
            "CE05_pathology_result_pending",
            "pathology_exam_report",
            {"document_id": "S1", "pathology_id": "S1", "record_content": "病理结果待定。"},
        ),
    ],
)
async def test_r3_p1_1_codex_ce01_to_ce05_080105_non_occurred_events_stay_data_gap(
    case_id, event_source, event_row
):
    """三轮 P1-1（反例 01-05）：取消/拒绝/计划/待定事件不得通过 positive_document_refs 输出漏写确定问题。"""
    discharge = {"document_id": "D1", "record_content": DC_TEXT, "treatment_course": DC_TEXT}
    metrics: dict[str, Any] = {}
    snap, _mat, raw, reduced, canonical, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], event_source: [event_row]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.qc_direction.value == "defect", case_id
    assert raw.positive_document_refs == (), case_id
    assert len(raw.fact_refs) >= 2, case_id
    assert event_source in metrics["consumed_sources"] and "discharge_record" in metrics["consumed_sources"], case_id
    assert metrics["scopes"][event_source]["coverage"] == "unknown", case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert reduced.reason_code == "source_readiness_unproven", case_id
    assert reduced.guard_origin_reason_code == "requirement_violated", case_id
    assert canonical["status"] == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    assert envelope["reason_code"] == "source_readiness_unproven", case_id
    doctor_text = f"{envelope.get('conclusion', '')} {envelope.get('findings', '')}"
    assert "出院记录未提及住院期间的" not in doctor_text, case_id
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 2, case_id
    assert all(ref in snap.document_refs for ref in raw.fact_refs if ref in snap.document_refs), case_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,template_val",
    [
        ("CE06_discharge_template_input_prompt", "请输入病历内容"),
        ("CE07_discharge_template_no_data", "暂无相关病历资料"),
        ("CE08_discharge_template_label_pending", "诊疗经过：待填写"),
    ],
)
async def test_r3_p1_2_codex_ce06_to_ce08_080105_template_discharge_stops_before_llm(
    case_id, template_val
):
    """三轮 P1-2（反例 06-08）：出院记录仅有模板提示词时，在模型调用前提前停止并返回 data_gap（0 次模型调用）。"""
    pay = _dc_payload()
    for field_name, obj in pay["A"]["discharges"][0]["fields"].items():
        obj.update(_dc_atom("missing"), basis=DC_BASIS[field_name]["missing"])
    metrics: dict[str, Any] = {}
    _snap, _mat, raw, reduced, canonical, envelope = await _run_080105(
        rows_by_source={"discharge_record": [{"document_id": "D", "record_content": template_val, "treatment_course": template_val}]},
        llm_payload=pay,
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.evidence_state.value == "data_gap", case_id
    assert raw.qc_direction.value == "unknown", case_id
    assert raw.positive_document_refs == (), case_id
    assert len(raw.fact_refs) >= 1, case_id
    assert "discharge_record" in metrics["consumed_sources"], case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert reduced.reason_code == "source_readiness_unproven", case_id
    assert canonical["status"] == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    assert envelope["reason_code"] == "source_readiness_unproven", case_id
    doctor_text = f"{envelope.get('conclusion', '')} {envelope.get('findings', '')}"
    assert "未明确记录" not in doctor_text, case_id
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 0, case_id
    assert envelope.get("evidence") == [], case_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,adm_extra,fc_extra",
    [
        ("CE09_admission_void_status", {"document_status": "已作废"}, {}),
        ("CE10_admission_void_title", {"document_title": "入院记录（已作废）"}, {}),
        ("R4_first_course_void_status", {}, {"document_status": "已作废"}),
        ("R4_first_course_void_title", {}, {"document_title": "首次病程记录（已作废）"}),
        ("R4_status_title_conflict_submitted_void_title", {"document_status": "已提交", "document_title": "入院记录（已作废）"}, {}),
        ("R4_status_title_conflict_save_void_title", {"document_status": "Save", "document_title": "入院记录（已作废）"}, {}),
    ],
)
async def test_r3_p1_3_codex_ce09_ce10_120101_void_or_conflicting_docs_stay_data_gap(
    case_id, adm_extra, fc_extra
):
    """三轮 P1-3（反例 09-10 及双端/冲突扩展）：作废状态、作废标题及状态-标题冲突在两端均不得输出复制病历确定问题。"""
    metrics: dict[str, Any] = {}
    _snap, _mat, raw, reduced, canonical, envelope = await _run_120101(
        admission_rows=[{"document_id": "A", "history_of_present_illness": COPY_TEXT, **adm_extra}],
        first_course_rows=[{"document_id": "F", "case_characteristic": COPY_TEXT, **fc_extra}],
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.evidence_state.value == "data_gap", case_id
    assert raw.qc_direction.value == "unknown", case_id
    assert raw.positive_document_refs == (), case_id
    assert len(raw.fact_refs) >= 1, case_id
    assert set(metrics["consumed_sources"]) == {"admission_record", "first_course_record"}, case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert canonical["status"] == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    doctor_text = f"{envelope.get('conclusion', '')} {envelope.get('findings', '')}"
    assert "完全相同" not in doctor_text, case_id
    assert metrics["llm_call_count"] == 0, case_id
    assert all(item["source_ref"].startswith("src_") for item in envelope.get("evidence") or []), case_id


@pytest.mark.asyncio
@pytest.mark.parametrize("fc_text,expected_status", [(COPY_TEXT, "non_compliant"), (DIFF_TEXT, "compliant")])
async def test_r4_p1_3_120101_save_status_remains_neutral(fc_text, expected_status):
    """三轮 P1-3 约束：document_status='Save' 不被擅自定义为草稿或终版，正常标题下维持既有复制/不复制判定。"""
    _snap, _mat, raw, reduced, _can, envelope = await _run_120101(
        admission_rows=[{"document_id": "A-SAVE", "document_title": "入院记录", "document_status": "Save", "history_of_present_illness": COPY_TEXT}],
        first_course_rows=[{"document_id": "F-SAVE", "document_title": "首次病程记录", "document_status": "Save", "case_characteristic": fc_text}],
        protocol_mode="cdm-auto-v1",
    )
    assert reduced.final_state.value == expected_status
    assert envelope["status"] == expected_status
    if expected_status == "non_compliant":
        assert len(raw.positive_document_refs) == 2
        assert len(envelope["evidence"]) == 2
    else:
        assert raw.positive_document_refs == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,body",
    [
        ("CE11_rescue_not_performed", "未进行抢救。"),
        ("CE12_rescue_cancelled", "本次抢救已取消。"),
        ("R4_rescue_family_refused", "家属拒绝心肺复苏，未采取抢救措施。"),
        ("R4_rescue_ordinary_round_note_no_proof", "患者一般情况可，今日查房无特殊不适，继续原方案观察。"),
    ],
)
async def test_r3_p1_4_codex_ce11_ce12_090102_non_occurred_rescue_stops_before_llm(case_id, body):
    """三轮 P1-4（反例 11-12 及无正向依据对照）：未实施/取消/拒绝/无抢救依据记录在模型前停止（0 调用），输出 data_gap。"""
    metrics: dict[str, Any] = {}
    _snap, _mat, raw, reduced, canonical, envelope = await _run_090102(
        rescue_rows=[_rescue_row("R", body=body)],
        missing_by_id={"R": tuple(RESCUE_SNIPPETS)},
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.evidence_state.value == "data_gap", case_id
    assert raw.qc_direction.value == "unknown", case_id
    assert raw.positive_document_refs == (), case_id
    assert len(raw.fact_refs) >= 1, case_id
    assert "rescue_record" in metrics["consumed_sources"], case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert reduced.reason_code == "source_readiness_unproven", case_id
    assert canonical["status"] == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    assert envelope["reason_code"] == "source_readiness_unproven", case_id
    doctor_text = f"{envelope.get('conclusion', '')} {envelope.get('findings', '')}"
    assert "缺少" not in doctor_text, case_id
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 0, case_id


@pytest.mark.asyncio
async def test_r4_p1_4_090102_mixed_valid_defective_and_cancelled_rescue_isolates_defect():
    """三轮 P1-4 多篇混合：真实缺职称抢救记录 + 已取消抢救记录并存时，仅对有效篇调用模型并绑定有效篇证据，不污染缺项。"""
    metrics: dict[str, Any] = {}
    snap, mat, raw, reduced, canonical, envelope = await _run_090102(
        rescue_rows=[
            _rescue_row("RES-REAL-DEF", missing=("participant_titles",)),
            _rescue_row("RES-CANCELLED", body="本次抢救已取消。"),
        ],
        missing_by_id={"RES-REAL-DEF": ("participant_titles",), "RES-CANCELLED": tuple(RESCUE_SNIPPETS)},
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    valid_ref = next(ref for ref, row in mat.document_rows("rescue_record", snapshot=snap) if row["document_id"] == "RES-REAL-DEF")
    assert raw.positive_document_refs == (valid_ref,)
    assert reduced.final_state.value == "non_compliant"
    assert canonical["customer_display_facts"]["missing_fields"] == ["participant_titles"]
    assert envelope["status"] == "non_compliant"
    assert len(envelope["evidence"]) == 1
    assert envelope["evidence"][0]["source_ref"].startswith("src_")
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 1
    assert "专业技术职称" in str(envelope.get("conclusion") or "")
    assert "抢救措施" not in str(envelope.get("conclusion") or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,event_source,event_row",
    [
        (
            "POS01_performed_surgery_with_no_intraop_transfusion_and_intraop_diagnosis",
            "surgery_record",
            {
                "document_id": "SURG-POS-1",
                "surgery_name": "腹腔镜胆囊切除术",
                "surgery_process": "全麻下行腹腔镜胆囊切除术，术中考虑急性化脓性胆囊炎，术中出血约20ml，术中未输血，手术顺利，术毕安返病房。",
                "record_content": "全麻下行腹腔镜胆囊切除术，术中考虑急性化脓性胆囊炎，术中出血约20ml，术中未输血，手术顺利，术毕安返病房。",
            },
        ),
        (
            "POS02_no_prior_surgery_history_current_performed_surgery",
            "surgery_record",
            {
                "document_id": "SURG-POS-2",
                "surgery_name": "腹腔镜阑尾切除术",
                "surgery_begin_time": "2026-12-02 09:00:00",
                "surgery_end_time": "2026-12-02 10:15:00",
                "record_content": "患者既往无手术史。今日在全麻下行腹腔镜阑尾切除术，术后安返病房。",
            },
        ),
        (
            "POS03_performed_rescue_episode",
            "rescue_record",
            {
                "document_id": "RES-POS-3",
                "record_content": "2026-12-03 08:20患者突发呼吸困难、血氧降至78%，立即给予高流量吸氧、静脉推注甲强龙40mg及心电监护，经抢救后呼吸困难缓解，生命体征稳定。",
            },
        ),
        (
            "POS04_completed_blood_transfusion",
            "bloodtrans_record",
            {
                "document_id": "BT-POS-4",
                "record_content": "2026-12-04 14:00静脉输注去白细胞悬浮红细胞2U，输血过程顺利，无输血不良反应。",
            },
        ),
        (
            "POS05_formal_pathology_result",
            "pathology_exam_report",
            {
                "pathology_id": "PATH-POS-5",
                "report_status": "已审核",
                "diagnosis": "（胆囊）慢性胆囊炎伴胆固醇性息肉。",
                "record_content": "病理诊断：（胆囊）慢性胆囊炎伴胆固醇性息肉。",
            },
        ),
        (
            "POS06_confirmed_transfer_event_with_departments",
            "transfer_out_record",
            {
                "document_id": "TR-POS-6",
                "transferout_department": "普外科",
                "transferin_department": "ICU",
                "transfer_date": "2026-12-04 16:00:00",
                "record_content": "患者术后血流动力学不稳，于2026-12-04 16:00由普外科转入ICU继续监护治疗。",
            },
        ),
    ],
)
async def test_r4_p1_1_080105_six_positive_controls_deliver_bound_non_compliant(
    case_id, event_source, event_row
):
    """四轮正对照（6类真实正向事件）：具备实际发生正向证据的事件漏写时，在 cdm-auto-v1 下可绑定双证据输出 non_compliant。"""
    discharge = {"document_id": "DIS-POS", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    _snap, _mat, raw, reduced, canonical, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], event_source: [event_row]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert len(raw.positive_document_refs) == 2, case_id
    assert reduced.final_state.value == "non_compliant", case_id
    assert canonical["status"] == "non_compliant", case_id
    assert envelope["status"] == "non_compliant", case_id
    assert len(envelope["evidence"]) == 2, case_id
    assert all(item["source_ref"].startswith("src_") for item in envelope["evidence"]), case_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,event_source,event_row",
    [
        (
            "LOW01_bare_surgery_name_without_execution_proof",
            "surgery_record",
            {"document_id": "SURG-LOW-1", "surgery_name": "腹腔镜胆囊切除术。", "record_content": "腹腔镜胆囊切除术。"},
        ),
        (
            "LOW02_recommended_surgery_in_discussion",
            "surgery_record",
            {"document_id": "SURG-LOW-2", "record_content": "术前讨论：建议在全麻下行腹腔镜胆囊切除术。"},
        ),
        (
            "LOW03_transfer_title_and_timestamp_only",
            "transfer_out_record",
            {"document_id": "TR-LOW-3", "document_title": "转出记录", "submit_datetime": "2026-12-04 10:00:00"},
        ),
        (
            "LOW04_bare_new_transfer_order_without_completion",
            "inpat_nondrug_order",
            {"order_id": "ORD-LOW-4", "order_name": "转入心内科", "order_status": "新开", "prescribed_datetime": "2026-12-04 10:00:00"},
        ),
        (
            "LOW05_bare_executing_transfer_order_without_completion",
            "inpat_nondrug_order",
            {"order_id": "ORD-LOW-5", "order_name": "转入心内科", "order_status": "执行", "prescribed_datetime": "2026-12-04 10:00:00"},
        ),
        (
            "LOW06_bloodtrans_crossmatch_reserve_only",
            "bloodtrans_record",
            {"document_id": "BT-LOW-6", "record_content": "已交叉配血备去白细胞悬浮红细胞2U。"},
        ),
        (
            "LOW07_pathology_specimen_received_only",
            "pathology_exam_report",
            {"pathology_id": "PATH-LOW-7", "record_content": "标本已收样，正在制片。"},
        ),
    ],
)
async def test_r4_p1_1_080105_low_evidence_events_stay_data_gap(case_id, event_source, event_row):
    """四轮负对照：仅含名称/标题时间/建议/新开医嘱/配血备血/收样提示等低证据强度记录，均保留 data_gap。"""
    discharge = {"document_id": "DIS-LOW", "treatment_course": DC_TEXT, "record_content": DC_TEXT}
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge], event_source: [event_row]},
        llm_payload=_dc_payload(event_count=1, event_missing_docs=(1,)),
        protocol_mode="cdm-auto-v1",
    )
    assert raw.positive_document_refs == (), case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert reduced.reason_code == "source_readiness_unproven", case_id
    assert envelope["status"] == "data_gap", case_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_id,discharge_row",
    [
        ("SHELL01_discharge_order_only", {"document_id": "D-ORD", "discharge_order": "出院后注意休息，按时服药，门诊随诊。"}),
        ("SHELL02_discharge_datetime_only", {"document_id": "D-TIME", "discharge_datetime": "2026-12-05 10:00:00"}),
        ("SHELL03_discharge_id_only", {"document_id": "D-ID"}),
        ("SHELL04_discharge_void_status", {"document_id": "D-VOID-ST", "document_status": "已作废", "treatment_course": DC_TEXT, "record_content": DC_TEXT}),
        ("SHELL05_discharge_void_title", {"document_id": "D-VOID-TT", "document_title": "出院记录（已作废）", "treatment_course": DC_TEXT, "record_content": DC_TEXT}),
    ],
)
async def test_r4_p1_2_080105_order_only_time_only_id_only_and_void_discharge_stop_before_llm(
    case_id, discharge_row
):
    """四轮 P1-2 扩展：仅出院医嘱、仅出院时间、仅文书编号、以及作废出院记录均在模型前停止（0 调用）并返回 data_gap。"""
    metrics: dict[str, Any] = {}
    _snap, _mat, raw, reduced, _can, envelope = await _run_080105(
        rows_by_source={"discharge_record": [discharge_row]},
        llm_payload=_dc_payload(missing_by_doc={1: "evolution"}),
        protocol_mode="cdm-auto-v1",
        metrics_out=metrics,
    )
    assert raw.positive_document_refs == (), case_id
    assert reduced.final_state.value == "data_gap", case_id
    assert envelope["status"] == "data_gap", case_id
    assert metrics["llm_call_count"] == metrics["stub_calls"] == 0, case_id
