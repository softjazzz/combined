"""验证角色投影只筛选已保存结果，不改变执行进度和原始结果。"""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.routers import qc_sichuan


def test_restricted_projection_filters_stale_flags_and_failure_details_in_all_containers():
    confirmed = {"rule_id": "ok", "status": "non_compliant", "is_confirmed_issue": True}
    gap = {"rule_id": "gap", "status": "data_gap", "is_confirmed_issue": True}
    failure = {"rule_id": "error", "status": "technical_error", "is_confirmed_issue": True}
    rows = [confirmed, gap, failure]
    job = {
        "items": rows,
        "rule_results": [{"items": rows}],
        "children": [{"items": rows, "error_message": "模型格式错误"}],
        "summary": {
            "execution_status": "partial_failed",
            "execution_error": {"reason_code": "model_invalid_output"},
            "failed_rule_retry_material_failure": {"attempted_item_count": 1},
            "completed_rule_count": 247,
            "executable_result_count": 154,
            "failed_rule_count": 2,
            "history_issue_summaries": rows,
            "stream_state": {"recent_items": rows},
        },
    }
    snapshot = deepcopy(job)
    doctor = qc_sichuan._trim_batch_job_for_demo_account(job)
    assert doctor["items"] == [confirmed]
    assert doctor["rule_results"][0]["items"] == [confirmed]
    assert doctor["children"] == [{"items": [confirmed]}]
    summary = doctor["summary"]
    assert summary["history_issue_summaries"] == [confirmed]
    assert summary["stream_state"]["recent_items"] == [confirmed]
    assert "execution_error" not in summary
    assert "failed_rule_retry_material_failure" not in summary
    assert summary["completed_rule_count"] == 247
    assert summary["executable_result_count"] == 154
    assert summary["failed_rule_count"] == 2
    assert summary["execution_status"] == "partial_failed"
    assert qc_sichuan._enrich_admin_mixed_critical_value_payload(job) == snapshot
    assert job == snapshot


def test_nested_delivery_and_gap_diagnostics_are_admin_only():
    from app.services.qc_workspace.result_role_projection import project_saved_result

    hidden = {
        "data_quality_gap_records": 2,
        "result_ready_pending": {"attempt": {"delivered_ids": ["internal"]}},
        "retry_result_error": "retry_chain_invalid",
    }
    issue = {"rule_id": "synthetic", "status": "non_compliant"}
    rows = [{**issue, **hidden}]
    source = {
        **hidden, "items": rows,
        "summary": {**hidden, "stream_state": {**hidden, "recent_items": rows}},
    }
    original = deepcopy(source)
    restricted = project_saved_result(source, restricted=True)
    assert restricted == {"items": [issue], "summary": {"result_count": 1,
                          "stream_state": {"recent_items": [issue]}}}
    assert project_saved_result(source, restricted=False) == original
    assert source == original


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["latest", "previous_valid"])
async def test_latest_and_history_respect_restricted_demo_roles(monkeypatch, view):
    from app.services import saved_result_access

    job = {
        "state": "ready",
        "job_id": "synthetic",
        "items": [{"status": "non_compliant"}, {"status": "data_gap"}],
        "failed_rules": [{"reason_code": "model_invalid_output"}],
    }
    workspace = SimpleNamespace(
        get_latest_luxian_0609_record_result=lambda **kwargs: job,
        get_previous_valid_luxian_0609_record_result=lambda **kwargs: job,
    )
    monkeypatch.setattr(saved_result_access, "result_view_needs_donghua_proof", lambda *args, **kwargs: False)
    monkeypatch.setattr(qc_sichuan, "_sichuan_workspace_service", lambda: workspace)
    for user, restricted in (
        ({"id": "viewer-demo-admin", "roles": ["admin"], "is_demo_account": True}, True),
        ({"id": "viewer-super-admin", "roles": ["super_admin"], "is_demo_account": True}, False),
        ({"id": "viewer-sync-admin", "roles": ["sync_admin"], "is_demo_account": True}, False),
        ({"id": "viewer-admin", "roles": ["admin"], "is_demo_account": False}, False),
        ({"id": "viewer-doctor", "roles": ["doctor"], "is_demo_account": False}, True),
        ({"id": "viewer-demo-doctor", "roles": ["doctor"], "is_demo_account": True}, True),
    ):
        response = await qc_sichuan.get_latest_workspace_record_result(
            request=SimpleNamespace(state=SimpleNamespace(trace_id="synthetic")),
            record_id="V", institute_id="I", patient_id="P", result_view=view,
            anchor_job_id="anchor" if view == "previous_valid" else None,
            current_user=user,
        )
        data = response["data"]
        assert data["items"] == (job["items"][:1] if restricted else job["items"])
        assert data["failed_rules"] == ([] if restricted else job["failed_rules"])
    assert len(job["items"]) == 2


