"""L3-FINAL 第三层单一裁决与发布边界永久合成回归。

覆盖范围：
1. 三处旧复制病历批保护已确认删除，无残留消费者；
2. LX0609-12-01-01 不适用与证据不足（data_gap）及确证复制分界；
3. LX0609-01-02-01 展示事实损坏 -> 技术交付失败（不输出无依据指控，保留原始状态/首因/脱敏证据）；
4. LX0609-06-01-03 仅见无关彩超报告不吞掉 MRI 医嘱（终裁 -> 保存 -> 双角色读回）；
5. LX0609-06-04-01 早晚处置与混合事件（未确认晚处置不报医生确定缺陷；混合事件医生仅见已确证超时、管理员见待核）；
6. 原六条代表规则端到端（单次绑定、单次发布边界合同校验、实时旁路不二次绑定、落盘/双角色读回不重判临床结论）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any
from unittest.mock import patch

import pytest

from app.database import clinical_connection as clinical
from app.services import (
    automatic_material_scope as auto_scope,
    case_material_snapshot as snapshot_ctx,
    fast_screen_qc,
    luxian_0609_result_aggregator as aggregator,
    qc_rule_orchestrator,
    sichuan_workspace_batch_worker,
)
from app.services.custom_qc_workspace_service import (
    _safe_failed_task_diagnostic,
    project_customer_safe_result_item,
)
from app.services.qc_workspace.execution_failure import (
    _build_luxian_execution_failure_record,
    _is_luxian_execution_failure,
)
from app.services.luxian_0609 import canonical_result_finalizer as finalizer
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    SourceEvidenceUnavailable,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document.critical_value_disposition_extraction import (
    SCHEMA_VERSION as CV_EXTRACTION_SCHEMA_VERSION,
)
from app.services.luxian_0609.live_results import live_result_scope
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609_result_schema import CANONICAL_RESULT_DELIVERY_MODE
from app.services.material_review import material_review
from app.services.qc_workspace.canonical_result_store import envelope_item_from_rule_result
from app.services.qc_workspace.result_role_projection import project_saved_result
from app.services.sichuan_qc_service import SichuanQCService
from tests.unit import test_material_release_52_end_to_end as m52
from tests.unit.test_lx0609_evidence_first_060401 import (
    _ScriptedFakeLlmClient,
    _fake_generate_response,
)
from tests.unit.test_luxian_0609_task_plan_freeze_probe import _NoModel

_HMAC_KEY = "l3-final-synthetic-hmac-key"
_CASE_ID = {
    "institute_id": "SYNTH-INST",
    "patient_id": "SYNTH-PAT",
    "visit_id": "SYNTH-VISIT",
}


class _NoCallLlm:
    async def generate(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("合成回归禁止调用真实模型")


def _unknown_scope(*, status: str, row_count: int) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": row_count,
        "publication": "receipt_unverified",
    }


def _build_session(
    *,
    rule_ids: tuple[str, ...],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    unavailable_sources: frozenset[str] = frozenset(),
    created_at: str = "2026-11-10T12:00:00+08:00",
    evaluation_as_of_date: str = "2026-11-10",
):
    """按生产 cdm-auto-v1 协议构造隔离证据会话。"""
    scopes: dict[str, dict[str, Any]] = {}
    for key in set(rows_by_source) | set(unavailable_sources):
        if key in unavailable_sources:
            scopes[key] = _unknown_scope(status="table_missing", row_count=0)
        else:
            rows = rows_by_source.get(key, ())
            scopes[key] = _unknown_scope(
                status="available" if rows else "empty_unconfirmed",
                row_count=len(rows),
            )

    def _read_rows(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        if key in unavailable_sources:
            raise SourceEvidenceUnavailable(f"{key} table_missing")
        rows = tuple(dict(item) for item in rows_by_source.get(key, ()))
        scope = scopes.get(key) or _unknown_scope(
            status="available" if rows else "empty_unconfirmed",
            row_count=len(rows),
        )
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=scope,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id=_CASE_ID["institute_id"],
        patient_id=_CASE_ID["patient_id"],
        visit_id=_CASE_ID["visit_id"],
        source_schema="cdm",
        created_at=created_at,
        evaluation_as_of_date=evaluation_as_of_date,
        evaluation_horizon_policy="frozen_task_date",
        row_reader=_read_rows,
    )
    return session, {"automatic_material": {"protocol": auto_scope.PROTOCOL, "sources": scopes}}


def _save_and_readback_dual_roles(
    published: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """沿真实安全投影与双角色投影验证终裁后不重判临床结论。"""
    with_case = {**published, **_CASE_ID}
    status = str(published.get("status") or "").strip().lower()
    if status not in {"technical_error", "uncertain"}:
        saved_envelope = envelope_item_from_rule_result(with_case)
        safe_item = project_customer_safe_result_item(
            {**saved_envelope, **_CASE_ID}, hmac_key=_HMAC_KEY
        )
    else:
        safe_item = project_customer_safe_result_item(with_case, hmac_key=_HMAC_KEY)
    admin_items = project_saved_result({"items": [deepcopy(safe_item)]}, restricted=False)["items"]
    doctor_items = project_saved_result({"items": [deepcopy(safe_item)]}, restricted=True)["items"]
    return safe_item, admin_items, doctor_items


@pytest.mark.unit
def test_legacy_copy_record_batch_guards_removed() -> None:
    """三处旧复制病历批保护已清理，避免在主链或历史读回外私自篡改 LX0609-12-01-01。"""
    assert not hasattr(sichuan_workspace_batch_worker, "_guard_luxian_copy_result_for_batch")
    assert not hasattr(sichuan_workspace_batch_worker, "_has_meaningful_first_course_text_for_batch")
    assert not hasattr(qc_rule_orchestrator, "_luxian_0609_copy_guard_result")
    assert not hasattr(qc_rule_orchestrator, "_has_meaningful_first_course_text")
    assert not hasattr(fast_screen_qc, "_build_lx0609_copy_guard_item")
    assert not hasattr(fast_screen_qc, "_evidence_payload_has_first_course_content")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_12_01_01_not_applicable_vs_data_gap_and_copy_boundary() -> None:
    """LX0609-12-01-01：缺首次病程为 data_gap（非不适用/非违规），完全复制为 non_compliant，无证明 not_applicable 被护栏拦截。"""
    rule_id = "LX0609-12-01-01"
    wrapper = [{"rule_id": rule_id, "name": "不合理复制病历"}]
    adm_row = {
        "document_id": "ADM-1",
        "record_id": "ADM-1",
        "record_time": "2026-11-01 09:00:00",
        "submit_datetime": "2026-11-01 09:10:00",
        "history_of_present_illness": (
            "患者因反复右上腹痛3天入院，伴恶心呕吐，无畏寒发热，院外查腹部超声提示胆囊结石伴急性胆囊炎，今日来诊收住。"
        ),
    }

    # 场景 A：仅见入院记录、首次病程 0 行（empty_unconfirmed）-> 必须为 data_gap，不能误判 not_applicable 或 non_compliant
    session_gap, snap_state_gap = _build_session(
        rule_ids=(rule_id,),
        rows_by_source={"admission_record": (adm_row,), "first_course_record": ()},
    )
    with snapshot_ctx.activate(snap_state_gap), material_review():
        exec_gap = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            wrapper_rules=wrapper,
            evidence_payload={},
            evidence_snapshot=session_gap.snapshot,
            evidence_materials=session_gap.materials,
            llm_client=_NoCallLlm(),
        )
        reduced_gap = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_gap.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session_gap.snapshot,
            evidence_materials=session_gap.materials,
        )
        published_gap = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=wrapper,
            execution_results=[],
            reduced_decisions=reduced_gap,
            customer_display_facts=exec_gap.customer_display_facts,
            audit_context={
                "evidence_snapshot": session_gap.snapshot,
                "evidence_materials": session_gap.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]
    assert reduced_gap[0].final_state.value == "data_gap"
    assert published_gap["status"] == "data_gap"
    assert published_gap["is_compliant"] is None
    assert "copy_rule_priority_guard" not in (published_gap.get("metadata") or {})
    safe_gap, admin_gap, doctor_gap = _save_and_readback_dual_roles(published_gap)
    assert safe_gap["status"] == "data_gap"
    assert len(admin_gap) == 1 and admin_gap[0]["status"] == "data_gap"
    assert doctor_gap == []

    # 场景 B：首次病程病例特点与入院现病史完全逐字复制 -> non_compliant，双角色可见确定缺陷
    fc_copy = {
        "document_id": "FC-COPY-1",
        "record_id": "FC-COPY-1",
        "record_time": "2026-11-01 11:00:00",
        "submit_datetime": "2026-11-01 11:05:00",
        "case_characteristic": adm_row["history_of_present_illness"],
    }
    session_copy, snap_state_copy = _build_session(
        rule_ids=(rule_id,),
        rows_by_source={"admission_record": (adm_row,), "first_course_record": (fc_copy,)},
    )
    with snapshot_ctx.activate(snap_state_copy), material_review():
        exec_copy = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            wrapper_rules=wrapper,
            evidence_payload={},
            evidence_snapshot=session_copy.snapshot,
            evidence_materials=session_copy.materials,
            llm_client=_NoCallLlm(),
        )
        reduced_copy = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_copy.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session_copy.snapshot,
            evidence_materials=session_copy.materials,
        )
        published_copy = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=wrapper,
            execution_results=[],
            reduced_decisions=reduced_copy,
            customer_display_facts=exec_copy.customer_display_facts,
            audit_context={
                "evidence_snapshot": session_copy.snapshot,
                "evidence_materials": session_copy.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]
    assert reduced_copy[0].final_state.value == "non_compliant"
    assert published_copy["status"] == "non_compliant"
    assert published_copy["is_compliant"] is False
    safe_copy, admin_copy, doctor_copy = _save_and_readback_dual_roles(published_copy)
    assert safe_copy["status"] == "non_compliant"
    assert len(admin_copy) == 1 and admin_copy[0]["status"] == "non_compliant"
    assert len(doctor_copy) == 1 and doctor_copy[0]["status"] == "non_compliant"
    assert "完全相同" in doctor_copy[0]["conclusion"]

    # 场景 C：来源为空但规则声称 not_applicable（无正向互斥证明）-> 统一护栏降级为 data_gap/source_empty，禁止放行不适用
    fc_obs = next(
        obs for obs in session_gap.snapshot.observations if obs.source_key == "first_course_record"
    )
    na_decision = RuleDecision(
        rule_id=rule_id,
        snapshot_hash=session_gap.snapshot.snapshot_hash,
        applicability=ApplicabilityState.NOT_APPLICABLE,
        evidence_state=EvidenceState.SUFFICIENT,
        qc_direction=QcDirection.UNKNOWN,
        reason_code="trigger_absent_complete",
        fact_refs=(fc_obs.snapshot_ref.removeprefix("sha256:"),),
        evaluator_version="course-quality-native-v1",
        confidence=None,
    )
    with snapshot_ctx.activate(snap_state_gap), material_review():
        reduced_na = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(na_decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session_gap.snapshot,
            evidence_materials=session_gap.materials,
        )[0]
    assert reduced_na.final_state.value == "data_gap"
    assert reduced_na.reason_code == "source_empty"


@pytest.mark.unit
def test_01_02_01_corrupted_display_facts_becomes_technical_delivery_failure_preserving_diagnostics() -> None:
    """LX0609-01-02-01 展示事实损坏时转技术交付失败：不输出无依据指控，保留原始状态、首因与脱敏证据摘要。"""
    rule_id = "LX0609-01-02-01"
    adm_row = {
        "document_id": "ADM-SECRET-01",
        "record_id": "ADM-SECRET-01",
        "admission_datetime": "2026-11-01 08:00:00",
        "record_time": "2026-11-01 09:00:00",
    }
    fc_row = {
        "document_id": "FC-SECRET-01",
        "record_id": "FC-SECRET-01",
        "submit_datetime": "2026-11-01 18:30:00",
        "record_time": "2026-11-01 18:30:00",
        "case_characteristic": "合成首次病程正文内容用于验证超时但展示字段损坏的场景。",
    }
    session, snap_state = _build_session(
        rule_ids=(rule_id,),
        rows_by_source={"admission_record": (adm_row,), "first_course_record": (fc_row,)},
    )
    doc_refs = tuple(
        ref
        for key in ("admission_record", "first_course_record")
        for ref, _ in session.materials.document_rows(key, snapshot=session.snapshot)
    )
    raw_decision = RuleDecision(
        rule_id=rule_id,
        snapshot_hash=session.snapshot.snapshot_hash,
        applicability=ApplicabilityState.APPLICABLE,
        evidence_state=EvidenceState.SUFFICIENT,
        qc_direction=QcDirection.DEFECT,
        reason_code="threshold_exceeded",
        fact_refs=doc_refs,
        positive_document_refs=doc_refs,
        evaluator_version="basic-timeliness-native-v1",
        confidence=1.0,
    )
    corrupted_facts = {
        "verification_kind": "corrupted_unknown_kind",
        "private_text": "PRIVATE-RAW-TEXT-NEVER-LEAK",
    }
    with snapshot_ctx.activate(snap_state), material_review():
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(raw_decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        assert reduced[0].final_state.value == "non_compliant"
        assert reduced[0].reason_code == "threshold_exceeded"

        published = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=[{"rule_id": rule_id, "name": "入院8小时首次病程"}],
            execution_results=[],
            reduced_decisions=reduced,
            customer_display_facts=((rule_id, corrupted_facts),),
            audit_context={
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]

    # 1. 终裁发布边界区分技术交付失败与临床结论，不得交付无依据指控
    assert published["status"] == "technical_error"
    assert published["result_status"] == "technical_error"
    assert published["is_compliant"] is None
    assert published["reason_code"] == finalizer.CUSTOMER_RESULT_CONTRACT_VIOLATION
    for forbidden_key in (
        "customer_display_facts",
        "customer_evidence",
        "findings",
        "customer_conclusion",
        "customer_suggestion",
    ):
        assert forbidden_key not in published
    assert "PRIVATE-RAW-TEXT-NEVER-LEAK" not in repr(published)
    assert "ADM-SECRET-01" not in repr(published)
    assert "FC-SECRET-01" not in repr(published)

    # 2. 原始状态、首因与脱敏证据结构摘要完整保留供诊断
    diag = (published.get("metadata") or {}).get("delivery_contract_diagnostics")
    assert isinstance(diag, dict)
    assert diag["failure_kind"] == "display_facts_contract_violation"
    assert diag["original_status"] == "non_compliant"
    assert diag["original_reason_code"] == "threshold_exceeded"
    assert diag["original_fact_ref_count"] == len(doc_refs)
    assert diag["original_evidence_count"] >= 1
    assert isinstance(diag["original_evidence"], list)

    # 3. 经真实第四层失败分流与双角色读回：技术交付失败进入 failed_rules（不进入医生问题列表），管理员可见技术失败码
    metadata = dict(published.get("metadata") or {})
    assert _is_luxian_execution_failure(
        raw_status=published["status"], eval_item=published, metadata=metadata
    )
    failure_record = _build_luxian_execution_failure_record(
        rule_job_id="job-synth-1",
        rule_id=rule_id,
        rule_code=rule_id,
        rule_name=published["rule_name"],
        record_id=_CASE_ID["visit_id"],
        record_key="rec-key-1",
        institute_id=_CASE_ID["institute_id"],
        patient_id=_CASE_ID["patient_id"],
        visit_id=_CASE_ID["visit_id"],
        raw_status=published["status"],
        eval_item=published,
        metadata=metadata,
    )
    safe_failure = _safe_failed_task_diagnostic(failure_record)
    saved_payload = {"items": [], "failed_rules": [safe_failure]}
    admin_view = project_saved_result(deepcopy(saved_payload), restricted=False, single_record=True)
    doctor_view = project_saved_result(deepcopy(saved_payload), restricted=True, single_record=True)
    assert doctor_view["items"] == []
    assert doctor_view["failed_rules"] == []
    assert admin_view["items"] == []
    assert len(admin_view["failed_rules"]) == 1
    assert admin_view["failed_rules"][0]["reason_code"] == finalizer.CUSTOMER_RESULT_CONTRACT_VIOLATION


@pytest.mark.unit
@pytest.mark.asyncio
async def test_06_01_03_unrelated_ultrasound_does_not_swallow_mri_order() -> None:
    """LX0609-06-01-03：腰椎 MRI 医嘱 + 仅无关肌骨彩超报告（缺 exam_master）-> MRI 保留为待核，医生不报确定问题。"""
    rule_id = "LX0609-06-01-03"
    wrapper = [{"rule_id": rule_id, "rule_code": rule_id, "name": "CT/MRI检查报告完整性"}]
    order_row = {
        "order_id": "ORD-MRI-1",
        "order_name": "腰椎MRI平扫",
        "order_status": "执行",
        "start_datetime": "2026-11-02 10:00:00",
    }
    us_report_row = {
        "report_id": "REP-US-1",
        "exam_id": "EX-US-1",
        "item_name": "肌骨彩超",
        "report_status": "已审核",
        "report_datetime": "2026-11-02 14:00:00",
        "exam_finding": "右膝关节肌骨超声未见明显积液。",
        "exam_diagnosis": "肌骨超声未见明显异常",
    }
    session, snap_state = _build_session(
        rule_ids=(rule_id,),
        rows_by_source={
            "inpat_nondrug_order.exam_lab_order": (order_row,),
            "exam_item_report": (us_report_row,),
        },
        unavailable_sources=frozenset({"exam_master"}),
    )
    with snapshot_ctx.activate(snap_state), material_review():
        exec_res = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            wrapper_rules=wrapper,
            evidence_payload={},
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=_NoCallLlm(),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        published = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=wrapper,
            execution_results=list(exec_res.results),
            reduced_decisions=reduced,
            customer_display_facts=exec_res.customer_display_facts,
            audit_context={
                "visit_id": _CASE_ID["visit_id"],
                "model_name": "",
                "evidence_snapshot": session.snapshot,
                "evidence_materials": session.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]

    assert reduced[0].final_state.value == "data_gap"
    assert published["status"] == "data_gap"
    assert "腰椎MRI平扫" in str(published.get("findings") or "")
    safe_item, admin_items, doctor_items = _save_and_readback_dual_roles(published)
    assert safe_item["status"] == "data_gap"
    assert len(admin_items) == 1 and admin_items[0]["status"] == "data_gap"
    assert "腰椎MRI平扫" in str(admin_items[0].get("conclusion") or admin_items[0].get("findings") or "")
    assert doctor_items == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_06_04_01_late_only_vs_mixed_events_end_to_end() -> None:
    """LX0609-06-04-01：早晚处置合规、仅见未确认晚处置待核、混合事件双角色隔离（医生仅见已确认超时、管理员可见待核）。"""
    rule_id = "LX0609-06-04-01"
    wrapper = [{"rule_id": rule_id, "name": "危急值报告6小时内处理"}]

    def _cv_reply(*docs: tuple[str, list[dict[str, Any]]]) -> dict[str, Any]:
        return _fake_generate_response(
            json.dumps(
                {
                    "schema_version": CV_EXTRACTION_SCHEMA_VERSION,
                    "documents": [{"document_ref": ref, "events": events} for ref, events in docs],
                },
                ensure_ascii=False,
            )
        )

    # 场景 A：同事件既有 12:00 及时处置又有 18:00 后续处置 -> compliant（以首次 12:00 计，医生不报违规）
    early_quote = "12:00已予血钾危急值补钾处置。"
    late_subsequent_quote = "18:00复查血钾并再次记录。"
    session_early_late, snap_early_late = _build_session(
        rule_ids=(rule_id,),
        rows_by_source={
            "labtest_master": ({"test_id": "T-K-EL", "labtest_subject": "电解质"},),
            "labtest_item_report": (
                {
                    "document_id": "LAB-K-EL",
                    "test_id": "T-K-EL",
                    "item_name": "血钾",
                    "result": "2.6",
                    "abnormal_indicator": "PL",
                    "report_time": "2026-11-03 10:00:00",
                },
            ),
            "crisis_value_record": (
                {
                    "document_id": "CV-EL",
                    "test_id": "T-K-EL",
                    "record_time": "2026-11-03 18:00:00",
                    "record_content": f"{early_quote}{late_subsequent_quote}",
                },
            ),
            "daily_course_record": (),
            "senior_course_record": (),
        },
    )
    client_el = _ScriptedFakeLlmClient(
        [
            _cv_reply(
                (
                    "cv1",
                    [
                        {
                            "execution_state": "performed",
                            "first_disposition_state": "unknown",
                            "quote": early_quote,
                            "disposition_time_quote": "12:00",
                            "first_basis_quote": None,
                        },
                        {
                            "execution_state": "performed",
                            "first_disposition_state": "not_first",
                            "quote": late_subsequent_quote,
                            "disposition_time_quote": "18:00",
                            "first_basis_quote": None,
                        },
                    ],
                )
            )
        ],
        model="l3-060401-early-late",
    )
    with snapshot_ctx.activate(snap_early_late), material_review():
        exec_el = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            evidence_snapshot=session_early_late.snapshot,
            evidence_materials=session_early_late.materials,
            llm_client=client_el,
        )
        reduced_el = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_el.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session_early_late.snapshot,
            evidence_materials=session_early_late.materials,
        )
        published_el = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=wrapper,
            execution_results=[],
            reduced_decisions=reduced_el,
            customer_display_facts=exec_el.customer_display_facts,
            audit_context={
                "evidence_snapshot": session_early_late.snapshot,
                "evidence_materials": session_early_late.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]
    assert reduced_el[0].final_state.value == "compliant"
    assert published_el["status"] == "compliant"
    _, admin_el, doctor_el = _save_and_readback_dual_roles(published_el)
    assert len(admin_el) == 1 and admin_el[0]["status"] == "compliant"
    assert doctor_el == []

    # 场景 B：10:00 危急值，仅见 18:00 处置记录但未确认其为首次有效处置 -> data_gap，医生端不报超时
    late_only_quote = "18:00复查血钾并予降钾处理。"
    session_late, snap_state_late = _build_session(
        rule_ids=(rule_id,),
        rows_by_source={
            "labtest_master": ({"test_id": "T-K-1", "labtest_subject": "电解质"},),
            "labtest_item_report": (
                {
                    "document_id": "LAB-K-1",
                    "test_id": "T-K-1",
                    "item_name": "血清钾",
                    "result": "6.8",
                    "abnormal_indicator": "PH",
                    "report_time": "2026-11-03 10:00:00",
                },
            ),
            "crisis_value_record": (
                {
                    "document_id": "CV-1",
                    "test_id": "T-K-1",
                    "record_time": "2026-11-03 18:00:00",
                    "record_content": late_only_quote,
                },
            ),
            "daily_course_record": (),
            "senior_course_record": (),
        },
    )
    client_late = _ScriptedFakeLlmClient(
        [
            _cv_reply(
                (
                    "cv1",
                    [
                        {
                            "execution_state": "performed",
                            "first_disposition_state": "unknown",
                            "quote": late_only_quote,
                            "disposition_time_quote": "18:00",
                            "first_basis_quote": None,
                        }
                    ],
                )
            )
        ],
        model="l3-060401-late-only",
    )
    with snapshot_ctx.activate(snap_state_late), material_review():
        exec_late = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            evidence_snapshot=session_late.snapshot,
            evidence_materials=session_late.materials,
            llm_client=client_late,
        )
        reduced_late = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_late.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session_late.snapshot,
            evidence_materials=session_late.materials,
        )
        published_late = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=wrapper,
            execution_results=[],
            reduced_decisions=reduced_late,
            customer_display_facts=exec_late.customer_display_facts,
            audit_context={
                "evidence_snapshot": session_late.snapshot,
                "evidence_materials": session_late.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]
    assert reduced_late[0].final_state.value == "data_gap"
    assert published_late["status"] == "data_gap"
    _, admin_late, doctor_late = _save_and_readback_dual_roles(published_late)
    assert len(admin_late) == 1 and admin_late[0]["status"] == "data_gap"
    assert doctor_late == []

    # 场景 C：同一病例混合事件（血钾明确首次有效处置超时8小时 + 血钠仅见未确认处置）
    k_overdue_quote = "18:00首次有效处置，已予降钾治疗。"
    na_pending_quote = "19:00复查电解质并补钠观察。"
    session_mixed, snap_state_mixed = _build_session(
        rule_ids=(rule_id,),
        rows_by_source={
            "labtest_master": (
                {"test_id": "T-K-2", "labtest_subject": "电解质"},
                {"test_id": "T-NA-2", "labtest_subject": "电解质"},
            ),
            "labtest_item_report": (
                {
                    "document_id": "LAB-K-2",
                    "test_id": "T-K-2",
                    "item_name": "血清钾",
                    "result": "6.9",
                    "abnormal_indicator": "PH",
                    "report_time": "2026-11-04 10:00:00",
                },
                {
                    "document_id": "LAB-NA-2",
                    "test_id": "T-NA-2",
                    "item_name": "血清钠",
                    "result": "118",
                    "abnormal_indicator": "PL",
                    "report_time": "2026-11-04 11:00:00",
                },
            ),
            "crisis_value_record": (
                {
                    "document_id": "CV-K-2",
                    "test_id": "T-K-2",
                    "record_time": "2026-11-04 18:00:00",
                    "record_content": k_overdue_quote,
                },
                {
                    "document_id": "CV-NA-2",
                    "test_id": "T-NA-2",
                    "record_time": "2026-11-04 19:00:00",
                    "record_content": na_pending_quote,
                },
            ),
            "daily_course_record": (),
            "senior_course_record": (),
        },
    )
    client_mixed = _ScriptedFakeLlmClient(
        [
            _cv_reply(
                (
                    "cv1",
                    [
                        {
                            "execution_state": "performed",
                            "first_disposition_state": "confirmed",
                            "quote": k_overdue_quote,
                            "disposition_time_quote": "18:00",
                            "first_basis_quote": "首次",
                        }
                    ],
                ),
                (
                    "cv2",
                    [
                        {
                            "execution_state": "performed",
                            "first_disposition_state": "unknown",
                            "quote": na_pending_quote,
                            "disposition_time_quote": "19:00",
                            "first_basis_quote": None,
                        }
                    ],
                ),
            )
        ],
        model="l3-060401-mixed",
    )
    with snapshot_ctx.activate(snap_state_mixed), material_review():
        exec_mixed = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rule_id,),
            decision_rule_ids=(rule_id,),
            evidence_snapshot=session_mixed.snapshot,
            evidence_materials=session_mixed.materials,
            llm_client=client_mixed,
        )
        reduced_mixed = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_mixed.decisions,
            expected_rule_ids=(rule_id,),
            snapshot=session_mixed.snapshot,
            evidence_materials=session_mixed.materials,
        )
        published_mixed = aggregator.aggregate_luxian_0609_results(
            wrapper_rules=wrapper,
            execution_results=[],
            reduced_decisions=reduced_mixed,
            customer_display_facts=exec_mixed.customer_display_facts,
            audit_context={
                "evidence_snapshot": session_mixed.snapshot,
                "evidence_materials": session_mixed.materials,
            },
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        )[0]
    assert reduced_mixed[0].final_state.value == "non_compliant"
    assert published_mixed["status"] == "non_compliant"
    _, admin_mixed, doctor_mixed = _save_and_readback_dual_roles(published_mixed)
    assert len(admin_mixed) == 1 and admin_mixed[0]["status"] == "non_compliant"
    assert len(doctor_mixed) == 1 and doctor_mixed[0]["status"] == "non_compliant"
    assert "血清钾" in doctor_mixed[0]["conclusion"]
    assert "血清钠" not in doctor_mixed[0]["conclusion"]
    assert "血清钠" in admin_mixed[0]["conclusion"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_six_representative_rules_single_binding_and_single_publish_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原六条代表规则端到端：实时旁路不二次绑定、统一来源护栏每条只过一次、发布边界不二次验合同、双角色读回不重判。"""
    probe_rules = [
        "LX0609-01-02-01",
        "LX0609-06-01-03",
        "LX0609-06-04-01",
        "LX0609-05-01-04",
        "LX0609-08-01-05",
        "LX0609-12-01-01",
    ]
    svc = object.__new__(SichuanQCService)
    svc.client = svc.adjudicator_client = _NoModel()
    svc.client.max_parallel_records = 1
    svc._active_sc_rules_cache = None

    source_cfg = {
        "id": "independent_cdm",
        "url": "postgresql://reader@synthetic.invalid/db",
        "binding": clinical.build_source_binding("synthetic.invalid", None, "db", "reader"),
    }

    guard_calls_by_rule: dict[str, int] = {}
    enforce_calls = 0
    orig_guard = auto_scope.guard_bound_rule_decision
    orig_enforce = aggregator.enforce_luxian_0609_customer_result_contract

    def count_guard(decision, *args, **kwargs):
        rid = getattr(decision, "rule_id", "")
        guard_calls_by_rule[rid] = guard_calls_by_rule.get(rid, 0) + 1
        return orig_guard(decision, *args, **kwargs)

    def count_enforce(*args, **kwargs):
        nonlocal enforce_calls
        enforce_calls += 1
        return orig_enforce(*args, **kwargs)

    live_events: list[tuple[str, int]] = []
    with (
        clinical.selected(source_cfg),
        patch.object(auto_scope, "guard_bound_rule_decision", side_effect=count_guard),
        patch.object(aggregator, "enforce_luxian_0609_customer_result_contract", side_effect=count_enforce),
    ):
        frozen = m52._capture(monkeypatch, "08:00:00")
        bundle = {
            "institute_id": m52.IDENTITY[0],
            "patient_id": m52.IDENTITY[1],
            "visit_id": m52.IDENTITY[2],
            "record_id": m52.IDENTITY[2],
            "scene": "final",
            "documents": [],
        }
        with snapshot_ctx.activate(frozen):
            with live_result_scope(lambda key, rows: live_events.append((key, len(rows)))):
                ev = await svc.evaluate_running_final_bundle_input(
                    bundle=bundle,
                    rule_ids=probe_rules,
                    rule_set_key="luxian_0609_qc_v1",
                )

    # 1. 即使开启 live_result_scope 实时旁路，每条规则也仅经过一次统一来源护栏绑定
    assert len(live_events) >= 1
    assert set(guard_calls_by_rule) == set(probe_rules)
    assert all(count == 1 for count in guard_calls_by_rule.values()), guard_calls_by_rule
    # 2. 聚合器不再对默认定稿结果二次调用 enforce_luxian_0609_customer_result_contract
    assert enforce_calls == 0

    # 3. 逐条核对终裁 -> 保存 -> 双角色读回，确认无重判临床状态
    results_by_id = {str(item.get("rule_id")): item for item in ev.get("evaluation_results") or []}
    assert set(results_by_id) == set(probe_rules)
    for rid in probe_rules:
        published = results_by_id[rid]
        safe_item, admin_items, doctor_items = _save_and_readback_dual_roles(published)
        assert safe_item["status"] == published["status"]
        assert len(admin_items) == 1
        assert admin_items[0]["status"] == published["status"]
        if published["status"] == "non_compliant":
            assert len(doctor_items) == 1 and doctor_items[0]["status"] == "non_compliant"
        else:
            assert doctor_items == []
