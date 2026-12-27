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
    assert "头颅MRI平扫" in final["findings"]
    assert "胸部CT平扫" in final["findings"]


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
    """U1（MEDQC-611 确认口径）：解除缺 exam_master 忽略已有正式 exam_item_report 的硬阻断；
    医嘱表与报告表均完整且两条已实施医嘱均匹配正式报告时整例合规且计数为 2。"""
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
    assert [(ev["event_status"], ev["issue_kind"]) for ev in final["customer_display_facts"]["event_results"]] == [
        ("compliant", "report_present"),
        ("compliant", "report_present"),
    ]


@pytest.mark.asyncio
async def test_06_01_03_existing_protections_and_cancelled_or_scheduled_orders() -> None:
    """验证覆盖未知、真实截断、报告属他事件、关联不唯一保护继续生效，且已取消/仅预约医嘱不冒充已执行。"""
    base_rows = {
        ORDER_SOURCE: (_ct_order_1(),),
        "exam_master": (_ct_master_1(),),
        "exam_item_report": (_ct_report_1(),),
    }
    # 1. 有主记录与报告直接质控（不因 coverage="unknown" 阻断）
    unknown_scopes = {
        ORDER_SOURCE: _scope_entry(status="available", can_judge=False, row_count=1),
        "exam_master": _scope_entry(status="available", can_judge=False, row_count=1),
        "exam_item_report": _scope_entry(status="available", can_judge=False, row_count=1),
    }
    r_unk, f_unk = await _run_end_to_end(CT_RULE, rows_by_source=base_rows, scopes_by_source=unknown_scopes)
    assert (r_unk.final_state.value, r_unk.reason_code) == ("compliant", "requirement_satisfied")
    assert "胸部CT平扫" in f_unk["findings"]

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

    # 5. 已取消或仅预约医嘱不冒充已执行检查（U1：缺 exam_master 时已有正式报告覆盖唯一实际实施医嘱即合规）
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
        event_results = f_ok["customer_display_facts"]["event_results"]
        assert [(ev["event_status"], ev["issue_kind"]) for ev in event_results] == [
            ("compliant", "report_present"),
            ("not_applicable", "no_performed_event"),
        ]


