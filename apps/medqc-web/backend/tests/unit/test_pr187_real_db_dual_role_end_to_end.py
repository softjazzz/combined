"""PR #187 四层减法重构端到端验证：真实规则引擎 -> CanonicalResultStore / complete_batch_job -> 隔离 SQLite -> 4 角色 API 读回。"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.routers import qc_sichuan
from app.services import custom_qc_workspace_service as workspace_mod
from app.services.case_identity import CaseRef
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    SourceEvidenceQueryError,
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
from app.services.luxian_0609_result_schema import CUSTOMER_SCHEMA_VERSION
from app.services.qc_workspace import batch_record_identity
from app.services.qc_workspace.canonical_result_store import (
    CanonicalResultStore,
    RECORD_RESULT_ENVELOPE_SCHEMA,
    envelope_item_from_rule_result,
    keyed_ref,
)
from app.services.qc_workspace.execution_failure import _build_luxian_execution_failure_record

SYNTHETIC_KEY = "pr187-real-db-e2e-hmac-key"
RULE_060401 = "LX0609-06-04-01"
RULE_060103 = "LX0609-06-01-03"


def _build_isolated_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path, db_name: str):
    engine = create_engine(f"sqlite:///{tmp_path / db_name}")
    metadata = sa.MetaData()
    batch_table = workspace_mod._batch_jobs_table(readonly=True).to_metadata(metadata, schema=None)
    envelope_table = workspace_mod._record_result_envelopes_table().to_metadata(
        metadata, schema=None
    )
    service = workspace_mod.CustomQCWorkspaceService.__new__(workspace_mod.CustomQCWorkspaceService)
    metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    service._batch_job_table = batch_table
    service._record_result_envelope_table = envelope_table
    service.collect_records = lambda **kwargs: [
        {**row, "mr_no": f"MR-{row['visit_id']}", "department": "综合试点科"}
        for row in kwargs.get("record_refs") or []
    ]
    monkeypatch.setattr(workspace_mod, "_session", SessionLocal)
    monkeypatch.setattr(workspace_mod, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(qc_sichuan, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(batch_record_identity, "customer_safe_projection_key", lambda: SYNTHETIC_KEY)
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: service)
    monkeypatch.setattr(qc_sichuan, "_batch_job_owner_filter", lambda _u: None)
    monkeypatch.setattr(
        qc_sichuan,
        "_resolve_shared_sample_pool_latest_job",
        lambda **kwargs: service.get_batch_job(job_id=kwargs["job_id"]),
    )
    return engine, SessionLocal, service, batch_table, envelope_table


async def _run_real_060401_case(ref: CaseRef, sources: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(RULE_060401,),
        institute_id=ref.institute_id,
        patient_id=ref.patient_id,
        visit_id=ref.visit_id,
        source_schema="cdm",
        created_at="2026-06-10T12:00:00Z",
        evaluation_as_of_date="2026-06-10",
        evaluation_horizon_policy="frozen_task_date",
        row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
            source_key=source_key,
            rows=tuple(dict(row) for row in sources.get(source_key, ())),
            truncated=False,
            limit_rows=200,
        ),
    )
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=(RULE_060401,),
        decision_rule_ids=(RULE_060401,),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=None,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=(RULE_060401,),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    canonical = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": RULE_060401}],
        execution_results=[],
        reduced_decisions=reduced,
        delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        customer_display_facts=execution.customer_display_facts,
        audit_context={
            "evidence_snapshot": session.snapshot,
            "evidence_materials": session.materials,
        },
    )
    return {
        **canonical[0],
        **ref.as_dict(),
        "record_id": ref.visit_id,
    }


async def _run_real_060103_master_error_case(ref: CaseRef) -> dict[str, Any]:
    sources = {
        "exam_item_report": [
            {
                "document_id": "RPT-E2E-CT",
                "exam_id": "EX-E2E-CT",
                "exam_name": "胸部CT平扫",
                "report_time": "2026-06-03 10:15:00",
                "exam_findings": "右肺下叶微小结节，建议定期随访。",
            }
        ],
    }

    def _reader(*, source_key: str, **_kw):
        if source_key == "exam_master":
            raise SourceEvidenceQueryError("exam_master simulated query failure")
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=tuple(dict(r) for r in sources.get(source_key, ())),
            truncated=False,
            limit_rows=200,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(RULE_060103,),
        institute_id=ref.institute_id,
        patient_id=ref.patient_id,
        visit_id=ref.visit_id,
        source_schema="cdm",
        created_at="2026-06-10T12:00:00Z",
        evaluation_as_of_date="2026-06-10",
        evaluation_horizon_policy="frozen_task_date",
        row_reader=_reader,
    )
    execution = await execute_luxian_0609_native_exam_lab_rules(
        rule_ids=(RULE_060103,),
        decision_rule_ids=(RULE_060103,),
        wrapper_rules=[{"rule_id": RULE_060103, "rule_code": RULE_060103, "name": RULE_060103}],
        evidence_payload={},
        llm_client=None,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=(RULE_060103,),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    canonical = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": RULE_060103}],
        execution_results=[],
        reduced_decisions=reduced,
        delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        customer_display_facts=execution.customer_display_facts,
        audit_context={
            "evidence_snapshot": session.snapshot,
            "evidence_materials": session.materials,
        },
    )
    return {
        **canonical[0],
        **ref.as_dict(),
        "record_id": ref.visit_id,
    }


def _seed_job_and_complete(
    *,
    engine,
    service: workspace_mod.CustomQCWorkspaceService,
    batch_table: sa.Table,
    job_id: str,
    selected_rule_ids: list[str],
    refs: list[CaseRef],
    items: list[dict[str, Any]],
    failed_records: list[dict[str, Any]],
    rule_results: list[dict[str, Any]],
) -> None:
    now = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
    filters = {
        "rule_set_key": workspace_mod.LUXIAN_0609_RULE_SET_KEY,
        "rule_set_version": workspace_mod.RULE_SET_VERSION,
        "rule_ids": selected_rule_ids,
        "selected_rule_ids": selected_rule_ids,
        "scoped_customer_rule_ids": selected_rule_ids,
        "customer_rule_ids": selected_rule_ids,
        "execution_rule_ids": selected_rule_ids,
        "paused_customer_rule_ids": [],
        "gate_only_customer_rule_ids": [],
        "record_refs": [ref.as_dict() for ref in refs],
    }
    with engine.begin() as conn:
        conn.execute(
            batch_table.insert().values(
                id=job_id,
                draft_id="sichuan-rule-library",
                created_by="admin-e2e",
                status="queued",
                rule_code="LX0609",
                rule_name="PR187 四层重构真库验证",
                scope="final",
                total_records=len(refs),
                filters_json=json.dumps(filters, ensure_ascii=False),
                created_at=now,
                updated_at=now,
            )
        )
    claim = service.mark_batch_job_running(job_id=job_id)
    summary = {
        "execution_status": "partial_failed" if failed_records else "completed",
        "total_records": len(refs),
        "success_count": len(refs) - (1 if failed_records else 0),
        "failed_count": 1 if failed_records else 0,
        "completed_rule_count": len(items),
        "failed_rule_count": len(failed_records),
        "failed_rule_ids": [f["rule_id"] for f in failed_records],
        "rule_results": rule_results,
    }
    assert service.complete_batch_job(
        job_id=job_id,
        attempt_filters_json=claim,
        summary=summary,
        items=items,
        failed_records=failed_records,
    )


def _roles_fixture(refs: list[CaseRef]) -> list[tuple[str, dict[str, Any], Any, bool]]:
    scope = SimpleNamespace(case_refs={(r.institute_id, r.patient_id, r.visit_id) for r in refs})
    return [
        ("doctor", {"id": "doc-1", "roles": ["doctor"], "is_demo_account": False}, scope, True),
        ("demo-manager", {"id": "demo-mgr-1", "roles": ["qc_manager"], "is_demo_account": True}, None, True),
        ("admin", {"id": "admin-1", "roles": ["admin"], "is_demo_account": False}, None, False),
        ("qc_manager", {"id": "qm-1", "roles": ["qc_manager"], "is_demo_account": False}, None, False),
    ]


@pytest.mark.asyncio
async def test_pr187_real_db_a13_a14_c01_c09_dual_role_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """A13/A14 + C01/C03/C05/C07/C08/C09：真实引擎写库 + 失败分流写库 -> 4 角色 API 读回完全隔离且一致。"""
    engine, _, service, batch_table, _ = _build_isolated_workspace(
        monkeypatch, tmp_path, "pr187_e2e_main.db"
    )
    try:
        # 1. A13 混合：血钾确认超时 8h + 血钠仅 9h 未确认首次处置
        ref_a13 = CaseRef("INST-E2E", "PAT-A13", "VIS-A13")
        item_a13 = await _run_real_060401_case(
            ref_a13,
            {
                "labtest_item_report": [
                    {"document_id": "L1", "report_id": "R1", "test_id": "T1", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"},
                    {"document_id": "L2", "report_id": "R2", "test_id": "T2", "item_name": "血钠", "abnormal_indicator": "PH", "report_time": "2026-06-01 10:00:00"},
                ],
                "crisis_value_record": [
                    {"document_id": "C1", "report_id": "R1", "test_id": "T1", "record_time": "2026-06-01 18:00:00", "is_first_disposition": True, "record_content": "首次危急值处置。"},
                    {"document_id": "C2", "report_id": "R2", "test_id": "T2", "record_time": "2026-06-01 19:00:00", "record_content": "已予纠钠处置。"},
                ],
            },
        )
        # 2. A14 混合 + C05 部分失败同病历：血钾确认超时 8h + 血钠完全无处置 + 06-01-03 C07 master_error
        ref_a14_c07 = CaseRef("INST-E2E", "PAT-A14", "VIS-A14")
        item_a14 = await _run_real_060401_case(
            ref_a14_c07,
            {
                "labtest_item_report": [
                    {"document_id": "L3", "report_id": "R3", "test_id": "T3", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"},
                    {"document_id": "L4", "report_id": "R4", "test_id": "T4", "item_name": "血钠", "abnormal_indicator": "PH", "report_time": "2026-06-01 10:00:00"},
                ],
                "crisis_value_record": [
                    {"document_id": "C3", "report_id": "R3", "test_id": "T3", "record_time": "2026-06-01 18:00:00", "is_first_disposition": True, "record_content": "首次危急值处置。"},
                ],
            },
        )
        err_060103 = await _run_real_060103_master_error_case(ref_a14_c07)
        c07_failure_row = _build_luxian_execution_failure_record(
            rule_job_id="job-pr187-e2e",
            rule_id=RULE_060103,
            rule_code=RULE_060103,
            rule_name="CT/MRI 报告完整性",
            record_id=ref_a14_c07.visit_id,
            record_key=ref_a14_c07.as_key(),
            institute_id=ref_a14_c07.institute_id,
            patient_id=ref_a14_c07.patient_id,
            visit_id=ref_a14_c07.visit_id,
            raw_status=err_060103["status"],
            eval_item=err_060103,
            metadata={},
        )
        # 为 ref_a13 提供 06-01-03 正常合规项，使 selected_rule_ids=[06-04-01, 06-01-03] 齐全落库
        session_ct_ok = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(RULE_060103,),
            institute_id=ref_a13.institute_id,
            patient_id=ref_a13.patient_id,
            visit_id=ref_a13.visit_id,
            source_schema="cdm",
            created_at="2026-06-10T12:00:00Z",
            evaluation_as_of_date="2026-06-10",
            evaluation_horizon_policy="frozen_task_date",
            row_reader=lambda *, source_key, **_kw: SnapshotSourceRows.create(
                source_key=source_key,
                rows=(
                    {"order_id": "O1", "order_name": "头颅CT", "order_status": "已完成"},
                )
                if source_key == "exam_lab_order"
                else (
                    {"exam_id": "E1", "order_id": "O1", "exam_name": "头颅CT", "modality": "CT", "exam_time": "2026-06-01 09:00:00", "exam_result_status": "已完成"},
                )
                if source_key == "exam_master"
                else (
                    {"document_id": "D1", "exam_id": "E1", "order_id": "O1", "exam_name": "头颅CT", "modality": "CT", "report_time": "2026-06-01 10:00:00", "exam_impression": "颅脑未见急性病变。"},
                )
                if source_key == "exam_item_report"
                else (),
                truncated=False,
                limit_rows=200,
            ),
        )
        exec_ct_ok = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(RULE_060103,),
            decision_rule_ids=(RULE_060103,),
            wrapper_rules=[{"rule_id": RULE_060103, "rule_code": RULE_060103, "name": RULE_060103}],
            evidence_payload={},
            llm_client=None,
            evidence_snapshot=session_ct_ok.snapshot,
            evidence_materials=session_ct_ok.materials,
        )
        red_ct_ok = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_ct_ok.decisions,
            expected_rule_ids=(RULE_060103,),
            snapshot=session_ct_ok.snapshot,
            evidence_materials=session_ct_ok.materials,
        )
        can_ct_ok = aggregate_luxian_0609_results(
            wrapper_rules=[{"rule_id": RULE_060103}],
            execution_results=[],
            reduced_decisions=red_ct_ok,
            delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=exec_ct_ok.customer_display_facts,
            audit_context={"evidence_snapshot": session_ct_ok.snapshot, "evidence_materials": session_ct_ok.materials},
        )
        item_a13_ct_ok = {**can_ct_ok[0], **ref_a13.as_dict(), "record_id": ref_a13.visit_id}

        # 3. C01/C03 零确定问题（仅含待核 data_gap：超过6小时书写且未确认首次处置时刻），为同任务第 3 份完整病例
        ref_gap = CaseRef("INST-E2E", "PAT-GAP", "VIS-GAP")
        item_gap_060401 = await _run_real_060401_case(
            ref_gap,
            {
                "labtest_item_report": [
                    {"document_id": "L5", "report_id": "R5", "test_id": "T5", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-06-01 10:00:00"},
                ],
                "crisis_value_record": [
                    {"document_id": "C5", "report_id": "R5", "test_id": "T5", "record_time": "2026-06-01 18:00:00", "record_content": "首次处置时间不详，已予补钾处理。"},
                ],
            },
        )
        item_gap_ct_ok = {**can_ct_ok[0], **ref_gap.as_dict(), "record_id": ref_gap.visit_id}

        all_refs = [ref_a13, ref_a14_c07, ref_gap]
        all_items = [item_a13, item_a13_ct_ok, item_a14, item_gap_060401, item_gap_ct_ok]
        _seed_job_and_complete(
            engine=engine,
            service=service,
            batch_table=batch_table,
            job_id="job-pr187-e2e",
            selected_rule_ids=[RULE_060401, RULE_060103],
            refs=all_refs,
            items=all_items,
            failed_records=[c07_failure_row],
            rule_results=[
                {"rule_code": RULE_060401, "items": [item_a13, item_a14, item_gap_060401]},
                {"rule_code": RULE_060103, "items": [item_a13_ct_ok, item_gap_ct_ok]},
            ],
        )

        rref_a13 = keyed_ref("rec", ref_a13.as_key(), hmac_key=SYNTHETIC_KEY)
        rref_a14 = keyed_ref("rec", ref_a14_c07.as_key(), hmac_key=SYNTHETIC_KEY)
        rref_gap = keyed_ref("rec", ref_gap.as_key(), hmac_key=SYNTHETIC_KEY)

        role_outputs: dict[str, dict[str, Any]] = {}
        for role_label, user_dict, doc_scope, is_restricted in _roles_fixture(all_refs):
            req = SimpleNamespace(
                state=SimpleNamespace(
                    trace_id=f"trace-{role_label}",
                    **({"doctor_case_scope": doc_scope} if doc_scope is not None else {}),
                )
            )
            detail = (
                await qc_sichuan.get_workspace_batch_job(
                    request=req, job_id="job-pr187-e2e", current_user=user_dict,
                )
            )["data"]
            rec_a13 = (
                await qc_sichuan.get_workspace_batch_job_record_result(
                    request=req, job_id="job-pr187-e2e", record_ref=rref_a13, current_user=user_dict,
                )
            )["data"]
            rec_a14 = (
                await qc_sichuan.get_workspace_batch_job_record_result(
                    request=req, job_id="job-pr187-e2e", record_ref=rref_a14, current_user=user_dict,
                )
            )["data"]
            rec_gap = (
                await qc_sichuan.get_workspace_batch_job_record_result(
                    request=req, job_id="job-pr187-e2e", record_ref=rref_gap, current_user=user_dict,
                )
            )["data"]
            role_outputs[role_label] = {"detail": detail, "a13": rec_a13, "a14": rec_a14, "gap": rec_gap}

            if is_restricted:
                # C09 医生 / demo-manager: 只见确定问题，绝不见 failed_rules / 血钠 / data_gap
                assert detail["failed_records"] == []
                assert all(it["status"] == "non_compliant" for it in detail["items"])
                for r in (rec_a13, rec_a14, rec_gap):
                    assert r["failed_rules"] == []
                    assert all(it["status"] == "non_compliant" for it in r["items"])

                for mixed_rec in (rec_a13, rec_a14):
                    it = mixed_rec["items"][0]
                    assert "admin_pending_summary" not in it
                    assert "血钾" in it["findings"]
                    assert "血钠" not in it["findings"]
                    assert "首次有效处置时间未确认" not in it["findings"]
                    assert "另有待复核项" not in it["findings"]
                    events = [
                        (ev["critical_item_names"], ev["outcome"])
                        for ev in it["customer_display_facts"]["event_results"]
                    ]
                    assert events == [(["血钾"], "overdue")]

                # C05: ref_a14 既有 06-04-01 确定问题，又有 06-01-03 失败；医生保留确定问题，不漏 C07 CT 内容
                assert rec_a14["confirmed_issue_count"] == 1
                assert rec_a14["is_complete"] is False
                assert "胸部CT" not in json.dumps(rec_a14, ensure_ascii=False)

                # C01/C03: 零确定问题待核病例对医生返回 0 items 且无失败
                assert rec_gap["items"] == []
                assert rec_gap["is_complete"] is True
                assert rec_gap["confirmed_issue_count"] == 0
            else:
                # C09 管理员 / qc_manager: 保留双事件 + admin_pending_summary + C07 保留 CT 失败详情 + data_gap
                assert len(detail["failed_records"]) == 1
                assert detail["failed_records"][0]["record_ref"] == rref_a14
                assert "本次材料中已见 1 份胸部CT平扫正式报告" in detail["failed_records"][0]["findings"]

                for mixed_rec, expected_phrase in (
                    (rec_a13, "首次有效处置时间未确认"),
                    (rec_a14, "本次材料中未见有效处置记录"),
                ):
                    it = mixed_rec["items"][0]
                    assert len(it["customer_display_facts"]["event_results"]) == 2
                    assert "另有待复核项：血钠" in it["admin_pending_summary"]
                    assert expected_phrase in it["admin_pending_summary"]
                    assert "血钾" in it["findings"] and "另有待复核项：血钠" in it["findings"]
                    assert "另有待复核项：血钠" in it["conclusion"]

                # C07: 管理员可在 failed_rules 读回 CT 正式报告与 source_query_error
                assert len(rec_a14["failed_rules"]) == 1
                f_rule = rec_a14["failed_rules"][0]
                assert f_rule["rule_id"] == RULE_060103
                assert f_rule["reason_code"] == "source_query_error"
                assert "本次材料中已见 1 份胸部CT平扫正式报告" in f_rule["findings"]
                assert "检查执行清单（exam_master）本次读取失败" in f_rule["findings"]
                assert f_rule["customer_display_facts"]["scope_gap_kind"] == "exam_master_query_error"

                # C01/C03: 管理员看见 data_gap 原文
                gap_060401 = next(it for it in rec_gap["items"] if it["rule_id"] == RULE_060401)
                assert gap_060401["status"] == "data_gap"
                assert "仅见超过 6 小时的书写记录，待核实" in gap_060401["findings"]

        # C08: 医生再次重开/刷新请求，结果与首次完全一致
        doc_req2 = SimpleNamespace(
            state=SimpleNamespace(
                trace_id="trace-doc-reopen",
                doctor_case_scope=SimpleNamespace(
                    case_refs={(r.institute_id, r.patient_id, r.visit_id) for r in all_refs}
                ),
            )
        )
        doc_user = {"id": "doc-1", "roles": ["doctor"], "is_demo_account": False}
        reopen_a13 = (
            await qc_sichuan.get_workspace_batch_job_record_result(
                request=doc_req2, job_id="job-pr187-e2e", record_ref=rref_a13, current_user=doc_user,
            )
        )["data"]
        reopen_a14 = (
            await qc_sichuan.get_workspace_batch_job_record_result(
                request=doc_req2, job_id="job-pr187-e2e", record_ref=rref_a14, current_user=doc_user,
            )
        )["data"]
        assert reopen_a13 == role_outputs["doctor"]["a13"]
        assert reopen_a14 == role_outputs["doctor"]["a14"]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_pr187_c10_legacy_saved_envelopes_without_event_status_or_event_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    """C10: 历史旧库信封缺 event_status（仅 outcome）或旧记录缺 event_results 时，按角色安全读回不报错且不捏造字段。"""
    engine, _, _, batch_table, envelope_table = _build_isolated_workspace(
        monkeypatch, tmp_path, "pr187_e2e_legacy_c10.db"
    )
    try:
        ref_no_event_status = CaseRef("INST-C10", "PAT-LEGACY-1", "VIS-LEGACY-1")
        rref_1 = keyed_ref("rec", ref_no_event_status.as_key(), hmac_key=SYNTHETIC_KEY)

        real_mixed = await _run_real_060401_case(
            ref_no_event_status,
            {
                "labtest_item_report": [
                    {"document_id": "L10", "report_id": "R10", "test_id": "T10", "item_name": "血钾", "abnormal_indicator": "PL", "report_time": "2026-05-01 08:00:00"},
                    {"document_id": "L11", "report_id": "R11", "test_id": "T11", "item_name": "血钠", "abnormal_indicator": "PH", "report_time": "2026-05-01 08:00:00"},
                ],
                "crisis_value_record": [
                    {"document_id": "C10", "report_id": "R10", "test_id": "T10", "record_time": "2026-05-01 16:00:00", "is_first_disposition": True, "record_content": "首次危急值处置。"},
                    {"document_id": "C11", "report_id": "R11", "test_id": "T11", "record_time": "2026-05-01 17:00:00", "record_content": "已予纠钠处置。"},
                ],
            },
        )
        # 模拟旧库保存的信封：event_results 中没有 event_status，仅保留 outcome
        legacy_item_1 = copy.deepcopy(real_mixed)
        legacy_item_1["record_ref"] = rref_1
        legacy_item_1["findings"] = "已确认问题：血钾：处置已超过报告后6小时时限。另有待复核项：血钠首次有效处置时间未确认。"
        legacy_item_1["conclusion"] = legacy_item_1["findings"]
        for ev in legacy_item_1["customer_display_facts"]["event_results"]:
            ev.pop("event_status", None)

        now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        filters = {
            "rule_set_key": workspace_mod.LUXIAN_0609_RULE_SET_KEY,
            "rule_set_version": workspace_mod.RULE_SET_VERSION,
            "rule_ids": [RULE_060401],
            "scoped_customer_rule_ids": [RULE_060401],
            "paused_customer_rule_ids": [],
            "gate_only_customer_rule_ids": [],
            "record_refs": [ref_no_event_status.as_dict()],
        }
        with engine.begin() as conn:
            conn.execute(
                batch_table.insert().values(
                    id="job-legacy-c10",
                    draft_id="sichuan-rule-library",
                    created_by="admin-c10",
                    status="completed",
                    rule_code="LX0609",
                    rule_name="历史旧库兼容验证",
                    scope="final",
                    total_records=1,
                    success_count=1,
                    failed_count=0,
                    filters_json=json.dumps(filters, ensure_ascii=False),
                    summary_json=json.dumps({"execution_status": "completed"}, ensure_ascii=False),
                    items_json=json.dumps([], ensure_ascii=False),
                    failed_records_json="[]",
                    created_at=now,
                    finished_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                envelope_table.insert().values(
                    id="env-legacy-1",
                    job_id="job-legacy-c10",
                    root_job_id="job-legacy-c10",
                    created_by="admin-c10",
                    record_id=ref_no_event_status.visit_id,
                    institute_id=ref_no_event_status.institute_id,
                    patient_id=ref_no_event_status.patient_id,
                    visit_id=ref_no_event_status.visit_id,
                    rule_set_key=workspace_mod.LUXIAN_0609_RULE_SET_KEY,
                    rule_set_version=workspace_mod.RULE_SET_VERSION,
                    envelope_json=json.dumps(
                        {
                            "schema_version": RECORD_RESULT_ENVELOPE_SCHEMA,
                            "delivery_mode": "canonical_straight_through",
                            "job_id": "job-legacy-c10",
                            "root_job_id": "job-legacy-c10",
                            "visit_id": ref_no_event_status.visit_id,
                            "record_id": ref_no_event_status.visit_id,
                            "record_ref": rref_1,
                            "items": [copy.deepcopy(legacy_item_1)],
                        },
                        ensure_ascii=False,
                    ),
                    result_count=1,
                    created_at=now,
                    updated_at=now,
                )
            )

        doc_user = {"id": "doc-c10", "roles": ["doctor"], "is_demo_account": False}
        admin_user = {"id": "admin-c10", "roles": ["admin"], "is_demo_account": False}
        doc_scope = SimpleNamespace(
            case_refs={
                (ref_no_event_status.institute_id, ref_no_event_status.patient_id, ref_no_event_status.visit_id),
            }
        )
        doc_req = SimpleNamespace(state=SimpleNamespace(trace_id="c10-doc", doctor_case_scope=doc_scope))
        admin_req = SimpleNamespace(state=SimpleNamespace(trace_id="c10-admin"))

        doc_r1 = (
            await qc_sichuan.get_workspace_batch_job_record_result(
                request=doc_req, job_id="job-legacy-c10", record_ref=rref_1, current_user=doc_user,
            )
        )["data"]["items"][0]
        assert "血钾" in doc_r1["findings"]
        assert "血钠" not in doc_r1["findings"]
        assert [ev["outcome"] for ev in doc_r1["customer_display_facts"]["event_results"]] == ["overdue"]

        admin_r1 = (
            await qc_sichuan.get_workspace_batch_job_record_result(
                request=admin_req, job_id="job-legacy-c10", record_ref=rref_1, current_user=admin_user,
            )
        )["data"]["items"][0]
        assert "另有待复核项：血钠" in admin_r1["admin_pending_summary"]
        assert len(admin_r1["customer_display_facts"]["event_results"]) == 2

        # 历史记录完全缺 event_results 时，doctor 裁剪不捏造字段并安全保留原历史展示文本
        legacy_no_events_payload = {
            "items": [
                {
                    "rule_id": RULE_060401,
                    "status": "non_compliant",
                    "findings": "危急值项目：血钙；实际间隔 9 小时，规定时限 6 小时。",
                    "conclusion": "危急值项目：血钙；实际间隔 9 小时，规定时限 6 小时。",
                    "customer_display_facts": {"critical_item_names": ["血钙"]},
                }
            ]
        }
        trimmed_no_events = qc_sichuan._trim_batch_job_record_result_for_demo_account(
            legacy_no_events_payload
        )["items"][0]
        assert "血钙" in trimmed_no_events["findings"]
        assert "event_results" not in trimmed_no_events["customer_display_facts"]
    finally:
        engine.dispose()
