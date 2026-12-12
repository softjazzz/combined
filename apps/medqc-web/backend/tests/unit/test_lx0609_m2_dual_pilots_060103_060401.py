"""M2 双试点（LX0609-06-01-03 与 LX0609-06-04-01）端到端回归测试。

严格使用隔离内存 SQLite / 合成快照与规则生产执行链：
`execute_*` -> `bind_and_reduce_luxian_0609_rule_decisions` -> `guard_decision`
-> `aggregate_luxian_0609_results(CANONICAL_RESULT_DELIVERY_MODE)`
-> `envelope_item_from_rule_result`。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from sqlalchemy import create_engine, event as sa_event, text as sa_text

from app.database import clinical_connection as clinical
from app.services import case_material_capture as capture
from app.services import case_material_snapshot as snapshot_ctx
from app.services.luxian_0609 import source_evidence_reader as reader
from app.services.luxian_0609.canonical_result_finalizer import (
    luxian_0609_customer_result_contract_holds,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot import Luxian0609EvidenceSnapshot
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    SourceEvidenceUnavailable,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.qc_workspace.canonical_result_store import (
    envelope_item_from_rule_result,
)


CT_RULE = "LX0609-06-01-03"
CV_RULE = "LX0609-06-04-01"
ORDER_SOURCE = "inpat_nondrug_order.exam_lab_order"
HORIZON_MATURE = (
    {
        "horizon_date": "2026-06-03",
        "horizon_datetime": "2026-06-03 18:00:00",
        "basis": "evaluation_as_of",
    },
)


class _ForbiddenLlmClient:
    async def generate(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("试点规则不得调用模型")


def _scope(
    *,
    status: str,
    can_judge: bool,
    row_count: int,
) -> dict[str, Any]:
    return {
        "protocol": "cdm-auto-v1",
        "status": status,
        "coverage": "complete" if can_judge else "unknown",
        "can_judge_clinical_absence": can_judge,
        "row_count": row_count,
        "publication": "verified" if can_judge else "receipt_unverified",
        "publication_evidence": [],
        "publication_metadata_status": "verified" if can_judge else "metadata_unavailable",
    }


def _ct_order() -> dict[str, Any]:
    return {
        "order_id": "ORD-CT-1",
        "order_name": "胸部CT平扫",
        "order_status": "已完成",
        "prescribed_datetime": "2026-06-02 08:30:00",
        "performed_datetime": "2026-06-02 09:00:00",
    }


def _mri_order(*, status: str = "已完成", performed: bool = True) -> dict[str, Any]:
    row: dict[str, Any] = {
        "order_id": "ORD-MRI-2",
        "order_name": "头颅MRI平扫",
        "order_status": status,
        "prescribed_datetime": "2026-06-03 08:30:00",
    }
    if performed:
        row["performed_datetime"] = "2026-06-03 09:00:00"
    return row


def _ct_master() -> dict[str, Any]:
    return {
        "exam_id": "EX-CT-1",
        "order_id": "ORD-CT-1",
        "exam_type": "CT",
        "exam_name": "胸部CT平扫",
        "exam_time": "2026-06-02 09:00:00",
        "exam_result_status": "已完成",
    }


def _mri_master() -> dict[str, Any]:
    return {
        "exam_id": "EX-MRI-2",
        "order_id": "ORD-MRI-2",
        "exam_type": "MRI",
        "exam_name": "头颅MRI平扫",
        "exam_time": "2026-06-03 09:00:00",
        "exam_result_status": "已完成",
    }


def _ct_report(**extra: Any) -> dict[str, Any]:
    return {
        "document_id": "EXR-CT-1",
        "exam_id": "EX-CT-1",
        "order_id": "ORD-CT-1",
        "exam_type": "CT",
        "exam_name": "胸部CT平扫",
        "report_status": "已审核",
        "report_datetime": "2026-06-02 11:00:00",
        "exam_impression": "双肺未见明显实变影。",
        **extra,
    }


def _mri_report(**extra: Any) -> dict[str, Any]:
    return {
        "document_id": "EXR-MRI-2",
        "exam_id": "EX-MRI-2",
        "order_id": "ORD-MRI-2",
        "exam_type": "MRI",
        "exam_name": "头颅MRI平扫",
        "report_status": "已审核",
        "report_datetime": "2026-06-03 11:30:00",
        "exam_impression": "颅脑MRI平扫未见急性梗死灶。",
        **extra,
    }


def _unrelated_us_report() -> dict[str, Any]:
    return {
        "document_id": "EXR-US-1",
        "exam_id": "EX-US-1",
        "order_id": "ORD-US-9",
        "modality": "US",
        "exam_type": "US",
        "item_name": "腹部彩色多普勒超声",
        "exam_name": "腹部彩色多普勒超声",
        "report_status": "已审核",
        "report_time": "2026-06-02 10:00:00",
        "description": "肝胆胰脾双肾未见明显异常。",
    }


async def _run_pilot_chain(
    *,
    rule_id: str,
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    scopes_by_source: Mapping[str, Mapping[str, Any]] | None = None,
    unavailable_sources: frozenset[str] = frozenset(),
    truncated_sources: frozenset[str] = frozenset(),
    default_can_judge: bool = True,
) -> tuple[Any, dict[str, Any], dict[str, Any], Luxian0609EvidenceSnapshot]:
    def _read_rows(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        if key in unavailable_sources:
            raise SourceEvidenceUnavailable(f"{key} unavailable")
        rows = tuple(dict(item) for item in rows_by_source.get(key, ()))
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=key in truncated_sources,
            limit_rows=100,
        )

    effective_scopes = dict(scopes_by_source or {})
    if rule_id == CV_RULE and not effective_scopes:
        for key in (
            "labtest_master",
            "labtest_item_report",
            "crisis_value_record",
            "daily_course_record",
            "senior_course_record",
        ):
            if key in unavailable_sources:
                effective_scopes[key] = _scope(
                    status="table_missing", can_judge=False, row_count=0
                )
            else:
                count = len(rows_by_source.get(key, ()))
                status = (
                    "available"
                    if count
                    else ("empty" if default_can_judge else "empty_unconfirmed")
                )
                effective_scopes[key] = _scope(
                    status=status,
                    can_judge=default_can_judge,
                    row_count=count,
                )
    elif rule_id == CT_RULE and not effective_scopes:
        for key in (ORDER_SOURCE, "exam_master", "exam_item_report"):
            if key in unavailable_sources:
                effective_scopes[key] = _scope(
                    status="table_missing", can_judge=False, row_count=0
                )
            else:
                count = len(rows_by_source.get(key, ()))
                status = (
                    "available"
                    if count
                    else ("empty" if default_can_judge else "empty_unconfirmed")
                )
                effective_scopes[key] = _scope(
                    status=status,
                    can_judge=default_can_judge,
                    row_count=count,
                )

    with snapshot_ctx.activate(
        {"automatic_material": {"protocol": "cdm-auto-v1", "sources": effective_scopes}}
    ):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,),
            institute_id="INST-M2",
            patient_id="PAT-M2",
            visit_id="VIS-M2",
            source_schema="cdm",
            created_at="2026-06-05T12:00:00+08:00",
            evaluation_as_of_date="2026-06-05",
            evaluation_horizon_policy="frozen_task_date",
            row_reader=_read_rows,
        )
        wrapper_rules = [{"rule_id": rule_id, "rule_code": rule_id, "name": rule_id}]
        if rule_id == CT_RULE:
            execution = await execute_luxian_0609_native_exam_lab_rules(
                rule_ids=(rule_id,),
                decision_rule_ids=(rule_id,),
                wrapper_rules=wrapper_rules,
                evidence_payload={},
                llm_client=_ForbiddenLlmClient(),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        else:
            execution = await execute_luxian_0609_native_extended_document_rules(
                rule_ids=(rule_id,),
                decision_rule_ids=(rule_id,),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                llm_client=_ForbiddenLlmClient(),
            )
        reduced_tuple = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        canonical = aggregate_luxian_0609_results(
            wrapper_rules=wrapper_rules,
            execution_results=list(execution.results),
            reduced_decisions=reduced_tuple,
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=execution.customer_display_facts,
            audit_context={
                "visit_id": "VIS-M2",
                "model_name": "",
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
        )[0]
    assert execution.llm_call_count == 0
    assert luxian_0609_customer_result_contract_holds(canonical)
    envelope = envelope_item_from_rule_result(canonical)
    return reduced_tuple[0], canonical, envelope, session.snapshot


# ==================== 试点一：LX0609-06-01-03 ====================


@pytest.mark.asyncio
async def test_06_01_03_missing_master_with_single_ct_report_stays_data_gap_and_keeps_report_fact() -> None:
    """主表缺失 + 报告表有正式 CT 报告 + 医嘱表完整零行 -> 不得判合规，保留已见报告事实与准确文案。"""
    reduced, canonical, envelope, _ = await _run_pilot_chain(
        rule_id=CT_RULE,
        rows_by_source={
            ORDER_SOURCE: (),
            "exam_item_report": (_ct_report(),),
        },
        unavailable_sources=frozenset({"exam_master"}),
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_unavailable",
    )
    assert (canonical["status"], canonical["reason_code"]) == (
        "data_gap",
        "source_unavailable",
    )
    facts = canonical["customer_display_facts"]
    assert facts["review_scope_complete"] is False
    assert [(ev["event_status"], ev["issue_kind"]) for ev in facts["event_results"]] == [
        ("compliant", "report_present"),
        ("data_gap", "source_scope_incomplete"),
    ]
    assert (
        envelope["findings"]
        == "已找到 1 份正式CT/MRI检查报告，但当前无法完整确认CT/MRI检查报告是否齐全。"
    )
    assert "均找到" not in envelope["findings"]
    assert "检查主记录与报告" not in envelope["evidence"]


@pytest.mark.asyncio
async def test_06_01_03_complete_empty_ledger_contradicting_real_ct_report_stays_data_gap() -> None:
    """Codex 补充反例 1：exam_master 声称完整零行 + 1 份正式 CT 报告 -> 不得自证合规，保留已见正式报告事实。"""
    reduced, canonical, envelope, _ = await _run_pilot_chain(
        rule_id=CT_RULE,
        rows_by_source={
            ORDER_SOURCE: (),
            "exam_master": (),
            "exam_item_report": (_ct_report(),),
        },
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_readiness_unproven",
    )
    facts = canonical["customer_display_facts"]
    assert facts["review_scope_complete"] is False
    assert [(ev["event_status"], ev["issue_kind"]) for ev in facts["event_results"]] == [
        ("compliant", "report_present"),
        ("data_gap", "source_scope_incomplete"),
    ]
    assert (
        envelope["findings"]
        == "已找到 1 份正式CT/MRI检查报告，但当前无法完整确认CT/MRI检查报告是否齐全。"
    )
    assert "均找到" not in envelope["findings"]


@pytest.mark.asyncio
async def test_06_01_03_listed_ct_with_orphan_formal_mri_report_stays_data_gap() -> None:
    """Codex 补充反例 2：exam_master 仅列 CT + 已匹配 CT 报告 + 另 1 份无主记录的 MRI 正式报告 -> 不得判整例合规。"""
    reduced, canonical, envelope, _ = await _run_pilot_chain(
        rule_id=CT_RULE,
        rows_by_source={
            ORDER_SOURCE: (),
            "exam_master": (_ct_master(),),
            "exam_item_report": (_ct_report(), _mri_report()),
        },
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_readiness_unproven",
    )
    facts = canonical["customer_display_facts"]
    assert facts["review_scope_complete"] is False
    assert [(ev["event_status"], ev["issue_kind"]) for ev in facts["event_results"]] == [
        ("compliant", "report_present"),
        ("compliant", "report_present"),
        ("data_gap", "source_scope_incomplete"),
    ]
    assert (
        envelope["findings"]
        == "已找到 2 份正式CT/MRI检查报告，但当前无法完整确认CT/MRI检查报告是否齐全。"
    )
    assert "均找到" not in envelope["findings"]


@pytest.mark.asyncio
@pytest.mark.parametrize("master_missing", [True, False])
async def test_06_01_03_mri_order_plus_unrelated_us_report_not_swallowed(
    master_missing: bool,
) -> None:
    """MRI 医嘱（裸‘执行’）+ 无关彩超报告：MRI 医嘱不得被无关彩超吞掉，保持 execution_unconfirmed。"""
    rows: dict[str, Sequence[Mapping[str, Any]]] = {
        ORDER_SOURCE: (_mri_order(status="执行", performed=False),),
        "exam_item_report": (_unrelated_us_report(),),
    }
    if not master_missing:
        rows["exam_master"] = ()
    reduced, canonical, envelope, _ = await _run_pilot_chain(
        rule_id=CT_RULE,
        rows_by_source=rows,
        unavailable_sources=frozenset({"exam_master"}) if master_missing else frozenset(),
    )
    expected_reason = "source_unavailable" if master_missing else "required_field_missing"
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", expected_reason)
    events = canonical["customer_display_facts"]["event_results"]
    assert events[0]["event_status"] == "data_gap"
    assert events[0]["issue_kind"] == "execution_unconfirmed"
    assert events[0]["event_name"] == "头颅MRI平扫"
    assert "均找到" not in envelope["findings"]


@pytest.mark.asyncio
async def test_06_01_03_complete_master_list_uniquely_matched_and_missing_and_ambiguous() -> None:
    """清单齐全且唯一匹配 -> 合规；已执行漏配 -> target_report_missing；歧义 -> association_failed。"""
    # 1. 清单齐全且匹配（2 项）
    r_ok, c_ok, e_ok, _ = await _run_pilot_chain(
        rule_id=CT_RULE,
        rows_by_source={
            ORDER_SOURCE: (_ct_order(), _mri_order()),
            "exam_master": (_ct_master(), _mri_master()),
            "exam_item_report": (_ct_report(), _mri_report()),
        },
    )
    assert (r_ok.final_state.value, r_ok.reason_code) == ("compliant", "requirement_satisfied")
    assert c_ok["customer_display_facts"]["event_count"] == 2
    assert e_ok["findings"] == "已核对2次CT/MRI检查，均找到可读取的对应报告。"

    # 2. 已执行漏配（CT 有正式报告，MRI 已执行但缺报告）
    r_miss, c_miss, e_miss, _ = await _run_pilot_chain(
        rule_id=CT_RULE,
        rows_by_source={
            ORDER_SOURCE: (_ct_order(), _mri_order()),
            "exam_master": (_ct_master(), _mri_master()),
            "exam_item_report": (_ct_report(),),
        },
    )
    assert (r_miss.final_state.value, r_miss.reason_code) == ("data_gap", "target_report_missing")
    assert [(ev["event_status"], ev["issue_kind"]) for ev in c_miss["customer_display_facts"]["event_results"]] == [
        ("compliant", "report_present"),
        ("data_gap", "report_missing"),
    ]
    assert "已找到 1 份正式CT/MRI检查报告" in e_miss["findings"]

    # 3. 关联歧义（两份不同 exam_id 的报告指向同一 order_id）
    r_ambig, c_ambig, e_ambig, _ = await _run_pilot_chain(
        rule_id=CT_RULE,
        rows_by_source={
            ORDER_SOURCE: (_ct_order(),),
            "exam_master": (_ct_master(),),
            "exam_item_report": (
                _ct_report(exam_id="EX-CT-1", order_id="ORD-CT-1"),
                _ct_report(document_id="EXR-CT-1B", exam_id="EX-CT-1B", order_id="ORD-CT-1"),
            ),
        },
    )
    assert (r_ambig.final_state.value, r_ambig.reason_code) == ("data_gap", "association_failed")
    assert "均找到" not in e_ambig["findings"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    [("unknown", "source_readiness_unproven"), ("truncated", "source_truncated")],
)
async def test_06_01_03_master_unknown_or_truncated_blocks_compliance(
    mode: str,
    expected_reason: str,
) -> None:
    """exam_master 覆盖未知或截断时，即使已有 CT 正式报告也保持待核。"""
    rows = {
        ORDER_SOURCE: (_ct_order(),),
        "exam_master": (_ct_master(),),
        "exam_item_report": (_ct_report(),),
    }
    if mode == "unknown":
        reduced, canonical, envelope, _ = await _run_pilot_chain(
            rule_id=CT_RULE,
            rows_by_source=rows,
            scopes_by_source={
                ORDER_SOURCE: _scope(status="available", can_judge=True, row_count=1),
                "exam_master": _scope(status="available", can_judge=False, row_count=1),
                "exam_item_report": _scope(status="available", can_judge=True, row_count=1),
            },
        )
    else:
        reduced, canonical, envelope, _ = await _run_pilot_chain(
            rule_id=CT_RULE,
            rows_by_source=rows,
            truncated_sources=frozenset({"exam_master"}),
        )
    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", expected_reason)
    assert canonical["customer_display_facts"]["review_scope_complete"] is False
    assert "均找到" not in envelope["findings"]


# ==================== 试点二：LX0609-06-04-01 ====================


def _cv_lab_base(
    *,
    report_time: str = "2026-06-01 10:00:00",
    test_id: str = "LAB-CV-1",
    item_name: str = "血清钾",
) -> dict[str, Any]:
    return {
        "document_id": f"lab-{test_id}",
        "test_id": test_id,
        "item_name": item_name,
        "result": "2.40",
        "abnormal_indicator": "PL",
        "report_time": report_time,
    }


def _cv_master(test_id: str = "LAB-CV-1", report_time: str = "2026-06-01 10:00:00") -> dict[str, Any]:
    return {
        "test_id": test_id,
        "labtest_subject": "电解质",
        "report_datetime": report_time,
    }


def _cv_record(record_time: str, *, test_id: str | None = "LAB-CV-1", doc_id: str = "CVR-1") -> dict[str, Any]:
    row: dict[str, Any] = {
        "document_id": doc_id,
        "document_title": "危急值处置记录",
        "record_time": record_time,
        "record_content": "收到血钾危急值报告，已立即静脉补钾并复查。",
    }
    if test_id is not None:
        row["test_id"] = test_id
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("can_judge", [False, True])
@pytest.mark.parametrize(
    "disp_time",
    ["2026-06-01 12:00:00", "2026-06-01 16:00:00"],
    ids=["timely_2h", "exact_6h00m00s"],
)
async def test_06_04_01_timely_and_exact_6h_boundary_compliant_under_both_scopes(
    can_judge: bool,
    disp_time: str,
) -> None:
    """2h 及时处置与恰好 6h00m00s 边界在未知覆盖与完整覆盖下均判合规。"""
    reduced, canonical, envelope, _ = await _run_pilot_chain(
        rule_id=CV_RULE,
        rows_by_source={
            "labtest_master": (_cv_master(),),
            "labtest_item_report": (_cv_lab_base(),),
            "crisis_value_record": (_cv_record(disp_time),),
            "daily_course_record": (),
            "senior_course_record": (),
            "evaluation_context.horizon": HORIZON_MATURE,
        },
        default_can_judge=can_judge,
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "compliant",
        "requirement_within_threshold",
    )
    assert canonical["status"] == "compliant"
    assert "规定时限 6 小时" in envelope["findings"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "disp_time",
    ["2026-06-01 16:00:01", "2026-06-01 18:00:00"],
    ids=["overdue_6h00m01s", "overdue_8h"],
)
async def test_06_04_01_overdue_confirmed_only_when_all_disposition_sources_complete(
    disp_time: str,
) -> None:
    """6h00m01s 与 8h 迟处置：三处置来源完整覆盖 -> non_compliant / threshold_exceeded；未知覆盖 -> data_gap。"""
    rows = {
        "labtest_master": (_cv_master(),),
        "labtest_item_report": (_cv_lab_base(),),
        "crisis_value_record": (_cv_record(disp_time),),
        "daily_course_record": (),
        "senior_course_record": (),
        "evaluation_context.horizon": HORIZON_MATURE,
    }
    r_ok, c_ok, e_ok, _ = await _run_pilot_chain(
        rule_id=CV_RULE, rows_by_source=rows, default_can_judge=True
    )
    assert (r_ok.final_state.value, r_ok.reason_code) == ("non_compliant", "threshold_exceeded")
    assert "规定时限 6 小时" in e_ok["findings"]
    assert "超过报告后 6 小时时限" in c_ok["evidence"]

    r_unk, c_unk, e_unk, _ = await _run_pilot_chain(
        rule_id=CV_RULE, rows_by_source=rows, default_can_judge=False
    )
    assert (r_unk.final_state.value, r_unk.reason_code) == (
        "data_gap",
        "source_readiness_unproven",
    )
    assert c_unk["data_gap_details"]["trigger_reason_code"] == "threshold_exceeded"
    assert "实际间隔" not in e_unk["findings"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gap_source",
    ["crisis_value_record", "daily_course_record", "senior_course_record"],
)
async def test_06_04_01_late_record_with_disposition_window_gap_never_marks_non_compliant(
    gap_source: str,
) -> None:
    """仅见 8h 晚记录，只要任一处置来源在 6h 窗口存在缺口/覆盖未知，无法排除更早处置，必须保持 data_gap。"""
    rows = {
        "labtest_master": (_cv_master(),),
        "labtest_item_report": (_cv_lab_base(),),
        "crisis_value_record": (_cv_record("2026-06-01 18:00:00"),),
        "daily_course_record": (),
        "senior_course_record": (),
        "evaluation_context.horizon": HORIZON_MATURE,
    }
    scopes = {
        "labtest_master": _scope(status="available", can_judge=True, row_count=1),
        "labtest_item_report": _scope(status="available", can_judge=True, row_count=1),
        "crisis_value_record": _scope(
            status="available", can_judge=gap_source != "crisis_value_record", row_count=1
        ),
        "daily_course_record": _scope(
            status="empty_unconfirmed" if gap_source == "daily_course_record" else "empty",
            can_judge=gap_source != "daily_course_record",
            row_count=0,
        ),
        "senior_course_record": _scope(
            status="empty_unconfirmed" if gap_source == "senior_course_record" else "empty",
            can_judge=gap_source != "senior_course_record",
            row_count=0,
        ),
    }
    reduced, canonical, envelope, _ = await _run_pilot_chain(
        rule_id=CV_RULE, rows_by_source=rows, scopes_by_source=scopes
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_readiness_unproven",
    )
    assert canonical["data_gap_details"]["trigger_reason_code"] == "threshold_exceeded"
    assert "暂无法核对危急值是否在6小时内处置" in envelope["findings"]


@pytest.mark.asyncio
async def test_06_04_01_unhandled_distinguishes_verified_missing_vs_unknown_vs_gap() -> None:
    """未见及时处置：完整覆盖 -> non_compliant / required_document_missing；未知或日期缺口 -> data_gap。"""
    rows = {
        "labtest_master": (_cv_master(),),
        "labtest_item_report": (_cv_lab_base(),),
        "crisis_value_record": (),
        "daily_course_record": (),
        "senior_course_record": (),
        "evaluation_context.horizon": HORIZON_MATURE,
    }
    # 1. 正对照：三处置来源完整覆盖 -> non_compliant / required_document_missing
    r_nc, c_nc, e_nc, _ = await _run_pilot_chain(
        rule_id=CV_RULE, rows_by_source=rows, default_can_judge=True
    )
    assert (r_nc.final_state.value, r_nc.reason_code) == (
        "non_compliant",
        "required_document_missing",
    )
    assert "未找到 6 小时内的危急值处置记录" in e_nc["findings"]
    assert "超过报告后 6 小时时限" not in e_nc["evidence"]

    # 2. 未知覆盖 -> data_gap / source_readiness_unproven
    r_unk, c_unk, e_unk, _ = await _run_pilot_chain(
        rule_id=CV_RULE, rows_by_source=rows, default_can_judge=False
    )
    assert (r_unk.final_state.value, r_unk.reason_code) == (
        "data_gap",
        "source_readiness_unproven",
    )
    assert c_unk["data_gap_details"]["trigger_reason_code"] == "required_document_missing"
    assert "未找到 6 小时内的危急值处置记录" not in e_unk["findings"]

    # 3. 仅有日常病程存在窗口日期缺口 -> data_gap / source_readiness_unproven
    r_gap, c_gap, _, _ = await _run_pilot_chain(
        rule_id=CV_RULE,
        rows_by_source=rows,
        scopes_by_source={
            "labtest_master": _scope(status="available", can_judge=True, row_count=1),
            "labtest_item_report": _scope(status="available", can_judge=True, row_count=1),
            "crisis_value_record": _scope(status="empty", can_judge=True, row_count=0),
            "daily_course_record": _scope(status="empty_unconfirmed", can_judge=False, row_count=0),
            "senior_course_record": _scope(status="empty", can_judge=True, row_count=0),
        },
    )
    assert (r_gap.final_state.value, r_gap.reason_code) == (
        "data_gap",
        "source_readiness_unproven",
    )
    assert c_gap["data_gap_details"]["trigger_reason_code"] == "required_document_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize("course_source,expected_label", [
    ("daily_course_record", "日常病程记录"),
    ("senior_course_record", "上级医师查房记录"),
])
@pytest.mark.parametrize("failure_mode", ["truncated", "unavailable"])
async def test_06_04_01_course_source_truncated_or_unavailable_blocks_non_compliant(
    course_source: str,
    expected_label: str,
    failure_mode: str,
) -> None:
    """日常病程或上级查房截断/不可用时，未见处置与仅见晚记录均退回 data_gap 并准确指出缺失来源。"""
    for late_rows in ((), (_cv_record("2026-06-01 18:00:00"),)):
        routine_row = (
            {
                "document_id": "dc-trunc-1",
                "document_title": "日常病程记录",
                "record_time": "2026-06-01 07:00:00",
                "record_content": "患者生命体征平稳，继续观察。",
            },
        )
        rows = {
            "labtest_master": (_cv_master(),),
            "labtest_item_report": (_cv_lab_base(),),
            "crisis_value_record": late_rows,
            "daily_course_record": (
                routine_row if (failure_mode == "truncated" and course_source == "daily_course_record") else ()
            ),
            "senior_course_record": (
                routine_row if (failure_mode == "truncated" and course_source == "senior_course_record") else ()
            ),
            "evaluation_context.horizon": HORIZON_MATURE,
        }
        kwargs: dict[str, Any] = {
            "truncated_sources": frozenset({course_source}) if failure_mode == "truncated" else frozenset(),
            "unavailable_sources": frozenset({course_source}) if failure_mode == "unavailable" else frozenset(),
        }
        reduced, canonical, envelope, _ = await _run_pilot_chain(
            rule_id=CV_RULE, rows_by_source=rows, default_can_judge=True, **kwargs
        )
        expected_reason = "source_truncated" if failure_mode == "truncated" else "source_unavailable"
        assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", expected_reason)
        assert expected_label in envelope["findings"]
        assert canonical["customer_display_facts"]["missing_source"] == course_source


@pytest.mark.asyncio
async def test_06_04_01_same_event_both_early_and_late_dispositions_keeps_compliant() -> None:
    """同一危急值事件同时有 2h 与 8h 两条处置时，取最早有效处置判合规（即使覆盖未知）。"""
    reduced, canonical, envelope, _ = await _run_pilot_chain(
        rule_id=CV_RULE,
        rows_by_source={
            "labtest_master": (_cv_master(),),
            "labtest_item_report": (_cv_lab_base(),),
            "crisis_value_record": (
                _cv_record("2026-06-01 18:00:00", doc_id="CVR-LATE"),
                _cv_record("2026-06-01 12:00:00", doc_id="CVR-EARLY"),
            ),
            "daily_course_record": (),
            "senior_course_record": (),
            "evaluation_context.horizon": HORIZON_MATURE,
        },
        default_can_judge=False,
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "compliant",
        "requirement_within_threshold",
    )
    assert canonical["customer_display_facts"]["actual_interval_hours"] == [2.0]
    assert "实际间隔 2.0 小时" in envelope["findings"]


@pytest.mark.asyncio
async def test_06_04_01_multi_event_ambiguous_disposition_returns_association_failed() -> None:
    """多危急值事件 + 无事件键处置记录 -> association_failed，绝不猜配。"""
    reduced, canonical, envelope, _ = await _run_pilot_chain(
        rule_id=CV_RULE,
        rows_by_source={
            "labtest_master": (
                _cv_master("LAB-A", "2026-06-01 08:00:00"),
                _cv_master("LAB-B", "2026-06-01 09:00:00"),
            ),
            "labtest_item_report": (
                _cv_lab_base(report_time="2026-06-01 08:00:00", test_id="LAB-A", item_name="血钾"),
                _cv_lab_base(report_time="2026-06-01 09:00:00", test_id="LAB-B", item_name="血钙"),
            ),
            "crisis_value_record": (_cv_record("2026-06-01 10:00:00", test_id=None),),
            "daily_course_record": (),
            "senior_course_record": (),
            "evaluation_context.horizon": HORIZON_MATURE,
        },
        default_can_judge=True,
    )
    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "association_failed",
    )
    assert "无法与各次危急值报告唯一对应" in envelope["findings"]
    assert canonical["status"] == "data_gap"


@pytest.mark.asyncio
async def test_06_04_01_capture_projects_crisis_report_id_and_test_id_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """物理表存在 report_id / test_id 时，正常 capture 取材不再丢弃，支持双事件按显式键精确关联。"""
    engine = create_engine("sqlite:///:memory:")

    @sa_event.listens_for(engine, "connect")
    def _do_connect(dbapi_connection, _connection_record):
        dbapi_connection.isolation_level = None

    @sa_event.listens_for(engine, "begin")
    def _do_begin(conn):
        conn.exec_driver_sql("BEGIN")

    inst, pat, vis = "INST-CAP", "PAT-CAP", "VIS-CAP"
    try:
        with engine.begin() as conn:
            conn.execute(
                sa_text(
                    "CREATE TABLE labtest_master (institute_id TEXT, patient_id TEXT, visit_id TEXT, test_id TEXT, labtest_subject TEXT, report_datetime TEXT)"
                )
            )
            conn.execute(
                sa_text(
                    "CREATE TABLE labtest_item_report (institute_id TEXT, patient_id TEXT, visit_id TEXT, document_id TEXT, report_id TEXT, test_id TEXT, item_name TEXT, result TEXT, abnormal_indicator TEXT, report_time TEXT)"
                )
            )
            conn.execute(
                sa_text(
                    "CREATE TABLE crisis_value_record (institute_id TEXT, patient_id TEXT, visit_id TEXT, document_id TEXT, report_id TEXT, test_id TEXT, document_title TEXT, record_time TEXT, record_content TEXT)"
                )
            )
            for tid, rtime in (("T-A", "2026-06-01 08:00:00"), ("T-B", "2026-06-01 09:00:00")):
                conn.execute(
                    sa_text("INSERT INTO labtest_master VALUES (:i, :p, :v, :t, '电解质', :rt)"),
                    {"i": inst, "p": pat, "v": vis, "t": tid, "rt": rtime},
                )
            conn.execute(
                sa_text("INSERT INTO labtest_item_report VALUES (:i, :p, :v, 'doc-a', 'REP-A', 'T-A', '血钾', '2.4', 'PL', '2026-06-01 08:00:00')"),
                {"i": inst, "p": pat, "v": vis},
            )
            conn.execute(
                sa_text("INSERT INTO labtest_item_report VALUES (:i, :p, :v, 'doc-b', 'REP-B', 'T-B', '血钙', '1.4', 'PL', '2026-06-01 09:00:00')"),
                {"i": inst, "p": pat, "v": vis},
            )
            conn.execute(
                sa_text("INSERT INTO crisis_value_record VALUES (:i, :p, :v, 'cv-a', 'REP-A', 'T-A', '危急值记录', '2026-06-01 09:00:00', '补钾处理')"),
                {"i": inst, "p": pat, "v": vis},
            )
            conn.execute(
                sa_text("INSERT INTO crisis_value_record VALUES (:i, :p, :v, 'cv-b', 'REP-B', 'T-B', '危急值记录', '2026-06-01 10:00:00', '补钙处理')"),
                {"i": inst, "p": pat, "v": vis},
            )

        from sqlalchemy import inspect as sa_inspect
        from app.services.bundles import assembly as bundle_assembly

        inspector = sa_inspect(engine)
        table_columns = {
            t: (tuple(c["name"] for c in inspector.get_columns(t)) if inspector.has_table(t) else ())
            for t in (
                "labtest_master",
                "labtest_item_report",
                "crisis_value_record",
                "daily_course_record",
                "senior_course_record",
                "inpat_registration",
                "discharge_record",
            )
        }
        monkeypatch.setattr(bundle_assembly, "_source_engine", lambda _schema: engine)
        monkeypatch.setattr(bundle_assembly, "_get_table_columns", lambda _s, t: list(table_columns.get(t, ())))
        monkeypatch.setattr(bundle_assembly, "_default_source_schema", lambda: "main")
        monkeypatch.setattr(bundle_assembly, "_qualified_table", lambda _s, t: bundle_assembly._quote_ident(t))
        monkeypatch.setattr(reader, "_case_source_schema", lambda **_kw: "main")
        monkeypatch.setattr(snapshot_ctx, "source_binding", lambda _identity: "synthetic-capture-binding")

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
            with snapshot_ctx.recording(state):
                for key in reader.capture_source_catalog()["snapshot_source_keys"]:
                    try:
                        reader.read_luxian_0609_snapshot_source_rows(source_key=key, **args)
                    except (
                        reader.SourceEvidenceUnavailable,
                        reader.SourceEvidenceQueryError,
                        reader.SourceEvidenceTruncated,
                    ):
                        pass

        frozen_state = {k: v for k, v in state.items() if k not in {"engine", "connection"}}
        with snapshot_ctx.activate(frozen_state):
            session = build_luxian_0609_evidence_read_session(
                selected_rule_ids=(CV_RULE,),
                institute_id=inst,
                patient_id=pat,
                visit_id=vis,
                source_schema="main",
                created_at="2026-06-05T12:00:00+08:00",
                evaluation_as_of_date="2026-06-05",
                evaluation_horizon_policy="frozen_task_date",
            )
            exec_res = await execute_luxian_0609_native_extended_document_rules(
                rule_ids=(CV_RULE,),
                decision_rule_ids=(CV_RULE,),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                llm_client=_ForbiddenLlmClient(),
            )
            reduced = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=exec_res.decisions,
                expected_rule_ids=(CV_RULE,),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )[0]
        assert (reduced.final_state.value, reduced.reason_code) == (
            "compliant",
            "requirement_within_threshold",
        )
        assert "report_id" in reader._NATIVE_SOURCE_FIELDS["crisis_value_record"]
        assert "test_id" in reader._NATIVE_SOURCE_FIELDS["crisis_value_record"]
    finally:
        engine.dispose()