def _unrelated_us_report() -> dict[str, Any]:
    return {
        "document_id": "DOC-US-1",
        "exam_id": "EX-US-1",
        "order_id": "ORD-US-999",
        "modality": "US",
        "exam_type": "US",
        "item_name": "腹部彩超",
        "exam_name": "腹部彩超",
        "report_time": "2026-06-02 10:00:00",
        "report_status": "已审核",
        "description": "肝胆脾胰双肾未见明显异常。",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order_extra", "expected_event_tuple", "expected_complete_case"),
    [
        (
            {"order_status": "执行", "carried_datetime": "2026-06-02 09:00:00"},
            ("data_gap", "execution_unconfirmed"),
            ("data_gap", "required_field_missing"),
        ),
        (
            {"order_status": "核实"},
            ("data_gap", "execution_unconfirmed"),
            ("data_gap", "required_field_missing"),
        ),
        (
            {"order_status": "撤销"},
            ("not_applicable", "no_performed_event"),
            ("not_applicable", "trigger_absent_complete"),
        ),
        (
            {"order_status": "已完成", "performed_datetime": "2026-06-02 09:00:00"},
            ("data_gap", "report_missing"),
            ("data_gap", "target_report_missing"),
        ),
    ],
)
async def test_06_01_03_unrelated_us_report_invariance_across_order_statuses(
    order_extra: dict[str, Any],
    expected_event_tuple: tuple[str, str],
    expected_complete_case: tuple[str, str],
) -> None:
    """增删一份无关彩超报告，原有 MRI 医嘱的识别、执行状态、事件结果与医生端文案必须完全一致。"""
    mri_order = {
        "order_id": "ORD-MRI-1",
        "order_name": "头颅MRI平扫",
        "prescribed_datetime": "2026-06-02 08:30:00",
        **order_extra,
    }
    # 1. exam_master 缺失（贴合现场 12 例形态）
    r_with, f_with = await _run_end_to_end(
        CT_RULE,
        rows_by_source={ORDER_SOURCE: (mri_order,), "exam_item_report": (_unrelated_us_report(),)},
        scopes_by_source={
            ORDER_SOURCE: _scope_entry(status="available", can_judge=False, row_count=1),
            "exam_item_report": _scope_entry(status="available", can_judge=False, row_count=1),
        },
        unavailable_sources=frozenset({"exam_master"}),
    )
    r_without, f_without = await _run_end_to_end(
        CT_RULE,
        rows_by_source={ORDER_SOURCE: (mri_order,), "exam_item_report": ()},
        scopes_by_source={
            ORDER_SOURCE: _scope_entry(status="available", can_judge=False, row_count=1),
            "exam_item_report": _scope_entry(status="empty_unconfirmed", can_judge=False, row_count=0),
        },
        unavailable_sources=frozenset({"exam_master"}),
    )
    expected_missing_master_reason = (
        "target_report_missing"
        if expected_event_tuple == ("data_gap", "report_missing")
        else "source_unavailable"
    )
    assert (r_with.final_state.value, r_with.reason_code) == (
        r_without.final_state.value,
        r_without.reason_code,
    ) == ("data_gap", expected_missing_master_reason)
    assert f_with["customer_display_facts"]["event_results"] == f_without["customer_display_facts"]["event_results"]
    assert len(f_with["customer_display_facts"]["non_target_reports"]) == 1
    assert "腹部彩超" in f_with["findings"]
    assert (
        f_with["customer_display_facts"]["event_results"][0]["event_status"],
        f_with["customer_display_facts"]["event_results"][0]["issue_kind"],
    ) == expected_event_tuple

    # 2. exam_master 完整但空行：验证撤销排重后整例不适用、执行/核实仍待核、已完成缺报告仍待核，同时保留非目标彩超报告展示
    r_comp_with, f_comp_with = await _run_end_to_end(
        CT_RULE,
        rows_by_source={ORDER_SOURCE: (mri_order,), "exam_master": (), "exam_item_report": (_unrelated_us_report(),)},
    )
    r_comp_without, f_comp_without = await _run_end_to_end(
        CT_RULE,
        rows_by_source={ORDER_SOURCE: (mri_order,), "exam_master": (), "exam_item_report": ()},
    )
    assert (r_comp_with.final_state.value, r_comp_with.reason_code) == expected_complete_case
    assert (r_comp_without.final_state.value, r_comp_without.reason_code) == expected_complete_case
    assert f_comp_with["customer_display_facts"]["event_results"] == f_comp_without["customer_display_facts"]["event_results"]
    assert "腹部彩超" in f_comp_with["findings"]
    if expected_complete_case[0] == "not_applicable":
        assert "本次材料中未见需要核对报告完整性的CT/MRI检查事件" in f_comp_with["findings"]
    else:
        assert "均找到" not in f_comp_with["findings"]