def test_saved_detail_alias_cannot_bypass_safe_text_filtering():
    from app.services.custom_qc_workspace_service import _customer_filtered_saved_text

    marker = "synthetic-patient-101"
    item = {
        "status": "data_gap", "result_status": "data_gap",
        "conclusion": marker, "data_gap_details": {"customer_message": marker},
    }
    viewed = _customer_filtered_saved_text(item, identity={"patient_id": marker})
    assert marker not in str(viewed)
    assert item["data_gap_details"]["customer_message"] == marker


@pytest.mark.asyncio
async def test_output_cap_preserves_tokens_and_prevents_repeating_the_same_failed_input():
    from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
        DischargeApprovalInput, extract_discharge_approval,
    )
    from app.services.qc_execution_errors import safe_failure_projection

    class Client:
        async def generate(self, prompt, **kwargs):
            return {
                "choices": [{"message": {"content": "{}"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
            }

    extraction = await extract_discharge_approval(
        (DischargeApprovalInput("doc_01", "senior_course_record", "主任医师查房后同意今日出院。"),),
        Client(),
    )
    assert extraction.state == "technical_error"
    assert extraction.reason_code == "model_output_truncated"
    assert extraction.llm_call_count == 1
    assert extraction.total_tokens == 100
    failure = safe_failure_projection({"reason_code": extraction.reason_code, "retryable": True})
    assert failure["error_category"] == "model_output"
    assert failure["retryable"] is False
    assert failure["reason_code"] == "model_output_truncated"
    assert "automatic_failed_rule_retry" not in failure


@pytest.mark.asyncio
async def test_exam_excerpt_redaction_and_history_trace():
    from app.services.luxian_0609.customer_evidence_enrichment import trace_customer_evidence
    from app.services.custom_qc_workspace_service import _customer_filtered_saved_text
    from test_qc_poc_material_to_verdict import imaging_rows, CT, exercise

    rows = imaging_rows()
    source = rows["exam_item_report"]
    raw = "患者姓名：张测试，手机号：13800138000，右肺结节。"
    source[0]["exam_conclusion"] = raw
    result = (await exercise((CT,), rows))[CT]
    report = next(row for row in result["customer_evidence"] if row["source_type"] == "exam_item_report")
    assert "张测试" not in str(result) and "13800138000" not in str(result)
    assert "右肺结节" in report["evidence_excerpt"]
    assert trace_customer_evidence(report, source) == "verified_document_excerpt"
    old_report = {**report, "evidence_excerpt": raw}
    assert trace_customer_evidence(old_report, source) == "verified_document_excerpt"
    assert trace_customer_evidence({**report, "evidence_excerpt": raw + "X"}, source) == "excerpt_mismatch"
    history = {"customer_evidence": [old_report], "evidence": raw}
    viewed = _customer_filtered_saved_text(history, identity={})
    assert viewed["customer_evidence"] == [report]
    assert viewed["evidence"] == report["evidence_excerpt"]
    assert history["evidence"] == raw == source[0]["exam_conclusion"]


@pytest.mark.asyncio
async def test_discharge_mixed_review_retains_only_confirmed_issue_for_doctor():
    from test_discharge_observed_material import DISCHARGE, NO_EVOLUTION, SURGERY, Client, payload, evaluate

    rows = {
        "discharge_record": [{**DISCHARGE, "record_content": NO_EVOLUTION}],
        "surgery_record": [{"document_id": "S", "surgery_name": SURGERY}],
    }
    final, _ = await evaluate("01-05", rows, Client(payload(surgery=True, missing="evolution", event_state="missing")))
    saved = {"items": [final]}
    admin = qc_sichuan._enrich_admin_mixed_critical_value_payload(saved)["items"][0]
    assert admin["customer_display_facts"]["review"]["unresolved_events"]
    doctor = qc_sichuan._trim_batch_job_for_demo_account(saved)["items"][0]
    assert doctor["status"] == admin["status"] == "non_compliant"
    assert "病情演变" in doctor["findings"]
    assert "另有事件" not in str(doctor) and "unresolved_events" not in str(doctor)
    assert "surgery_record" not in str(doctor)
    assert saved["items"][0] == admin


@pytest.mark.asyncio
async def test_partial_ct_query_failure_cannot_forward_untrusted_text():
    from app.services.qc_workspace.execution_failure import _safe_preserved_060103_failure_details
    from test_lx0609_evidence_first_060103 import CT_RULE, ORDER_SOURCE, _run_060103

    _, original, _, _ = await _run_060103(
        rows_by_source={ORDER_SOURCE: (), "exam_master": (), "exam_item_report": ({
            "document_id": "RPT", "exam_id": "EX", "exam_name": "胸部CT平扫",
            "report_time": "2026-06-03 10:15:00", "exam_impression": "合成报告。",
        },)},
        error_sources=frozenset({"exam_master"}),
        with_unknown_coverage=True,
    )
    display = _safe_preserved_060103_failure_details(
        rule_id=CT_RULE, failure_status="technical_error",
        item={**original, "findings": "异常详情手机号 13800138000", "conclusion": "原始请求"},
    )
    assert display["findings"] == original["findings"]
    assert "胸部CT平扫" in display["findings"] and "读取失败" in display["findings"]
    assert "13800138000" not in str(display)


def test_legacy_compact_summary_excludes_material_failures_and_preserves_saved_counts():
    from app.services.qc_workspace.case_ledger import reconcile_batch_accounting

    ledger = reconcile_batch_accounting(batch_items=(), batch_failures=())
    compact = {
        "execution_status": "partial_failed", "completed_rule_count": 247,
        "executable_result_count": 154, "confirmed_issue_count": 0,
        "failed_rule_count": 2, "material_failed_record_count": 1,
    }
    counts = ledger.customer_counts(
        compact, has_items=False, has_frozen_scope=False, duplicate_records=False,
        failed_job=True, total_records=4, success_count=1,
    )
    assert counts == {
        "completed_rule_count": 247, "executable_result_count": 154, "confirmed_issue_count": 0,
        "failed_rule_count": 2, "material_failed_record_count": 1, "partial_record_count": 2,
        "complete_record_count": 1,
    }


@pytest.mark.parametrize("rule_id,facts,problem", [
    ("LX0609-08-01-02", {
        "verification_kind": "discharge_medication_completeness_check",
        "missing_drug_names": ["药品甲"], "unassessed_drug_names": ["待核药品乙"],
    }, "药品甲"),
    ("LX0609-05-02-01", {
        "verification_kind": "chemotherapy_order_course_comparison", "order_count": 1,
        "field_results": {"dose": "mismatched", "time": "unknown"}, "unresolved_event_count": 1,
    }, "剂量记录不一致"),
    ("LX0609-06-04-02", {
        "verification_kind": "critical_value_disposition_check", "critical_item_names": ["血钾", "血钠"],
        "event_results": [
            {"outcome": "unhandled", "critical_item_names": ["血钾"], "report_time": "2026-06-01 08:00:00"},
            {"outcome": "authoritative_time_missing", "critical_item_names": ["血钠"]},
        ],
    }, "血钾"),
])
def test_mixed_results_visible_to_administrators_only(rule_id, facts, problem):
    item = {
        "status": "non_compliant", "rule_id": rule_id, "customer_display_facts": facts,
        "findings": "另有资料待核", "conclusion": "另有资料待核",
    }
    task = {"items": [item]}
    admin = qc_sichuan._enrich_admin_mixed_critical_value_payload(task)["items"][0]
    doctor = qc_sichuan._trim_batch_job_for_demo_account(task)["items"][0]
    assert admin == item and admin["findings"] == "另有资料待核"
    assert problem in doctor["findings"] == doctor["conclusion"]
    assert not any(marker in str(doctor) for marker in ("待核", "unknown", "unresolved", "血钠"))


@pytest.mark.parametrize("second_time", ["18:00:00", "15:30:00"])
def test_rescue_time_mixed_drilldown_hides_inconclusive_event_and_its_document(second_time):
    from app.services.qc_workspace.result_role_projection import project_saved_result
    from test_material_driven_continuity import (
        CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY, _typed_basic_session, material_review,
        _finalize_with_automatic_scope,
    )

    rule = "LX0609-09-01-01"
    rows = {
        "rescue_record": [
            {"document_id": "R1", "record_content": "抢救结束时间：2026-07-15 09:00:00。",
             "record_time": "2026-07-15 15:30:00"},
            {"document_id": "R2", "record_content": "抢救休克成功。",
             "record_time": f"2026-07-15 {second_time}"},
        ],
        CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY: [],
    }
    session = _typed_basic_session(rows, selected_rule_ids=(rule,))
    with material_review():
        _, _, result = _finalize_with_automatic_scope(session, rows, rule)
    assert result["status"] == "non_compliant"
    original = deepcopy(result)
    doctor = project_saved_result({"items": [result]}, restricted=True)["items"][0]
    admin = project_saved_result({"items": [result]}, restricted=False)["items"][0]
    assert admin == result == original
    assert "rescue_end_time_missing" in str(admin)
    assert "rescue_end_time_missing" not in str(doctor)
    assert "抢救休克成功" not in str(doctor)
    assert [event["event_state"] for event in doctor["customer_display_facts"]["rescue_events"]] == ["late"]
    assert doctor["findings"] == admin["findings"] and "6.5" in doctor["findings"]
    assert [entry["source_document_id"] for entry in doctor["customer_evidence"]] == (
        ["R1"] if second_time == "18:00:00" else []
    )


def test_rescue_content_only_missing_fields_are_confirmed():
    from app.services.qc_workspace.result_role_projection import project_saved_result

    facts = {
        "missing_fields": ["participant_titles"], "unknown_fields": ["outcome"],
        "rescue_content_events": [
            {"event_index": 1, "record_time": "2026-06-01 09:00:00", "missing_fields": []},
            {"event_index": 2, "record_time": "2026-06-01 10:00:00", "missing_fields": ["participant_titles"],
             "unknown_fields": ["outcome"],
             "field_facts": {"participant_titles": {"state": "absent"}, "outcome": {"state": "unknown"}}},
        ],
    }
    result = {"rule_id": "LX0609-09-01-02", "status": "non_compliant", "customer_display_facts": facts}
    doctor = project_saved_result({"items": [result]}, restricted=True)["items"][0]
    assert "outcome" not in str(doctor)
    assert "participant_titles" in str(doctor)
    assert "09:00:00" not in str(doctor)
    assert len(facts["rescue_content_events"]) == 2


def test_mixed_exam_review_retains_only_confirmed_reports_for_doctor():
    from app.services.qc_workspace.result_role_projection import project_saved_result

    # 取自 test_012_mixed_data_gap_and_defect_projects_all_event_documents 的合成保存形态。
    early, late = "2026-04-01 12:00:00", "2026-04-04 12:00:00"
    results = [{
        "rule_id": "LX0609-06-01-05", "status": "non_compliant",
        "findings": "1）资料待核实。2）未见阳性结果分析。",
        "customer_display_facts": {
            "failure_kind": "exam_lab_requirement_not_documented", "subject": "ct_mri",
            "report_time": late, "response_record_count": 0, "event_count": 2,
            "event_results": [
                {"event_position": 1, "event_status": "data_gap", "report_time": early},
                {"event_position": 2, "event_status": "non_compliant", "report_time": late},
            ],
        },
        "customer_evidence": [
            {"source_type": "exam_master", "source_document_id": "CT-GAP-1", "record_time": early},
            {"source_type": "exam_master", "source_document_id": "MRI-DEFECT-2", "record_time": late},
        ],
    }]
    doctor = project_saved_result({"items": results}, restricted=True)["items"][0]
    assert "资料待核实" in results[0]["findings"]
    assert "资料待核实" not in str(doctor)
    assert "2026-04-01" not in str(doctor)
    assert "2026-04-04" in doctor["findings"]
    assert [row["source_document_id"] for row in doctor["customer_evidence"]] == ["MRI-DEFECT-2"]


def test_only_admin_receives_failed_rule_id_and_per_rule_progress():
    from app.services.qc_workspace.result_role_projection import project_saved_result

    job = {
        "summary": {"failed_rule_count": 2},
        "rule_results": [
            {"rule_code": "failed-only", "status": "failed", "failed_count": 1, "items": []},
            {"rule_code": "mixed", "failed_count": 1, "status": "failed", "progress": {"errors": 1},
             "items": [{"status": "non_compliant"}, {"status": "technical_error"}]},
        ],
    }
    doctor = project_saved_result(job, restricted=True)
    assert doctor["rule_results"] == [{"rule_code": "mixed", "items": [{"status": "non_compliant"}]}]
    assert doctor["summary"]["failed_rule_count"] == 2
    assert project_saved_result(job, restricted=False) == job


@pytest.mark.parametrize("failures", [0, 1, 2])
def test_authoritative_record_counts_survive_restricted_list_and_detail(failures, monkeypatch):
    from app.routers import medical_records_query
    from app.services.qc_workspace.case_ledger import saved_record_counts
    from app.services.medical_records.query_service import _normalize_latest_qc_summary_map

    active = [f"LX0609-88-{i:02}" for i in range(1, 53)]
    paused = [f"LX0609-89-{i:02}" for i in range(1, 32)]
    rows = [{"status": "data_gap", "rule_id": rid} for rid in active[failures:]]
    rows.extend({"status": "not_executed", "rule_id": rid} for rid in paused)
    counts = saved_record_counts(rows, scope=active + paused, filters={"paused_customer_rule_ids": paused})
    assert counts == {"execution_rule_count": 52, "executable_result_count": 52 - failures, "paused_placeholder_count": 31}
    assert "execution_rule_count" not in saved_record_counts(rows, scope=[], filters={})
    doctor = {"roles": ["doctor"]}
    detail = qc_sichuan._project_saved_result_for_viewer({"items": rows, **counts}, doctor, single_record=True)
    assert detail["items"] == [] and all(detail[key] == value for key, value in counts.items())
    identity = ("I", "P", "V")
    payload = _normalize_latest_qc_summary_map({identity: {
        "status": "ready", "execution_status": "partial_failed" if failures else "completed",
        "total_rule_count": len(rows), "failed_rule_count": failures, "failed_rule_ids": active[:failures],
        "status_counts": {"data_gap": 52 - failures, "not_executed": 31}, **counts,
    }})
    data = {"records": [{"latest_qc_summary": payload[identity]}]}
    monkeypatch.setattr(medical_records_query, "_effective_case_scope", lambda *args: None)
    monkeypatch.setattr(medical_records_query, "get_workstation_data", lambda **kwargs: data)
    for user in (doctor, {"roles": ["admin"]}):
        result = medical_records_query._query_workstation(SimpleNamespace(), current_user=user)
        summary = result["records"][0]["latest_qc_summary"]
        assert all(summary[key] == value for key, value in counts.items())
        if user is doctor:
            assert "failed_rule_ids" not in summary and summary["status_counts"] == {}
        else:
            assert summary["status_counts"]["not_executed"] == 31
            assert summary.get("failed_rule_ids", []) == active[:failures]


def test_ai_suggested_compliant_stays_needs_review_and_admin_doctor_gap_parity():
    """F-08 & F-16 & #192 吸收项：ai_suggested_compliant 不升级合规；医生端剥离敏感诊断，管理员端保留顶层缺口字段。"""
    from app.services.qc_workspace.case_ledger import reconcile_rule_counts
    from app.services.qc_workspace.result_role_projection import carry_safe_gap_details, project_saved_result

    ledger = reconcile_rule_counts(
        rule_items=[
            {"institute_id": "I", "patient_id": "P1", "visit_id": "V1", "rule_id": "R1", "status": "ai_suggested_compliant"},
            {"institute_id": "I", "patient_id": "P2", "visit_id": "V2", "rule_id": "R1", "status": "ai_suggested_non_compliant"},
            {"institute_id": "I", "patient_id": "P3", "visit_id": "V3", "rule_id": "R1", "status": "compliant"},
        ],
        rule_failures=[],
        total_records=3,
        full_item_mode=True,
    )
    assert ledger.compliant_records == 1
    assert ledger.uncertain_records == 2
    assert ledger.issue_records == 0

    payload = {
        "record_status_breakdown": {"failed": 1, "complete": 2},
        "items": [
            {
                "rule_id": "LX0609-01-01-01",
                "status": "data_gap",
                "reason_code": "source_empty",
                "data_gap_details": {
                    "missing_sources": ["入院记录"],
                    "missing_fields": ["入院时间"],
                },
            }
        ],
    }
    doctor = project_saved_result(payload, restricted=True)
    assert "record_status_breakdown" not in doctor
    assert doctor["items"] == []

    projected_admin_item = {"rule_id": "LX0609-01-01-01", "status": "data_gap", "reason_code": "source_empty"}
    carry_safe_gap_details(
        {
            "rule_id": "LX0609-01-01-01",
            "reason_code": "source_empty",
            "data_gap_details": {
                "reason_code": "source_empty",
                "missing_sources": ["入院记录"],
                "missing_fields": ["入院时间"],
            },
        },
        projected_admin_item,
        is_safe=lambda text, **_: bool(text),
    )
    assert projected_admin_item["missing_sources"] == ["入院记录"]
    assert projected_admin_item["missing_fields"] == ["入院时间"]
    doctor_stripped = project_saved_result({"items": [projected_admin_item]}, restricted=True)
    assert doctor_stripped["items"] == []


def test_cancel_route_projects_for_doctor_and_demo_admin_blocked_from_record_export():
    """F-10 & F-11: 取消路由对医生套用角色投影，受限演示账号禁止调用单病例/选中病例导出。"""
    from app.routers import qc_sichuan

    demo_admin = {"id": "demo", "roles": ["admin"], "is_demo_account": True}
    normal_admin = {"id": "adm", "roles": ["admin"], "is_demo_account": False}
    doctor = {"id": "doc", "roles": ["doctor"], "is_demo_account": False}
    demo_doctor = {"id": "demo-doc", "roles": ["doctor"], "is_demo_account": True}
    assert qc_sichuan._can_export_record_results(demo_admin) is True
    assert qc_sichuan._can_export_record_results(normal_admin) is True
    assert qc_sichuan._can_export_record_results(doctor) is False
    assert qc_sichuan._can_export_record_results(demo_doctor) is False

    raw_job = {
        "id": "job-c1",
        "status": "canceled",
        "filters": {"secret_internal": "x"},
        "failed_records": [{"record_ref": "r1", "error": "boom"}],
        "record_status_breakdown": {"failed": 1},
        "summary": {"failed_rule_count": 1, "retry_result_error": "internal_code"},
        "items": [{"rule_id": "R1", "status": "data_gap", "data_gap_details": {"missing_sources": ["S1"]}}],
    }
    projected = qc_sichuan._project_saved_result_for_viewer(
        qc_sichuan._workspace_batch_response_item(raw_job),
        {"id": "doc", "roles": ["doctor"]},
    )
    assert projected["failed_records"] == []
    assert "record_status_breakdown" not in projected
    assert "retry_result_error" not in (projected.get("summary") or {})
    assert projected["items"] == []


def test_custom_qc_router_enforces_unified_role_projection_and_demo_export_block():
    """阶段一 ③：custom_qc 路由批量任务投影与演示账号导出拦截复用统一角色策略。"""
    from fastapi import HTTPException
    from app.routers import custom_qc

    doctor = {"id": "doc", "roles": ["doctor"], "role": "doctor"}
    demo_admin = {"id": "demo", "roles": ["admin"], "is_demo_account": True}
    raw_job = {
        "id": "job-custom-1",
        "status": "failed",
        "failed_records": [{"record_ref": "r1", "error": "boom"}],
        "record_status_breakdown": {"failed": 1},
        "summary": {"retry_result_error": "retry_result_scope_mismatch"},
        "items": [
            {"rule_id": "R1", "status": "data_gap", "data_gap_details": {"missing_sources": ["S1"]}},
            {"rule_id": "R2", "status": "non_compliant", "findings": "确定缺陷"},
        ],
    }
    projected = custom_qc._project_workspace_job_for_viewer(raw_job, doctor)
    assert projected["failed_records"] == []
    assert "record_status_breakdown" not in projected
    assert "retry_result_error" not in (projected.get("summary") or {})
    assert [i["rule_id"] for i in projected["items"]] == ["R2"]

    with pytest.raises(HTTPException) as exc_info:
        custom_qc._reject_restricted_demo_account(demo_admin, "演示账号禁止导出批量质控结果")
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_custom_qc_workspace_batch_routes_protect_demo_and_doctor_no_phi_or_tokens(monkeypatch):
    """阶段一第二轮：custom_qc 批量任务路由对受限演示账号剥离原始三坐标/filters/provenance/tokens，医生 403，跨院 403。"""
    import httpx
    from fastapi import FastAPI
    from app.routers import custom_qc as cq
    from app.services import saved_result_access
    from app.services.custom_qc_workspace_service import WorkspaceBatchJobListResult
    from app.services.luxian_0609_rule_catalog import LUXIAN_0609_RULE_SET_KEY

    monkeypatch.setattr(saved_result_access, "saved_result_institute_scope", lambda _actor: None)

    def _lx_job(inst: str = "H1") -> dict:
        return {
            "id": f"job-lx-{inst}",
            "draft_id": "sichuan-rule-library",
            "rule_code": "LX0609",
            "rule_name": "泸县质控",
            "scene": "running",
            "scope": "running",
            "status": "completed",
            "created_by": "owner",
            "total_records": 1,
            "success_count": 1,
            "failed_count": 0,
            "total_tokens": 999,
            "record_ids": ["V-SECRET-1"],
            "filters": {
                "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": "2026-06-09",
                "rule_ids": ["LX0609-01-02-01"],
                "selected_rule_ids": ["LX0609-01-02-01"],
                "record_refs": [{"institute_id": inst, "patient_id": "P-SECRET-99", "visit_id": "V-SECRET-1"}],
                "record_evaluation_snapshot": [
                    {"institute_id": inst, "patient_id": "P-SECRET-99", "visit_id": "V-SECRET-1"}
                ],
                "clinical_source": {"url": "postgresql://reader@secret.invalid/db"},
            },
            "summary": {
                "execution_status": "completed",
                "total_tokens": 999,
                "material_provenance": {"key": {"material_fingerprint": "abc"}},
            },
            "items": [
                {
                    "institute_id": inst,
                    "patient_id": "P-SECRET-99",
                    "visit_id": "V-SECRET-1",
                    "rule_id": "LX0609-01-02-01",
                    "rule_code": "LX0609-01-02-01",
                    "rule_name": "首次病程记录",
                    "status": "non_compliant",
                    "is_confirmed_issue": True,
                    "findings": "首次病程记录超时",
                    "conclusion": "首次病程记录超时",
                    "suggestion": "请及时补记",
                    "total_tokens": 999,
                },
                {
                    "institute_id": inst,
                    "patient_id": "P-SECRET-99",
                    "visit_id": "V-SECRET-1",
                    "rule_id": "LX0609-06-01-03",
                    "rule_code": "LX0609-06-01-03",
                    "rule_name": "检查报告",
                    "status": "data_gap",
                    "findings": "缺检查表",
                },
            ],
            "failed_records": [],
        }

    def _custom_job(inst: str = "H1") -> dict:
        return {
            "id": f"job-cust-{inst}",
            "draft_id": "draft-1",
            "rule_code": "CUST-01",
            "rule_name": "自定义规则",
            "scene": "final",
            "scope": "final",
            "status": "completed",
            "created_by": "owner",
            "total_records": 1,
            "total_tokens": 888,
            "record_ids": ["V-CUST-1"],
            "filters": {
                "record_refs": [{"institute_id": inst, "patient_id": "P-CUST-77", "visit_id": "V-CUST-1"}],
            },
            "summary": {"total_tokens": 888, "material_provenance": {"k": "v"}},
            "items": [
                {
                    "institute_id": inst,
                    "patient_id": "P-CUST-77",
                    "visit_id": "V-CUST-1",
                    "rule_id": "CUST-01",
                    "status": "non_compliant",
                    "findings": "自定义缺陷",
                    "total_tokens": 888,
                }
            ],
            "failed_records": [],
        }

    jobs_map = {
        "job-lx-H1": _lx_job("H1"),
        "job-lx-H2": _lx_job("H2"),
        "job-cust-H1": _custom_job("H1"),
    }

    class _FakeWorkspace:
        def get_batch_job(self, *, job_id: str, created_by: str):
            return deepcopy(jobs_map.get(job_id))

        def list_batch_jobs(self, **kwargs):
            inst = kwargs.get("institute_id")
            items = [
                deepcopy(v)
                for v in jobs_map.values()
                if not inst or v["filters"]["record_refs"][0]["institute_id"] == inst
            ]
            return WorkspaceBatchJobListResult(items=items, total=len(items), page=1, page_size=10)

    app = FastAPI()
    app.include_router(cq.router)
    active_user: dict = {"id": "owner", "role": "doctor", "roles": ["doctor"], "institute_id": "H1"}
    app.dependency_overrides[cq.get_current_user] = lambda: active_user
    app.dependency_overrides[cq.get_workspace_service] = lambda: _FakeWorkspace()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local",
    ) as client:
        # 1. 普通医生（含带演示标记的伪造医生）仍全线 403
        assert (await client.get(f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H1")).status_code == 403
        assert (await client.post(f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H1/cancel")).status_code == 403
        assert (await client.get(f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H1/export")).status_code == 403
        active_user.update(role="doctor", roles=["doctor"], is_demo_account=True, institute_id="H1")
        assert (await client.post(f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H1/cancel")).status_code == 403
        assert (await client.get(f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H1/export")).status_code == 403

        # 2. 功能演示管理员（本院 H1）：本院任务可访问，但结果受限投影剥离 PHI、filters、provenance、tokens、data_gap
        active_user.update(role="admin", roles=["admin"], is_demo_account=True, institute_id="H1")
        for path in (
            f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H1",
            f"{cq.router.prefix}/workspace/batch-jobs/job-cust-H1",
            f"{cq.router.prefix}/workspace/batch-jobs",
        ):
            resp = await client.get(path)
            assert resp.status_code == 200
            assert "job-lx-H2" not in resp.text
            for forbidden in (
                "patient_id",
                "P-SECRET-99",
                "P-CUST-77",
                "V-SECRET-1",
                "V-CUST-1",
                "material_provenance",
                "total_tokens",
                "clinical_source",
                "record_evaluation_snapshot",
                "data_gap",
            ):
                assert forbidden not in resp.text, f"{forbidden} leaked in {path}"

        # 2b. 超级管理员（super_admin）完整可见全部状态（含 data_gap）
        active_user.update(role="super_admin", roles=["super_admin"], is_demo_account=True, institute_id="")
        super_lx_body = (await client.get(f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H1")).json()["data"]
        assert {item["status"] for item in super_lx_body["items"]} == {"non_compliant", "data_gap"}

        # 3. 跨院读取/取消/导出仍严格 403
        active_user.update(role="admin", roles=["admin"], is_demo_account=True, institute_id="H1")
        assert (await client.get(f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H2")).status_code == 403
        assert (await client.post(f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H2/cancel")).status_code == 403
        assert (await client.get(f"{cq.router.prefix}/workspace/batch-jobs/job-lx-H2/export")).status_code == 403
