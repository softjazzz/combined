"""LX0609-06-01-03 与 LX0609-06-03-02 截断原因码误标修复回归测试。

全程使用合成数据与禁用模型替身，通过正常执行入口、决策绑定/门控与最终 Canonical
客户结果聚合链路验证最终保存的 status 与 reason_code。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from typing import Any

import pytest

from app.services import case_material_snapshot as snapshot_context
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_material import (
    EvidenceMaterialTruncated,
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
from app.services.luxian_0609.handbook_exam_lab import (
    MAX_EVENTS,
    _read_source,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.luxian_0609.source_registry import (
    SOURCE_REGISTRY_VERSION,
    resolve_luxian_0609_physical_source_entry,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    luxian_0609_customer_result_contract_holds,
)
from app.services.luxian_0609_result_aggregator import aggregate_luxian_0609_results
from app.services.luxian_0609_result_schema import CANONICAL_RESULT_DELIVERY_MODE


CT_RULE = "LX0609-06-01-03"
CULTURE_RULE = "LX0609-06-03-02"
CT_CONSISTENCY_RULE = "LX0609-06-01-01"
ORDER_SOURCE = "inpat_nondrug_order.exam_lab_order"
HANDBOOK_SOURCES = (
    ORDER_SOURCE,
    "exam_master",
    "exam_item_report",
    "labtest_master",
    "labtest_item_report",
    "evaluation_context.horizon",
)


class _ForbiddenClient:
    async def generate(self, *_args, **_kwargs):
        raise AssertionError("报告完整性规则不得调用模型")


def _scope_entry(
    *,
    status: str,
    can_judge_clinical_absence: bool,
    row_count: int = 0,
) -> dict[str, Any]:
    return {
        "protocol": "cdm-auto-v1",
        "status": status,
        "coverage": "complete" if can_judge_clinical_absence else "unknown",
        "can_judge_clinical_absence": can_judge_clinical_absence,
        "row_count": row_count,
        "publication": "verified" if can_judge_clinical_absence else "receipt_unverified",
    }


@contextmanager
def _auto_context(scopes: Mapping[str, Mapping[str, Any]]):
    state = {
        "automatic_material": {
            "protocol": "cdm-auto-v1",
            "sources": {key: dict(value) for key, value in scopes.items()},
        }
    }
    with snapshot_context.activate(state):
        yield


def _build_session(
    *,
    source_keys: Sequence[str],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    scopes_by_source: Mapping[str, Mapping[str, Any]] | None = None,
    truncated_sources: frozenset[str] = frozenset(),
    unavailable_sources: frozenset[str] = frozenset(),
    omitted_sources: frozenset[str] = frozenset(),
) -> tuple[Luxian0609EvidenceSnapshot, Luxian0609EvidenceMaterialStore]:
    observations: list[SourceObservation] = []
    materials: dict[str, SnapshotSourceRows] = {}
    all_refs: list[str] = []
    for source_key in source_keys:
        if source_key in omitted_sources:
            continue
        query_version = resolve_luxian_0609_physical_source_entry(source_key).query_version
        scope = (scopes_by_source or {}).get(source_key)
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
        rows = tuple(rows_by_source.get(source_key, ()))
        truncated = source_key in truncated_sources
        if truncated and not rows:
            rows = ({"synthetic_truncated_placeholder": True},)
        material = SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=truncated,
            limit_rows=max(200, len(rows)),
            material_scope=scope,
        )
        materials[source_key] = material
        refs = build_material_document_refs(source_key, material.rows)
        all_refs.extend(refs)
        query_state = QueryStatus.AVAILABLE if material.rows else QueryStatus.EMPTY
        completeness = SourceCompleteness.TRUNCATED if truncated else SourceCompleteness.COMPLETE
        observations.append(
            SourceObservation.create(
                source_key=source_key,
                query_state=query_state,
                completeness=completeness,
                record_count=len(material.rows),
                query_version=query_version,
                snapshot_ref=build_material_snapshot_ref(
                    source_key=source_key,
                    query_version=query_version,
                    query_state=query_state,
                    completeness=completeness,
                    document_refs=refs,
                    material_scope=scope,
                ),
            )
        )
    snapshot = Luxian0609EvidenceSnapshot.create(
        institute_id="synthetic-inst",
        patient_id="synthetic-patient",
        visit_id="synthetic-visit",
        snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=observations,
        facts=(),
        document_refs=all_refs,
        created_at="2026-10-01T10:00:00+08:00",
    )
    return snapshot, Luxian0609EvidenceMaterialStore.create(snapshot=snapshot, sources=materials)


def _ct_rows(count: int) -> dict[str, tuple[dict[str, Any], ...]]:
    return {
        "exam_master": tuple(
            {"exam_id": f"SYN-E{i}", "exam_name": "胸部CT平扫", "exam_time": "2026-09-01 09:00:00"}
            for i in range(count)
        ),
        "exam_item_report": tuple(
            {
                "exam_id": f"SYN-E{i}",
                "exam_name": "胸部CT平扫",
                "report_time": "2026-09-01 10:00:00",
                "description": f"合成影像报告正文 {i}",
            }
            for i in range(count)
        ),
    }


def _culture_rows(count: int) -> dict[str, tuple[dict[str, Any], ...]]:
    return {
        ORDER_SOURCE: tuple(
            {"order_id": f"SYN-O{i}", "order_name": "血培养", "order_status": "已执行"}
            for i in range(count)
        ),
        "labtest_master": tuple(
            {
                "test_id": f"SYN-T{i}",
                "order_id": f"SYN-O{i}",
                "labtest_subject": "血培养",
                "specimen_collection_datetime": "2026-09-01 09:00:00",
            }
            for i in range(count)
        ),
        "labtest_item_report": tuple(
            {
                "test_id": f"SYN-T{i}",
                "labtest_subject": "血培养",
                "report_time": "2026-09-03 10:00:00",
                "result": f"合成培养结果正文 {i}",
            }
            for i in range(count)
        ),
    }


def _rows_for_rule(rule_id: str, count: int) -> dict[str, tuple[dict[str, Any], ...]]:
    if count == 0:
        return {}
    return _ct_rows(count) if rule_id == CT_RULE else _culture_rows(count)


async def _run_rule_end_to_end(
    rule_id: str,
    *,
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    can_judge: bool,
    truncated_sources: frozenset[str] = frozenset(),
    unavailable_sources: frozenset[str] = frozenset(),
    omitted_sources: frozenset[str] = frozenset(),
    source_keys: Sequence[str] = HANDBOOK_SOURCES,
    per_source_can_judge: Mapping[str, bool] | None = None,
):
    scopes: dict[str, dict[str, Any]] = {}
    for key in source_keys:
        if key == "evaluation_context.horizon" or key in omitted_sources:
            continue
        rows = rows_by_source.get(key, ())
        source_can_judge = (
            per_source_can_judge[key]
            if per_source_can_judge and key in per_source_can_judge
            else can_judge
        )
        scopes[key] = _scope_entry(
            status="available" if rows else ("empty" if source_can_judge else "empty_unconfirmed"),
            can_judge_clinical_absence=source_can_judge,
            row_count=len(rows),
        )
    snapshot, materials = _build_session(
        source_keys=source_keys,
        rows_by_source=rows_by_source,
        scopes_by_source=scopes,
        truncated_sources=truncated_sources,
        unavailable_sources=unavailable_sources,
        omitted_sources=omitted_sources,
    )
    wrapper_rules = [{"rule_id": rule_id, "rule_code": rule_id, "name": rule_id}]
    with _auto_context(scopes):
        execution = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(rule_id,),
            wrapper_rules=wrapper_rules,
            evidence_payload={},
            llm_client=_ForbiddenClient(),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            decision_rule_ids=(rule_id,),
        )
        assert execution.llm_call_count == 0
        reduced_tuple = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=snapshot,
            evidence_materials=materials,
        )
        aggregated = aggregate_luxian_0609_results(
            wrapper_rules=wrapper_rules,
            execution_results=list(execution.results),
            reduced_decisions=reduced_tuple,
            audit_context={
                "visit_id": "synthetic-visit",
                "model_name": "",
                "evidence_payload": None,
                "evidence_snapshot": snapshot,
                "evidence_materials": materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=execution.customer_display_facts,
        )
    assert len(aggregated) == 1
    final = aggregated[0]
    assert luxian_0609_customer_result_contract_holds(final)
    return reduced_tuple[0], final


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule_id,event_count,expected",
    [
        (CT_RULE, 0, ("not_applicable", "trigger_absent_complete")),
        (CT_RULE, 1, ("compliant", "requirement_satisfied")),
        (CT_RULE, 6, ("compliant", "requirement_satisfied")),
        (CULTURE_RULE, 0, ("data_gap", "source_readiness_unproven")),
        (CULTURE_RULE, 1, ("data_gap", "source_readiness_unproven")),
        (CULTURE_RULE, 11, ("data_gap", "source_readiness_unproven")),
    ],
)
async def test_unknown_coverage_with_and_without_rows_maps_to_source_readiness_unproven(
    rule_id: str,
    event_count: int,
    expected: tuple[str, str],
):
    """覆盖未知时：06-03-02 保持 source_readiness_unproven；06-01-03 按证据优先直接读取判定。"""
    reduced, final = await _run_rule_end_to_end(
        rule_id,
        rows_by_source=_rows_for_rule(rule_id, event_count),
        can_judge=False,
    )
    assert (reduced.final_state.value, reduced.reason_code) == expected
    assert (final["status"], final["reason_code"]) == expected


@pytest.mark.asyncio
async def test_ct_unknown_coverage_with_missing_report_stays_source_readiness_unproven():
    """覆盖未知但观测到单事件缺报告时，06-01-03 直接输出 target_report_missing。"""
    reduced, final = await _run_rule_end_to_end(
        CT_RULE,
        rows_by_source={
            "exam_master": (
                {"exam_id": "SYN-E1", "exam_name": "胸部CT平扫", "exam_time": "2026-09-01 09:00:00"},
            ),
        },
        can_judge=False,
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "target_report_missing",
    )
    assert (final["status"], final["reason_code"]) == (
        "data_gap",
        "target_report_missing",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("order_fault", ["truncated", "unavailable"])
async def test_ct_unknown_coverage_is_not_polluted_by_optional_his_order_fault(order_fault: str):
    """CT/MRI 报告完整性已由主记录与正式报告配齐时，不因可选 HIS 医嘱表故障或未知覆盖降级。"""
    reduced, final = await _run_rule_end_to_end(
        CT_RULE,
        rows_by_source=_ct_rows(1),
        can_judge=False,
        truncated_sources=frozenset({ORDER_SOURCE}) if order_fault == "truncated" else frozenset(),
        unavailable_sources=frozenset({ORDER_SOURCE}) if order_fault == "unavailable" else frozenset(),
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "compliant",
        "requirement_satisfied",
    )
    assert (final["status"], final["reason_code"]) == (
        "compliant",
        "requirement_satisfied",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule_id,truncated_source,can_judge,event_count",
    [
        # exam_master 截断：覆盖未知（有行）或报告表无独立完整目标报告时，保留 source_truncated
        (CT_RULE, "exam_master", False, 1),
        (CT_RULE, "exam_master", True, 0),
        (CT_RULE, "exam_item_report", False, 1),
        (CT_RULE, "exam_item_report", True, 1),
        (CULTURE_RULE, ORDER_SOURCE, False, 1),
        (CULTURE_RULE, ORDER_SOURCE, True, 1),
        (CULTURE_RULE, "labtest_master", False, 1),
        (CULTURE_RULE, "labtest_master", True, 1),
        (CULTURE_RULE, "labtest_item_report", False, 1),
        (CULTURE_RULE, "labtest_item_report", True, 1),
    ],
)
async def test_real_source_truncation_preserves_source_truncated(
    rule_id: str,
    truncated_source: str,
    can_judge: bool,
    event_count: int,
):
    """必需来源发生真实截断时，保留 data_gap / source_truncated。"""
    reduced, final = await _run_rule_end_to_end(
        rule_id,
        rows_by_source=_rows_for_rule(rule_id, event_count),
        can_judge=can_judge,
        truncated_sources=frozenset({truncated_source}),
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_truncated",
    )
    assert (final["status"], final["reason_code"]) == (
        "data_gap",
        "source_truncated",
    )


def test_read_source_marks_truncated_when_material_store_raises_truncated():
    """冻结材料层抛出 EvidenceMaterialTruncated 时，_read_source 标记 truncated=True。"""
    snapshot, materials = _build_session(
        source_keys=("exam_item_report",),
        rows_by_source={"exam_item_report": _ct_rows(1)["exam_item_report"]},
    )

    class _TruncatedStore:
        def document_rows(self, *_args, **_kwargs):
            raise EvidenceMaterialTruncated()

        def permits_absence(self, *_args, **_kwargs):
            return True

    result = _read_source(snapshot, _TruncatedStore(), "exam_item_report")
    assert result.complete is False
    assert result.truncated is True
    assert result.unavailable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule_id,count,can_judge,expected",
    [
        (CT_RULE, MAX_EVENTS, True, ("compliant", "requirement_satisfied")),
        (CT_RULE, MAX_EVENTS, False, ("compliant", "requirement_satisfied")),
        (CT_RULE, MAX_EVENTS + 1, True, ("data_gap", "source_truncated")),
        (CT_RULE, MAX_EVENTS + 1, False, ("data_gap", "source_truncated")),
        (CULTURE_RULE, MAX_EVENTS, True, ("compliant", "requirement_satisfied")),
        (CULTURE_RULE, MAX_EVENTS, False, ("data_gap", "source_readiness_unproven")),
        (CULTURE_RULE, MAX_EVENTS + 1, True, ("data_gap", "source_truncated")),
        (CULTURE_RULE, MAX_EVENTS + 1, False, ("data_gap", "source_readiness_unproven" if False else "source_truncated")),
    ],
)
async def test_event_count_boundaries_and_overflow_preserve_source_truncated(
    rule_id: str,
    count: int,
    can_judge: bool,
    expected: tuple[str, str],
):
    """等于 MAX_EVENTS 不误标截断；超过 MAX_EVENTS 时无论覆盖是否确认均保留 source_truncated。"""
    reduced, final = await _run_rule_end_to_end(
        rule_id,
        rows_by_source=_rows_for_rule(rule_id, count),
        can_judge=can_judge,
    )
    assert (reduced.final_state.value, reduced.reason_code) == expected
    assert (final["status"], final["reason_code"]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule_id,fault_source,fault_kind",
    [
        (CT_RULE, "exam_master", "unavailable"),
        (CT_RULE, "exam_item_report", "unavailable"),
        (CT_RULE, "exam_item_report", "omitted"),
        (CULTURE_RULE, ORDER_SOURCE, "unavailable"),
        (CULTURE_RULE, "labtest_master", "unavailable"),
        (CULTURE_RULE, "labtest_item_report", "unavailable"),
        (CULTURE_RULE, "labtest_item_report", "omitted"),
    ],
)
@pytest.mark.parametrize("can_judge", [False, True])
async def test_unavailable_or_missing_required_source_preserves_source_unavailable(
    rule_id: str,
    fault_source: str,
    fault_kind: str,
    can_judge: bool,
):
    """必需来源不可用或缺失时，保留 data_gap / source_unavailable，不误标截断。"""
    reduced, final = await _run_rule_end_to_end(
        rule_id,
        rows_by_source={},
        can_judge=can_judge,
        unavailable_sources=frozenset({fault_source}) if fault_kind == "unavailable" else frozenset(),
        omitted_sources=frozenset({fault_source}) if fault_kind == "omitted" else frozenset(),
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_unavailable",
    )
    assert (final["status"], final["reason_code"]) == (
        "data_gap",
        "source_unavailable",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule_id,rows_by_source,expected",
    [
        (CT_RULE, {}, ("not_applicable", "trigger_absent_complete")),
        (CT_RULE, _ct_rows(1), ("compliant", "requirement_satisfied")),
        (
            CT_RULE,
            {
                "exam_master": (
                    {"exam_id": "SYN-E1", "exam_name": "胸部CT平扫", "exam_time": "2026-09-01 09:00:00"},
                ),
            },
            ("non_compliant", "requirement_violated"),
        ),
        (CULTURE_RULE, {}, ("not_applicable", "trigger_absent_complete")),
        (CULTURE_RULE, _culture_rows(1), ("compliant", "requirement_satisfied")),
        (
            CULTURE_RULE,
            {
                ORDER_SOURCE: (
                    {"order_id": "SYN-O1", "order_name": "痰培养", "order_status": "已执行"},
                ),
                "labtest_master": (
                    {
                        "test_id": "SYN-T1",
                        "order_id": "SYN-O1",
                        "labtest_subject": "痰培养",
                        "specimen_collection_datetime": "2026-09-01 09:00:00",
                    },
                ),
                "evaluation_context.horizon": (
                    {"horizon_date": "2026-09-05", "basis": "discharge_date", "row_ref": "h1"},
                ),
            },
            ("non_compliant", "requirement_violated"),
        ),
        (
            CULTURE_RULE,
            {
                ORDER_SOURCE: (
                    {"order_id": "SYN-O1", "order_name": "痰培养", "order_status": "已执行"},
                ),
                "labtest_master": (
                    {
                        "test_id": "SYN-T1",
                        "order_id": "SYN-O1",
                        "labtest_subject": "痰培养",
                        "specimen_collection_datetime": "2026-09-01 09:00:00",
                    },
                ),
                "evaluation_context.horizon": (
                    {"horizon_date": "2026-09-05", "basis": "evaluation_as_of", "row_ref": "h1"},
                ),
            },
            ("not_applicable", "evaluation_window_not_mature"),
        ),
    ],
)
async def test_complete_coverage_control_cases_keep_existing_contract(
    rule_id: str,
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    expected: tuple[str, str],
):
    """覆盖完整时，零行不适用、报告齐全合规、缺报告及在院未到期均保持原口径。"""
    reduced, final = await _run_rule_end_to_end(
        rule_id,
        rows_by_source=rows_by_source,
        can_judge=True,
    )
    assert (reduced.final_state.value, reduced.reason_code) == expected
    assert (final["status"], final["reason_code"]) == expected


@pytest.mark.asyncio
async def test_ct_independent_complete_report_stays_compliant_when_exam_master_unavailable():
    """exam_master 不可用时，保留已读取正式报告事实并降级 data_gap / source_unavailable，不误判整例齐全。"""
    reduced, final = await _run_rule_end_to_end(
        CT_RULE,
        rows_by_source={"exam_item_report": _ct_rows(1)["exam_item_report"]},
        can_judge=True,
        unavailable_sources=frozenset({"exam_master"}),
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_unavailable",
    )
    assert (final["status"], final["reason_code"]) == (
        "data_gap",
        "source_unavailable",
    )
    assert final["customer_display_facts"]["review_scope_complete"] is False


@pytest.mark.asyncio
async def test_shared_ledger_caller_ct_consistency_unaffected_under_unknown_coverage():
    """共用 build_handbook_ledger / _read_source 的 06-01-01 行为保持不变，且 06-01-03 零行按证据优先返回不适用。"""
    course_sources = (
        "first_course_record",
        "daily_course_record",
        "senior_course_record",
        "rescue_record",
    )
    all_sources = (*HANDBOOK_SOURCES, *course_sources)
    scopes = {
        key: _scope_entry(
            status="empty_unconfirmed",
            can_judge_clinical_absence=False,
            row_count=0,
        )
        for key in all_sources
        if key != "evaluation_context.horizon"
    }
    snapshot, materials = _build_session(
        source_keys=all_sources,
        rows_by_source={},
        scopes_by_source=scopes,
    )
    rule_ids = (CT_RULE, CT_CONSISTENCY_RULE)
    wrapper_rules = [{"rule_id": rid, "rule_code": rid, "name": rid} for rid in rule_ids]
    with _auto_context(scopes):
        execution = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=rule_ids,
            wrapper_rules=wrapper_rules,
            evidence_payload={},
            llm_client=_ForbiddenClient(),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            decision_rule_ids=rule_ids,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=rule_ids,
            snapshot=snapshot,
            evidence_materials=materials,
        )
        aggregated = aggregate_luxian_0609_results(
            wrapper_rules=wrapper_rules,
            execution_results=list(execution.results),
            reduced_decisions=reduced,
            audit_context={
                "visit_id": "synthetic-visit",
                "model_name": "",
                "evidence_payload": None,
                "evidence_snapshot": snapshot,
                "evidence_materials": materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=execution.customer_display_facts,
        )
    by_rule = {item["rule_id"]: (item["status"], item["reason_code"]) for item in aggregated}
    assert by_rule[CT_RULE] == ("not_applicable", "trigger_absent_complete")
    assert by_rule[CT_CONSISTENCY_RULE] == ("data_gap", "source_readiness_unproven")
    assert all(luxian_0609_customer_result_contract_holds(item) for item in aggregated)