@pytest.mark.asyncio
async def test_06_01_03_two_distinct_orders_with_unrelated_us_report_order_invariant() -> None:
    """两条不同 MRI/CT 医嘱 + 一份无关彩超报告，循环中不得因首条医嘱吞掉次条；交换医嘱顺序输出完全一致。"""
    mri_exec = {
        "order_id": "ORD-MRI-1",
        "order_name": "头颅MRI平扫",
        "order_status": "执行",
        "prescribed_datetime": "2026-06-02 08:30:00",
    }
    ct_verify = {
        "order_id": "ORD-CT-2",
        "order_name": "胸部CT平扫",
        "order_status": "核实",
        "prescribed_datetime": "2026-06-02 09:00:00",
    }
    r_ab, f_ab = await _run_end_to_end(
        CT_RULE,
        rows_by_source={
            ORDER_SOURCE: (mri_exec, ct_verify),
            "exam_item_report": (_unrelated_us_report(),),
        },
        unavailable_sources=frozenset({"exam_master"}),
    )
    r_ba, f_ba = await _run_end_to_end(
        CT_RULE,
        rows_by_source={
            ORDER_SOURCE: (ct_verify, mri_exec),
            "exam_item_report": (_unrelated_us_report(),),
        },
        unavailable_sources=frozenset({"exam_master"}),
    )
    assert (r_ab.final_state.value, r_ab.reason_code) == (r_ba.final_state.value, r_ba.reason_code)
    assert f_ab["customer_display_facts"] == f_ba["customer_display_facts"]
    assert f_ab["findings"] == f_ba["findings"]
    target_events = [
        (ev["event_status"], ev["issue_kind"], ev.get("event_name"))
        for ev in f_ab["customer_display_facts"]["event_results"]
        if ev["issue_kind"] != "source_scope_incomplete"
    ]
    assert target_events == [
        ("data_gap", "execution_unconfirmed", "胸部CT平扫"),
        ("data_gap", "execution_unconfirmed", "头颅MRI平扫"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("ct_report_linked", [False, True])
@pytest.mark.parametrize("mri_status", ["执行", "核实"])
async def test_06_01_03_formal_ct_report_keeps_unlinked_mri_order_visible_without_counting_completed(
    ct_report_linked: bool,
    mri_status: str,
) -> None:
    """同例已有一份正式 CT 报告时，另一条不能可靠配对的 MRI 医嘱仍可见且记为执行未知，不算第二次已完成检查。"""
    ct_report = _ct_report_1() if ct_report_linked else _ct_report_1(order_id="")
    orders = (
        (_ct_order_1(), {"order_id": "ORD-MRI-2", "order_name": "头颅MRI平扫", "order_status": mri_status})
        if ct_report_linked
        else ({"order_id": "ORD-MRI-2", "order_name": "头颅MRI平扫", "order_status": mri_status},)
    )
    reduced, final = await _run_end_to_end(
        CT_RULE,
        rows_by_source={
            ORDER_SOURCE: orders,
            "exam_master": (_ct_master_1() if ct_report_linked else {**_ct_master_1(), "order_id": ""},),
            "exam_item_report": (ct_report,),
        },
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", "required_field_missing")
    assert (final["status"], final["reason_code"]) == ("data_gap", "required_field_missing")
    event_results = final["customer_display_facts"]["event_results"]
    assert [(ev["event_status"], ev["issue_kind"]) for ev in event_results] == [
        ("compliant", "report_present"),
        ("data_gap", "execution_unconfirmed"),
    ]
    assert "均找到" not in final["findings"]
    assert "2次" not in final["findings"]


@pytest.mark.asyncio
async def test_06_01_03_normal_capture_entry_multi_detail_multi_exam_and_unproven_report_order_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """从正常业务取材入口验证：
    1. 生产 CDM 形态（exam_master 缺失，报告无 order_id）不猜配，保留已有正式报告与医嘱关联未确认两项事实；
    2. 经获准 exam_master.order_id 关联时，一检查多明细只生成 1 个目标事件；一单多检查不误并，保留关联失败；
    3. 正常取材下增删无关彩超报告且源表含 carried_datetime，不把执行或 carried_datetime 误判为已完成。
    """
    from sqlalchemy import create_engine, event as sa_event, inspect as sa_inspect, text as sa_text

    from app.services.bundles import assembly as bundle_assembly
    from app.services.luxian_0609 import source_evidence_reader as reader
    from app.services.luxian_0609.evidence_snapshot_provider import (
        build_luxian_0609_evidence_read_session,
    )

    inst, pat, vis = "SYN-CAP-INST", "SYN-CAP-PAT", "SYN-CAP-VIS"

    async def _run_via_normal_capture(
        *,
        orders: Sequence[Mapping[str, Any]],
        reports: Sequence[Mapping[str, Any]],
        masters: Sequence[Mapping[str, Any]] | None,
    ) -> tuple[Any, dict[str, Any]]:
        engine = create_engine("sqlite:///:memory:")

        @sa_event.listens_for(engine, "connect")
        def _do_connect(dbapi_connection, _connection_record):
            dbapi_connection.isolation_level = None

        @sa_event.listens_for(engine, "begin")
        def _do_begin(conn):
            conn.exec_driver_sql("BEGIN")

        try:
            with engine.begin() as conn:
                conn.execute(
                    sa_text(
                        """
                        CREATE TABLE inpat_nondrug_order (
                            institute_id TEXT, patient_id TEXT, visit_id TEXT,
                            order_id TEXT, order_name TEXT, order_status TEXT,
                            start_time TEXT, order_time TEXT, prescribed_datetime TEXT,
                            carried_datetime TEXT
                        )
                        """
                    )
                )
                for row in orders:
                    conn.execute(
                        sa_text(
                            """
                            INSERT INTO inpat_nondrug_order VALUES (
                                :inst, :pat, :vis, :order_id, :order_name, :order_status,
                                :start_time, :order_time, :prescribed_datetime, :carried_datetime
                            )
                            """
                        ),
                        {
                            "inst": inst,
                            "pat": pat,
                            "vis": vis,
                            "order_id": row.get("order_id"),
                            "order_name": row.get("order_name"),
                            "order_status": row.get("order_status"),
                            "start_time": row.get("start_time"),
                            "order_time": row.get("order_time"),
                            "prescribed_datetime": row.get("prescribed_datetime"),
                            "carried_datetime": row.get("carried_datetime"),
                        },
                    )
                conn.execute(
                    sa_text(
                        """
                        CREATE TABLE exam_item_report (
                            institute_id TEXT, patient_id TEXT, visit_id TEXT,
                            document_id TEXT, exam_id TEXT, order_id TEXT,
                            modality TEXT, exam_type TEXT, item_code TEXT,
                            item_name TEXT, exam_name TEXT, exam_item_name TEXT,
                            report_time TEXT, exam_impression TEXT, description TEXT,
                            record_content TEXT
                        )
                        """
                    )
                )
                for row in reports:
                    conn.execute(
                        sa_text(
                            """
                            INSERT INTO exam_item_report VALUES (
                                :inst, :pat, :vis, :document_id, :exam_id, :order_id,
                                :modality, :exam_type, :item_code, :item_name, :exam_name,
                                :exam_item_name, :report_time, :exam_impression, :description,
                                :record_content
                            )
                            """
                        ),
                        {
                            "inst": inst,
                            "pat": pat,
                            "vis": vis,
                            "document_id": row.get("document_id"),
                            "exam_id": row.get("exam_id"),
                            "order_id": row.get("order_id"),
                            "modality": row.get("modality"),
                            "exam_type": row.get("exam_type"),
                            "item_code": row.get("item_code"),
                            "item_name": row.get("item_name"),
                            "exam_name": row.get("exam_name"),
                            "exam_item_name": row.get("exam_item_name"),
                            "report_time": row.get("report_time"),
                            "exam_impression": row.get("exam_impression"),
                            "description": row.get("description"),
                            "record_content": row.get("record_content"),
                        },
                    )
                if masters is not None:
                    conn.execute(
                        sa_text(
                            """
                            CREATE TABLE exam_master (
                                institute_id TEXT, patient_id TEXT, visit_id TEXT,
                                exam_id TEXT, order_id TEXT, modality TEXT,
                                exam_type TEXT, exam_name TEXT, exam_time TEXT,
                                report_time TEXT, exam_result_status TEXT, report_status TEXT
                            )
                            """
                        )
                    )
                    for row in masters:
                        conn.execute(
                            sa_text(
                                """
                                INSERT INTO exam_master VALUES (
                                    :inst, :pat, :vis, :exam_id, :order_id, :modality,
                                    :exam_type, :exam_name, :exam_time, :report_time,
                                    :exam_result_status, :report_status
                                )
                                """
                            ),
                            {
                                "inst": inst,
                                "pat": pat,
                                "vis": vis,
                                "exam_id": row.get("exam_id"),
                                "order_id": row.get("order_id"),
                                "modality": row.get("modality"),
                                "exam_type": row.get("exam_type"),
                                "exam_name": row.get("exam_name"),
                                "exam_time": row.get("exam_time"),
                                "report_time": row.get("report_time"),
                                "exam_result_status": row.get("exam_result_status"),
                                "report_status": row.get("report_status"),
                            },
                        )

            inspector = sa_inspect(engine)
            table_columns = {
                t: (tuple(c["name"] for c in inspector.get_columns(t)) if inspector.has_table(t) else ())
                for t in ("inpat_nondrug_order", "exam_master", "exam_item_report", "inpat_registration")
            }
            monkeypatch.setattr(bundle_assembly, "_source_engine", lambda _schema: engine)
            monkeypatch.setattr(bundle_assembly, "_get_table_columns", lambda _s, t: list(table_columns.get(t, ())))
            monkeypatch.setattr(bundle_assembly, "_default_source_schema", lambda: "main")
            monkeypatch.setattr(bundle_assembly, "_qualified_table", lambda _s, t: bundle_assembly._quote_ident(t))
            monkeypatch.setattr(reader, "_case_source_schema", lambda **_kw: "main")
            monkeypatch.setattr(snapshot_context, "source_binding", lambda _identity: "synthetic-capture-binding")

            with engine.begin() as conn:
                state: dict[str, Any] = {
                    "identity": [inst, pat, vis],
                    "binding": "synthetic-capture-binding",
                    "schema": "main",
                    "engine": engine,
                    "connection": conn,
                    "columns": dict(table_columns),
                    "tables": {},
                    "queries": {},
                }
                args = {"institute_id": inst, "patient_id": pat, "visit_id": vis, "source_schema": "main"}
                catalog = reader.capture_source_catalog()
                with snapshot_context.recording(state):
                    for fn in (
                        reader.read_luxian_0609_exam_lab_order_rows,
                        reader.read_luxian_0609_discharge_horizon_rows,
                    ):
                        try:
                            fn(**args)
                        except (
                            reader.SourceEvidenceUnavailable,
                            reader.SourceEvidenceQueryError,
                            reader.SourceEvidenceTruncated,
                        ):
                            pass
                    for key in catalog["snapshot_source_keys"]:
                        try:
                            reader.read_luxian_0609_snapshot_source_rows(source_key=key, **args)
                        except (
                            reader.SourceEvidenceUnavailable,
                            reader.SourceEvidenceQueryError,
                            reader.SourceEvidenceTruncated,
                        ):
                            pass

            frozen_state = {k: v for k, v in state.items() if k not in {"engine", "connection"}}
            with snapshot_context.activate(frozen_state):
                session = build_luxian_0609_evidence_read_session(
                    selected_rule_ids=(CT_RULE,),
                    institute_id=inst,
                    patient_id=pat,
                    visit_id=vis,
                    source_schema="main",
                    created_at="2026-06-10T12:00:00+08:00",
                    evaluation_as_of_date="2026-06-08",
                )
                wrapper_rules = [{"rule_id": CT_RULE, "rule_code": CT_RULE, "name": CT_RULE}]
                execution = await execute_luxian_0609_native_exam_lab_rules(
                    rule_ids=(CT_RULE,),
                    wrapper_rules=wrapper_rules,
                    evidence_payload={},
                    llm_client=_ForbiddenClient(),
                    evidence_snapshot=session.snapshot,
                    evidence_materials=session.materials,
                    decision_rule_ids=(CT_RULE,),
                )
                reduced_tuple = bind_and_reduce_luxian_0609_rule_decisions(
                    decisions=execution.decisions,
                    expected_rule_ids=(CT_RULE,),
                    snapshot=session.snapshot,
                    evidence_materials=session.materials,
                )
                aggregated = aggregate_luxian_0609_results(
                    wrapper_rules=wrapper_rules,
                    execution_results=list(execution.results),
                    reduced_decisions=reduced_tuple,
                    audit_context={
                        "visit_id": vis,
                        "model_name": "",
                        "evidence_payload": None,
                        "evidence_snapshot": session.snapshot,
                        "evidence_materials": session.materials,
                    },
                    delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
                    customer_display_facts=execution.customer_display_facts,
                )
            assert luxian_0609_customer_result_contract_holds(aggregated[0])
            return reduced_tuple[0], aggregated[0]
        finally:
            engine.dispose()

    mri_done_order = {
        "order_id": "ORD-MRI-1",
        "order_name": "头颅MRI平扫",
        "order_status": "已完成",
        "prescribed_datetime": "2026-06-02 08:30:00",
    }
    mri_detail_1 = {
        "document_id": "DOC-MRI-1A",
        "exam_id": "EX-MRI-1",
        "order_id": "ORD-MRI-1",
        "modality": "MRI",
        "exam_type": "MRI",
        "item_code": "T1",
        "item_name": "头颅MRI平扫-T1",
        "exam_name": "头颅MRI平扫",
        "report_time": "2026-06-02 11:00:00",
        "exam_impression": "脑实质未见异常信号。",
    }
    mri_detail_2 = {
        **mri_detail_1,
        "document_id": "DOC-MRI-1B",
        "item_code": "T2",
        "item_name": "头颅MRI平扫-T2",
        "exam_impression": "脑室系统未见扩张。",
    }
    mri_master_1 = {
        "exam_id": "EX-MRI-1",
        "order_id": "ORD-MRI-1",
        "modality": "MRI",
        "exam_type": "MRI",
        "exam_name": "头颅MRI平扫",
        "exam_time": "2026-06-02 09:00:00",
        "report_time": "2026-06-02 11:00:00",
        "exam_result_status": "已完成",
        "report_status": "已审核",
    }

    # 1. 正常取材 + 缺 exam_master：报告无 order_id，不按名称/日期猜配，保留已有正式报告与医嘱关联未确认两项事实
    r_no_key, f_no_key = await _run_via_normal_capture(
        orders=(mri_done_order,),
        reports=(dict(mri_detail_1, order_id=None), dict(mri_detail_2, order_id=None)),
        masters=None,
    )
    assert (r_no_key.final_state.value, r_no_key.reason_code) == ("data_gap", "association_failed")
    assert [(ev["event_status"], ev["issue_kind"]) for ev in f_no_key["customer_display_facts"]["event_results"]] == [
        ("compliant", "report_present"),
        ("data_gap", "association_unresolved"),
    ]
    assert "均找到" not in f_no_key["findings"]

    # U1（MEDQC-611 确认口径）：显式医嘱键已投影且正式报告完整覆盖时，不再因缺 exam_master 阻断合规。
    linked, linked_facts = await _run_via_normal_capture(
        orders=(mri_done_order,), reports=(mri_detail_1, mri_detail_2), masters=None,
    )
    assert (linked.final_state.value, linked.reason_code) == ("compliant", "requirement_satisfied")
    assert linked_facts["customer_display_facts"]["event_count"] == 1
    assert linked_facts["customer_display_facts"]["event_results"][0]["issue_kind"] == "report_present"

    # 2. 正常取材 + 获准 exam_master.order_id：一检查多明细（2 条报告明细）合并为 1 个唯一关联目标事件
    r_multi_detail, f_multi_detail = await _run_via_normal_capture(
        orders=(mri_done_order,),
        reports=(mri_detail_1, mri_detail_2),
        masters=(mri_master_1,),
    )
    assert (r_multi_detail.final_state.value, r_multi_detail.reason_code) == ("compliant", "requirement_satisfied")
    assert f_multi_detail["customer_display_facts"]["event_count"] == 1
    assert "头颅MRI平扫" in f_multi_detail["findings"]
    assert "已找到可读取的对应正式报告" in f_multi_detail["findings"]

    # 3. 正常取材 + 获准 exam_master.order_id：一单多检查（两项不同 exam_id 共享同一 order_id）不误并
    r_multi_exam, f_multi_exam = await _run_via_normal_capture(
        orders=(mri_done_order,),
        reports=(mri_detail_1, {**mri_detail_1, "document_id": "DOC-MRI-2", "exam_id": "EX-MRI-2"}),
        masters=(mri_master_1, {**mri_master_1, "exam_id": "EX-MRI-2"}),
    )
    assert (r_multi_exam.final_state.value, r_multi_exam.reason_code) == ("data_gap", "association_failed")
    assert [(ev["event_status"], ev["issue_kind"]) for ev in f_multi_exam["customer_display_facts"]["event_results"]] == [
        ("data_gap", "association_unresolved"),
        ("data_gap", "association_unresolved"),
    ]
    assert "均找到" not in f_multi_exam["findings"]

    # 4. 正常取材 + 裸值“执行”与 carried_datetime：不误判已完成，增删无关彩超输出完全一致
    exec_order = {
        "order_id": "ORD-MRI-EXEC",
        "order_name": "头颅MRI平扫",
        "order_status": "执行",
        "prescribed_datetime": "2026-06-02 08:30:00",
        "carried_datetime": "2026-06-02 09:00:00",
    }
    r_cap_with, f_cap_with = await _run_via_normal_capture(
        orders=(exec_order,),
        reports=(_unrelated_us_report(),),
        masters=None,
    )
    r_cap_without, f_cap_without = await _run_via_normal_capture(
        orders=(exec_order,),
        reports=(),
        masters=None,
    )
    assert (r_cap_with.final_state.value, r_cap_with.reason_code) == (
        r_cap_without.final_state.value,
        r_cap_without.reason_code,
    ) == ("data_gap", "source_unavailable")
    assert f_cap_with["customer_display_facts"]["event_results"] == f_cap_without["customer_display_facts"]["event_results"]
    assert len(f_cap_with["customer_display_facts"]["non_target_reports"]) == 1
    assert "腹部彩超" in f_cap_with["findings"]
    assert f_cap_with["customer_display_facts"]["event_results"][0]["issue_kind"] == "execution_unconfirmed"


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

    # 3. 出院时仍缺报告（确认口径 B3：已执行、事件唯一、出院到期且来源覆盖完整 -> 报告完整性缺陷 S02）
    missing_2 = {
        ORDER_SOURCE: _culture_event_2_pending()[ORDER_SOURCE],
        "labtest_master": _culture_event_2_pending()["labtest_master"],
    }
    r_miss, f_miss = await _run_end_to_end(
        CULTURE_RULE, rows_by_source=_merge_rows(_culture_event_1_rows(), missing_2), horizon=HORIZON_DISCHARGE
    )
    assert (r_miss.final_state.value, r_miss.reason_code) == ("non_compliant", "requirement_violated")
    assert f_miss["customer_display_facts"]["report_missing_attribution"] == "report_issuance_or_archiving_gap"
    assert "仍在待报" not in f_miss["findings"]
    assert "未找到对应报告" in f_miss["findings"]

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


@pytest.mark.asyncio
@pytest.mark.parametrize("master_present", [True, False])
async def test_06_01_03_same_modality_unlinked_ct_order_not_swallowed_by_ct_report(
    master_present: bool,
) -> None:
    """Codex P1 反例：无医嘱关联键的胸部 CT 正式报告 + 独立编号状态为“执行”的腹部 CT 医嘱，不得因同属 CT 吞掉医嘱。"""
    abdomen_ct_order = {
        "order_id": "ORD-CT-ABD",
        "order_name": "腹部CT平扫",
        "order_status": "执行",
        "prescribed_datetime": "2026-06-03 08:30:00",
    }
    chest_ct_report = _ct_report_1(order_id="")
    rows: dict[str, tuple[dict[str, Any], ...]] = {
        ORDER_SOURCE: (abdomen_ct_order,),
        "exam_item_report": (chest_ct_report,),
    }
    unavailable: frozenset[str] = frozenset()
    if master_present:
        rows["exam_master"] = ({**_ct_master_1(), "order_id": ""},)
    else:
        unavailable = frozenset({"exam_master"})

    reduced, final = await _run_end_to_end(
        CT_RULE,
        rows_by_source=rows,
        unavailable_sources=unavailable,
    )
    # 存在正式报告且存在独立未关联有效医嘱：有检查主表但缺关联键时为 required_field_missing；
    # 缺失 exam_master 但已有正式报告且无法建立医嘱-报告关联时为 association_failed（不得按数量配对判合规）。
    expected_reason = "required_field_missing" if master_present else "association_failed"
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", expected_reason)
    assert (final["status"], final["reason_code"]) == ("data_gap", expected_reason)
    event_results = final["customer_display_facts"]["event_results"]
    expected_events = [
        ("compliant", "report_present"),
        ("data_gap", "execution_unconfirmed"),
    ]
    if not master_present:
        assert not final["customer_display_facts"]["review_scope_complete"]
    assert [(ev["event_status"], ev["issue_kind"]) for ev in event_results] == expected_events
    assert "均找到" not in final["findings"]
    assert "1次" not in final["findings"]
    assert "2次" not in final["findings"]

    # 对照保留“无来源 vs 关联失败”边界：缺失 exam_master 且无任何正式报告时，仍为 source_unavailable。
    if not master_present:
        no_report_reduced, no_report_final = await _run_end_to_end(
            CT_RULE,
            rows_by_source={
                ORDER_SOURCE: (abdomen_ct_order,),
                "exam_item_report": (),
            },
            unavailable_sources=frozenset({"exam_master"}),
        )
        assert (no_report_reduced.final_state.value, no_report_reduced.reason_code) == (
            "data_gap",
            "source_unavailable",
        )
        assert (no_report_final["status"], no_report_final["reason_code"]) == (
            "data_gap",
            "source_unavailable",
        )


@pytest.mark.asyncio
async def test_06_01_03_exam_master_truncated_or_unproven_blocks_compliance_even_when_report_and_order_complete() -> None:
    """exam_master 真实截断保留 source_truncated；覆盖未知但主表与报告匹配时按证据优先直接判合规。"""
    rows = {
        ORDER_SOURCE: (),
        "exam_master": (_ct_master_1(),),
        "exam_item_report": (_ct_report_1(),),
    }
    # 1. exam_master 真实截断 -> data_gap / source_truncated
    r_trunc, f_trunc = await _run_end_to_end(
        CT_RULE,
        rows_by_source=rows,
        truncated_sources=frozenset({"exam_master"}),
    )
    assert (r_trunc.final_state.value, r_trunc.reason_code) == ("data_gap", "source_truncated")
    assert (f_trunc["status"], f_trunc["reason_code"]) == ("data_gap", "source_truncated")
    assert f_trunc["customer_display_facts"]["review_scope_complete"] is False
    assert "均找到" not in f_trunc["findings"]

    # 2. exam_master 存在且与正式报告匹配（coverage="unknown"）-> compliant / requirement_satisfied
    r_unk, f_unk = await _run_end_to_end(
        CT_RULE,
        rows_by_source=rows,
        scopes_by_source={
            ORDER_SOURCE: _scope_entry(status="empty_unconfirmed", can_judge=True, row_count=0),
            "exam_master": _scope_entry(status="available", can_judge=False, row_count=1),
            "exam_item_report": _scope_entry(status="available", can_judge=True, row_count=1),
        },
    )
    assert (r_unk.final_state.value, r_unk.reason_code) == ("compliant", "requirement_satisfied")
    assert (f_unk["status"], f_unk["reason_code"]) == ("compliant", "requirement_satisfied")
    assert f_unk["customer_display_facts"]["review_scope_complete"] is True


@pytest.mark.asyncio
async def test_06_03_02_single_culture_order_with_two_distinct_test_ids_stays_compliant() -> None:
    """Codex P2 对照：一条培养医嘱对应两个不同 test_id 且各有同键正式报告，保留原有整例合规结论，不受影像歧义判断影响。"""
    rows = {
        ORDER_SOURCE: (
            {
                "order_id": "ORD-CU-PAIR",
                "order_name": "血培养套瓶+药敏",
                "order_type": "检验",
                "order_status": "已完成",
                "performed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "labtest_master": (
            {
                "test_id": "LAB-CU-AEROBIC",
                "order_id": "ORD-CU-PAIR",
                "labtest_subject": "需氧血培养",
                "specimen_collection_datetime": "2026-06-02 09:10:00",
                "report_datetime": "2026-06-03 14:00:00",
                "report_status": "已审核",
            },
            {
                "test_id": "LAB-CU-ANAEROBIC",
                "order_id": "ORD-CU-PAIR",
                "labtest_subject": "厌氧血培养",
                "specimen_collection_datetime": "2026-06-02 09:10:00",
                "report_datetime": "2026-06-03 14:30:00",
                "report_status": "已审核",
            },
        ),
        "labtest_item_report": (
            {
                "test_id": "LAB-CU-AEROBIC",
                "order_id": "ORD-CU-PAIR",
                "labtest_subject": "需氧血培养",
                "lab_item_name": "血培养",
                "result": "未见致病菌生长",
                "report_datetime": "2026-06-03 14:00:00",
                "report_status": "已审核",
            },
            {
                "test_id": "LAB-CU-ANAEROBIC",
                "order_id": "ORD-CU-PAIR",
                "labtest_subject": "厌氧血培养",
                "lab_item_name": "血培养",
                "result": "未见致病菌生长",
                "report_datetime": "2026-06-03 14:30:00",
                "report_status": "已审核",
            },
        ),
    }
    reduced, final = await _run_end_to_end(
        CULTURE_RULE, rows_by_source=rows, horizon=HORIZON_DISCHARGE
    )
    assert (reduced.final_state.value, reduced.reason_code) == ("compliant", "requirement_satisfied")
    assert (final["status"], final["reason_code"]) == ("compliant", "requirement_satisfied")
    facts = final["customer_display_facts"]
    assert facts["event_count"] == 2
    assert [(ev["event_status"], ev["issue_kind"]) for ev in facts["event_results"]] == [
        ("compliant", "report_present"),
        ("compliant", "report_present"),
    ]
    assert final["findings"] == "已核对2次微生物培养检查，均找到可读取的对应报告。"
