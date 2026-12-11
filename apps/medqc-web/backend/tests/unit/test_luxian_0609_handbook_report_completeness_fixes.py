"""LX0609-06-01-03 与 LX0609-06-03-02 报告完整性合同及医生端文案回归。

全程使用合成数据与禁用模型替身，走真实执行入口 -> 绑定归约 -> 最终结果聚合 -> 医生端文案渲染。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from typing import Any

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_context
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_material import (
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
ORDER_SOURCE = "inpat_nondrug_order.exam_lab_order"
ALL_SOURCES = (
    ORDER_SOURCE,
    "exam_master",
    "exam_item_report",
    "labtest_master",
    "labtest_item_report",
    "evaluation_context.horizon",
)
HORIZON_DISCHARGE = (
    {"basis": "discharge_date", "horizon_datetime": "2026-06-08 10:00:00", "horizon_date": "2026-06-08"},
)
HORIZON_RUNNING = (
    {"basis": "evaluation_as_of", "horizon_datetime": "2026-06-03 18:00:00", "horizon_date": "2026-06-03"},
)


class _ForbiddenClient:
    async def generate(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("报告完整性规则不得调用模型")


def _scope_entry(*, status: str, can_judge: bool, row_count: int) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": "complete" if can_judge else "unknown",
        "can_judge_clinical_absence": can_judge,
        "row_count": row_count,
        "publication": "verified" if can_judge else "receipt_unverified",
    }


@contextmanager
def _maybe_auto_context(scopes: Mapping[str, Mapping[str, Any]] | None):
    if scopes is None:
        yield
        return
    state = {
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": {k.split(".")[0]: dict(v) for k, v in scopes.items()},
        }
    }
    with snapshot_context.activate(state):
        yield


async def _run_end_to_end(
    rule_id: str,
    *,
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    scopes_by_source: Mapping[str, Mapping[str, Any]] | None = None,
    unavailable_sources: frozenset[str] = frozenset(),
    truncated_sources: frozenset[str] = frozenset(),
    horizon: Sequence[Mapping[str, Any]] = HORIZON_DISCHARGE,
) -> tuple[Any, dict[str, Any]]:
    full_rows = {**rows_by_source}
    full_rows.setdefault("evaluation_context.horizon", horizon)

    observations: list[SourceObservation] = []
    materials: dict[str, SnapshotSourceRows] = {}
    all_refs: list[str] = []

    with _maybe_auto_context(scopes_by_source):
        for source_key in ALL_SOURCES:
            qv = resolve_luxian_0609_physical_source_entry(source_key).query_version
            scope = (scopes_by_source or {}).get(source_key)
            if source_key in unavailable_sources:
                observations.append(
                    SourceObservation.create(
                        source_key=source_key,
                        query_state=QueryStatus.UNAVAILABLE,
                        completeness=SourceCompleteness.UNPROVEN,
                        record_count=None,
                        query_version=qv,
                        snapshot_ref=build_material_snapshot_ref(
                            source_key=source_key,
                            query_version=qv,
                            query_state=QueryStatus.UNAVAILABLE,
                            completeness=SourceCompleteness.UNPROVEN,
                            document_refs=(),
                        ),
                        reason_code="SOURCE_UNAVAILABLE",
                    )
                )
                continue
            rows = tuple(full_rows.get(source_key, ()))
            truncated = source_key in truncated_sources
            if truncated and not rows:
                rows = ({"synthetic_truncated_placeholder": True},)
            mat = SnapshotSourceRows.create(
                source_key=source_key,
                rows=rows,
                truncated=truncated,
                limit_rows=max(200, len(rows)),
                material_scope=scope,
            )
            materials[source_key] = mat
            refs = build_material_document_refs(source_key, mat.rows)
            all_refs.extend(refs)
            q_state = QueryStatus.AVAILABLE if mat.rows else QueryStatus.EMPTY
            comp = SourceCompleteness.TRUNCATED if truncated else SourceCompleteness.COMPLETE
            observations.append(
                SourceObservation.create(
                    source_key=source_key,
                    query_state=q_state,
                    completeness=comp,
                    record_count=len(mat.rows),
                    query_version=qv,
                    snapshot_ref=build_material_snapshot_ref(
                        source_key=source_key,
                        query_version=qv,
                        query_state=q_state,
                        completeness=comp,
                        document_refs=refs,
                        material_scope=scope,
                    ),
                )
            )
        snapshot = Luxian0609EvidenceSnapshot.create(
            institute_id="synthetic-inst",
            patient_id="synthetic-pat",
            visit_id="synthetic-vis",
            snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
            source_registry_version=SOURCE_REGISTRY_VERSION,
            observations=observations,
            facts=(),
            document_refs=all_refs,
            created_at="2026-06-10T12:00:00+08:00",
        )
        store = Luxian0609EvidenceMaterialStore.create(snapshot=snapshot, sources=materials)
        wrapper_rules = [{"rule_id": rule_id, "rule_code": rule_id, "name": rule_id}]
        execution = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(rule_id,),
            wrapper_rules=wrapper_rules,
            evidence_payload={},
            llm_client=_ForbiddenClient(),
            evidence_snapshot=snapshot,
            evidence_materials=store,
            decision_rule_ids=(rule_id,),
        )
        assert execution.llm_call_count == 0
        reduced_tuple = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=snapshot,
            evidence_materials=store,
        )
        aggregated = aggregate_luxian_0609_results(
            wrapper_rules=wrapper_rules,
            execution_results=list(execution.results),
            reduced_decisions=reduced_tuple,
            audit_context={
                "visit_id": "synthetic-vis",
                "model_name": "",
                "evidence_payload": None,
                "evidence_snapshot": snapshot,
                "evidence_materials": store,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=execution.customer_display_facts,
        )
    assert len(aggregated) == 1
    assert luxian_0609_customer_result_contract_holds(aggregated[0])
    return reduced_tuple[0], aggregated[0]


# ==================== 一、LX0609-06-01-03 回归 ====================


def _ct_order_1() -> dict[str, Any]:
    return {
        "order_id": "ORD-CT-1",
        "order_name": "胸部CT平扫",
        "order_status": "已完成",
        "performed_datetime": "2026-06-02 09:00:00",
    }


def _mri_order_2(**extra: Any) -> dict[str, Any]:
    return {
        "order_id": "ORD-MRI-2",
        "order_name": "头颅MRI平扫",
        "order_status": "已完成",
        "performed_datetime": "2026-06-03 09:00:00",
        **extra,
    }


def _ct_master_1() -> dict[str, Any]:
    return {
        "exam_id": "EX-CT-1",
        "order_id": "ORD-CT-1",
        "exam_type": "CT",
        "exam_name": "胸部CT平扫",
        "exam_time": "2026-06-02 09:00:00",
        "exam_result_status": "已完成",
    }


def _mri_master_2() -> dict[str, Any]:
    return {
        "exam_id": "EX-MRI-2",
        "order_id": "ORD-MRI-2",
        "exam_type": "MRI",
        "exam_name": "头颅MRI平扫",
        "exam_time": "2026-06-03 09:00:00",
        "exam_result_status": "已完成",
    }


def _ct_report_1(**extra: Any) -> dict[str, Any]:
    return {
        "exam_id": "EX-CT-1",
        "order_id": "ORD-CT-1",
        "exam_type": "CT",
        "exam_name": "胸部CT平扫",
        "report_status": "已审核",
        "report_datetime": "2026-06-02 11:00:00",
        "exam_impression": "双肺未见明显实变影。",
        **extra,
    }


def _mri_report_2(**extra: Any) -> dict[str, Any]:
    return {
        "exam_id": "EX-MRI-2",
        "order_id": "ORD-MRI-2",
        "exam_type": "MRI",
        "exam_name": "头颅MRI平扫",
        "report_status": "已审核",
        "report_datetime": "2026-06-03 11:30:00",
        "exam_impression": "颅脑MRI平扫未见急性梗死灶。",
        **extra,
    }


@pytest.mark.asyncio
async def test_06_01_03_s4c_executed_mri_order_without_report_blocks_compliance() -> None:
    """S4c 反例：CT 有正式报告，MRI 有明确已执行医嘱且无匹配报告，exam_master 缺失、报告表 complete -> 整例不得合规。"""
    rows = {
        ORDER_SOURCE: (_ct_order_1(), _mri_order_2()),
        "exam_item_report": (_ct_report_1(),),
    }
    scopes = {
        ORDER_SOURCE: _scope_entry(status="available", can_judge=True, row_count=2),
        "exam_item_report": _scope_entry(status="available", can_judge=True, row_count=1),
    }
    reduced, final = await _run_end_to_end(
        CT_RULE,
        rows_by_source=rows,
        scopes_by_source=scopes,
        unavailable_sources=frozenset({"exam_master"}),
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", "target_report_missing")
    assert (final["status"], final["reason_code"]) == ("data_gap", "target_report_missing")
    facts = final["customer_display_facts"]
    assert facts["event_count"] == 2
    assert [(ev["event_status"], ev["issue_kind"]) for ev in facts["event_results"]] == [
        ("compliant", "report_present"),
        ("data_gap", "report_missing"),
    ]
    assert "均找到" not in final["findings"]
    assert "无法完整确认CT/MRI检查报告是否齐全" in final["findings"]


@pytest.mark.asyncio
async def test_06_01_03_s4c_unlinked_report_and_executed_order_preserves_association_doubt() -> None:
    """报告无可靠 order_id 外键且存在已执行 MRI 医嘱时，保留已匹配报告事实，同时对无法唯一关联的医嘱输出关联疑点。"""
    rows = {
        ORDER_SOURCE: (_ct_order_1(), _mri_order_2()),
        "exam_item_report": (_ct_report_1(order_id="PACS-UNMAPPED"),),
    }
    scopes = {
        ORDER_SOURCE: _scope_entry(status="available", can_judge=True, row_count=2),
        "exam_item_report": _scope_entry(status="available", can_judge=True, row_count=1),
    }
    reduced, final = await _run_end_to_end(
        CT_RULE,
        rows_by_source=rows,
        scopes_by_source=scopes,
        unavailable_sources=frozenset({"exam_master"}),
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", "association_failed")
    assert (final["status"], final["reason_code"]) == ("data_gap", "association_failed")
    facts = final["customer_display_facts"]
    statuses = [(ev["event_status"], ev["issue_kind"]) for ev in facts["event_results"]]
    assert ("compliant", "report_present") in statuses
    assert ("data_gap", "association_unresolved") in statuses
    assert "均找到" not in final["findings"]


@pytest.mark.asyncio
async def test_06_01_03_master_missing_and_order_coverage_unknown_blocks_compliance() -> None:
    """exam_master 缺失且医嘱表覆盖未知时，单凭报告表 complete 和一份报告不足以列全应查事件，不得判合规。"""
    rows = {"exam_item_report": (_ct_report_1(),)}
    scopes = {
        ORDER_SOURCE: _scope_entry(status="empty_unconfirmed", can_judge=False, row_count=0),
        "exam_item_report": _scope_entry(status="available", can_judge=True, row_count=1),
    }
    reduced, final = await _run_end_to_end(
        CT_RULE,
        rows_by_source=rows,
        scopes_by_source=scopes,
        unavailable_sources=frozenset({"exam_master"}),
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", "source_unavailable")
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_unavailable")
    assert "均找到" not in final["findings"]


@pytest.mark.asyncio
async def test_06_01_03_two_matched_events_across_order_master_report_counted_once_each() -> None:
    """同一事件同时出现在医嘱、主表、报告表时只计一次；两次已执行检查均有唯一正式报告时整例合规且计数为 2。"""
    rows = {
        ORDER_SOURCE: (_ct_order_1(), _mri_order_2()),
        "exam_master": (_ct_master_1(), _mri_master_2()),
        "exam_item_report": (_ct_report_1(), _mri_report_2()),
    }
    reduced, final = await _run_end_to_end(CT_RULE, rows_by_source=rows)
    assert (reduced.final_state.value, reduced.reason_code) == ("compliant", "requirement_satisfied")
    assert final["customer_display_facts"]["event_count"] == 2
    assert final["findings"] == "已核对2次CT/MRI检查，均找到可读取的对应报告。"


@pytest.mark.asyncio
async def test_06_01_03_two_matched_events_without_master_deduped_by_order_id() -> None:
    """exam_master 缺失但医嘱表与报告表均完整、且两条已执行医嘱均能唯一关联正式报告时，整例合规且计数为 2。"""
    rows = {
        ORDER_SOURCE: (_ct_order_1(), _mri_order_2()),
        "exam_item_report": (_ct_report_1(), _mri_report_2()),
    }
    scopes = {
        ORDER_SOURCE: _scope_entry(status="available", can_judge=True, row_count=2),
        "exam_item_report": _scope_entry(status="available", can_judge=True, row_count=2),
    }
    reduced, final = await _run_end_to_end(
        CT_RULE,
        rows_by_source=rows,
        scopes_by_source=scopes,
        unavailable_sources=frozenset({"exam_master"}),
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("compliant", "requirement_satisfied")
    assert final["customer_display_facts"]["event_count"] == 2
    assert final["findings"] == "已核对2次CT/MRI检查，均找到可读取的对应报告。"


@pytest.mark.asyncio
async def test_06_01_03_existing_protections_and_cancelled_or_scheduled_orders() -> None:
    """验证覆盖未知、真实截断、报告属他事件、关联不唯一保护继续生效，且已取消/仅预约医嘱不冒充已执行。"""
    base_rows = {
        ORDER_SOURCE: (_ct_order_1(),),
        "exam_master": (_ct_master_1(),),
        "exam_item_report": (_ct_report_1(),),
    }
    # 1. 覆盖未知
    unknown_scopes = {
        ORDER_SOURCE: _scope_entry(status="available", can_judge=False, row_count=1),
        "exam_master": _scope_entry(status="available", can_judge=False, row_count=1),
        "exam_item_report": _scope_entry(status="available", can_judge=False, row_count=1),
    }
    r_unk, f_unk = await _run_end_to_end(CT_RULE, rows_by_source=base_rows, scopes_by_source=unknown_scopes)
    assert (r_unk.final_state.value, r_unk.reason_code) == ("data_gap", "source_readiness_unproven")
    assert "均找到" not in f_unk["findings"]

    # 2. 来源真实截断
    r_trunc, f_trunc = await _run_end_to_end(
        CT_RULE, rows_by_source=base_rows, truncated_sources=frozenset({"exam_item_report"})
    )
    assert (r_trunc.final_state.value, r_trunc.reason_code) == ("data_gap", "source_truncated")
    assert "均找到" not in f_trunc["findings"]

    # 3. 报告属于另一事件
    r_other, _ = await _run_end_to_end(
        CT_RULE,
        rows_by_source={
            "exam_master": (_ct_master_1(),),
            "exam_item_report": (_ct_report_1(exam_id="EX-OTHER", order_id="ORD-OTHER"),),
        },
    )
    assert (r_other.final_state.value, r_other.reason_code) == ("data_gap", "target_report_missing")

    # 4. 关联不唯一（两个不同 exam_id 报告声称同一个 order_id）
    r_ambig, _ = await _run_end_to_end(
        CT_RULE,
        rows_by_source={
            ORDER_SOURCE: (_ct_order_1(),),
            "exam_item_report": (
                _ct_report_1(exam_id="EX-CT-1A", order_id="ORD-CT-1"),
                _ct_report_1(exam_id="EX-CT-1B", order_id="ORD-CT-1"),
            ),
        },
        unavailable_sources=frozenset({"exam_master"}),
    )
    assert (r_ambig.final_state.value, r_ambig.reason_code) == ("data_gap", "association_failed")

    # 5. 已取消或仅预约医嘱不冒充已执行检查
    for non_exec in (
        {"order_id": "ORD-CANCEL", "order_name": "头颅MRI平扫", "order_status": "已取消"},
        {"order_id": "ORD-PLAN", "order_name": "头颅MRI平扫", "order_status": "预约"},
    ):
        r_ok, f_ok = await _run_end_to_end(
            CT_RULE,
            rows_by_source={
                ORDER_SOURCE: (_ct_order_1(), non_exec),
                "exam_item_report": (_ct_report_1(),),
            },
            unavailable_sources=frozenset({"exam_master"}),
        )
        assert (r_ok.final_state.value, r_ok.reason_code) == ("compliant", "requirement_satisfied")
        assert f_ok["customer_display_facts"]["event_count"] == 1
        assert f_ok["findings"] == "已核对1次CT/MRI检查，均找到可读取的对应报告。"


# ==================== 二、LX0609-06-03-02 回归 ====================


def _culture_event_1_rows() -> dict[str, tuple[dict[str, Any], ...]]:
    """一次血培养含 3 行鉴定与药敏明细，去重后只算 1 次培养事件。"""
    return {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-CU-1",
                "order_name": "需氧血培养+药敏",
                "order_type": "检验",
                "order_status": "已完成",
                "performed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "labtest_master": (
            {
                "test_id": "LAB-CU-1",
                "order_id": "ORD-CU-1",
                "labtest_subject": "需氧血培养+药敏",
                "specimen_collection_datetime": "2026-06-02 09:10:00",
                "report_datetime": "2026-06-03 14:00:00",
                "report_status": "已审核",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "LAB-CU-1",
                "order_id": "ORD-CU-1",
                "labtest_subject": "需氧血培养+药敏",
                "lab_item_name": "菌种鉴定",
                "result": "大肠埃希菌",
                "report_datetime": "2026-06-03 14:00:00",
                "report_status": "已审核",
            },
            {
                "test_id": "LAB-CU-1",
                "order_id": "ORD-CU-1",
                "labtest_subject": "需氧血培养+药敏",
                "lab_item_name": "药敏-美罗培南",
                "result": "敏感",
                "report_datetime": "2026-06-03 14:00:00",
                "report_status": "已审核",
            },
            {
                "test_id": "LAB-CU-1",
                "order_id": "ORD-CU-1",
                "labtest_subject": "需氧血培养+药敏",
                "lab_item_name": "药敏-头孢曲松",
                "result": "耐药",
                "report_datetime": "2026-06-03 14:00:00",
                "report_status": "已审核",
            },
        ),
    }


def _culture_event_2_pending() -> dict[str, tuple[dict[str, Any], ...]]:
    return {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-CU-2",
                "order_name": "痰培养+药敏",
                "order_type": "检验",
                "order_status": "已完成",
                "performed_datetime": "2026-06-03 09:00:00",
            },
        ),
        "labtest_master": (
            {
                "test_id": "LAB-CU-2",
                "order_id": "ORD-CU-2",
                "labtest_subject": "痰培养+药敏",
                "specimen_collection_datetime": "2026-06-03 09:15:00",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "LAB-CU-2",
                "order_id": "ORD-CU-2",
                "labtest_subject": "痰培养+药敏",
                "lab_item_name": "痰培养",
                "result": "培养中，待报",
                "report_status": "培养中",
            },
        ),
    }


def _merge_rows(*parts: Mapping[str, tuple[dict[str, Any], ...]]) -> dict[str, tuple[dict[str, Any], ...]]:
    merged: dict[str, list[dict[str, Any]]] = {}
    for part in parts:
        for key, rows in part.items():
            merged.setdefault(key, []).extend(rows)
    return {key: tuple(values) for key, values in merged.items()}


@pytest.mark.asyncio
async def test_06_03_02_s3a2_one_formal_plus_one_running_pending_splits_doctor_copy() -> None:
    """S3a2 反例：在院时点 1 份正式培养（含 3 行药敏去重为 1）+ 1 次在院待报 -> 分别展示两个数字，不得说两次均找到报告。"""
    rows = _merge_rows(_culture_event_1_rows(), _culture_event_2_pending())
    reduced, final = await _run_end_to_end(
        CULTURE_RULE, rows_by_source=rows, horizon=HORIZON_RUNNING
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("compliant", "requirement_satisfied")
    assert (final["status"], final["reason_code"]) == ("compliant", "requirement_satisfied")
    facts = final["customer_display_facts"]
    assert facts["event_count"] == 2
    assert [(ev["event_status"], ev["issue_kind"]) for ev in facts["event_results"]] == [
        ("compliant", "report_present"),
        ("not_applicable", "report_not_yet_due"),
    ]
    assert "已找到 1 份正式培养报告，另 1 次培养仍在待报" in final["findings"]
    assert "均找到" not in final["findings"]
    assert "2次" not in final["findings"]


@pytest.mark.asyncio
async def test_06_03_02_all_formal_all_running_pending_and_discharge_gaps() -> None:
    """验证全部正式（含多行药敏去重）、全部在院待报，以及出院缺报告/占位/未确认/关联冲突均保留原有语义。"""
    # 1. 全部正式（2 次培养，其中第 1 次含 3 行药敏明细）
    formal_2 = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-CU-2",
                "order_name": "痰培养+药敏",
                "order_type": "检验",
                "order_status": "已完成",
                "performed_datetime": "2026-06-03 09:00:00",
            },
        ),
        "labtest_master": (
            {
                "test_id": "LAB-CU-2",
                "order_id": "ORD-CU-2",
                "labtest_subject": "痰培养+药敏",
                "specimen_collection_datetime": "2026-06-03 09:15:00",
                "report_datetime": "2026-06-06 10:00:00",
                "report_status": "已审核",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "LAB-CU-2",
                "order_id": "ORD-CU-2",
                "labtest_subject": "痰培养+药敏",
                "lab_item_name": "痰培养",
                "result": "未见致病菌生长",
                "report_datetime": "2026-06-06 10:00:00",
                "report_status": "已审核",
            },
        ),
    }
    r_all, f_all = await _run_end_to_end(
        CULTURE_RULE, rows_by_source=_merge_rows(_culture_event_1_rows(), formal_2), horizon=HORIZON_DISCHARGE
    )
    assert (r_all.final_state.value, r_all.reason_code) == ("compliant", "requirement_satisfied")
    assert f_all["customer_display_facts"]["event_count"] == 2
    assert f_all["findings"] == "已核对2次微生物培养检查，均找到可读取的对应报告。"

    # 2. 全部在院待报
    r_pend, f_pend = await _run_end_to_end(
        CULTURE_RULE, rows_by_source=_culture_event_2_pending(), horizon=HORIZON_RUNNING
    )
    assert (r_pend.final_state.value, r_pend.reason_code) == ("not_applicable", "evaluation_window_not_mature")
    assert f_pend["findings"] == "微生物培养检查报告尚未出具，暂不评价。"

    # 3. 出院时仍缺报告（不能显示成“仍在待报”）
    missing_2 = {
        ORDER_SOURCE: _culture_event_2_pending()[ORDER_SOURCE],
        "labtest_master": _culture_event_2_pending()["labtest_master"],
    }
    r_miss, f_miss = await _run_end_to_end(
        CULTURE_RULE, rows_by_source=_merge_rows(_culture_event_1_rows(), missing_2), horizon=HORIZON_DISCHARGE
    )
    assert (r_miss.final_state.value, r_miss.reason_code) == ("data_gap", "target_report_missing")
    assert "仍在待报" not in f_miss["findings"]
    assert "无法完整确认微生物培养检查报告是否齐全" in f_miss["findings"]

    # 4. 出院时报告内容不可用（占位文本）
    r_unavail, f_unavail = await _run_end_to_end(
        CULTURE_RULE,
        rows_by_source=_merge_rows(_culture_event_1_rows(), _culture_event_2_pending()),
        horizon=HORIZON_DISCHARGE,
    )
    assert (r_unavail.final_state.value, r_unavail.reason_code) == ("data_gap", "target_report_missing")
    assert "仍在待报" not in f_unavail["findings"]

    # 5. 执行未确认
    unconfirmed_2 = {
        ORDER_SOURCE: (
            {"order_id": "ORD-CU-2", "order_name": "痰培养+药敏", "order_type": "检验", "order_status": "已开立"},
        ),
    }
    r_unconf, f_unconf = await _run_end_to_end(
        CULTURE_RULE, rows_by_source=_merge_rows(_culture_event_1_rows(), unconfirmed_2), horizon=HORIZON_RUNNING
    )
    assert (r_unconf.final_state.value, r_unconf.reason_code) == ("data_gap", "required_field_missing")
    assert "仍在待报" not in f_unconf["findings"]

    # 6. 关联冲突（主表指向未知 order_id）
    conflict_2 = {
        "labtest_master": (
            {**_culture_event_2_pending()["labtest_master"][0], "order_id": "ORD-UNKNOWN"},
        ),
        "labtest_item_report": _culture_event_2_pending()["labtest_item_report"],
    }
    r_conf, f_conf = await _run_end_to_end(
        CULTURE_RULE, rows_by_source=_merge_rows(_culture_event_1_rows(), conflict_2), horizon=HORIZON_RUNNING
    )
    assert (r_conf.final_state.value, r_conf.reason_code) == ("data_gap", "association_failed")
    assert "仍在待报" not in f_conf["findings"]
