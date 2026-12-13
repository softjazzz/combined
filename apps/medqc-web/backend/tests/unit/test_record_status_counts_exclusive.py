"""病历级统计按病历互斥分类，各类之和等于总数；批处理 Worker 与客户 DTO 共用同一合同。

用户口径（2026-11-08）：全部不适用 → 不适用；全部暂停或暂停与不适用混合 → 未执行，
均不计入合规；其他混合场景沿用既有合同。单条规则原始状态不变。
"""

import pytest

from app.services.custom_qc_workspace_service import (
    classify_record_statuses,
)
from app.services.luxian_0609.phase_scope import build_luxian_0609_pending_definition_result
from app.services.sichuan_workspace_batch_worker import _build_record_status_counts, _index_item_statuses


def test_overlapping_categories_are_counted_once():
    counts = _build_record_status_counts(
        total_records=3, issue_record_ids={"R1"}, uncertain_record_ids={"R1"},
        data_gap_record_ids={"R1", "R2"}, failed_record_ids=set(), not_applicable_record_ids=set(),
    )
    assert counts == {"non_compliant": 1, "uncertain": 0, "data_gap": 1,
                      "not_applicable": 0, "not_executed": 0, "failed": 0, "compliant": 1}
    assert sum(counts.values()) == 3


def test_failed_takes_priority_and_sum_matches_total():
    counts = _build_record_status_counts(
        total_records=3, issue_record_ids={"R1"}, uncertain_record_ids={"R1"},
        data_gap_record_ids=set(), failed_record_ids={"R1"}, not_applicable_record_ids=set(),
    )
    assert counts["failed"] == 1 and counts["non_compliant"] == 0
    assert sum(counts.values()) == 3


def test_customer_compliant_records_exclude_records_with_defects():
    items = [
        {"record_ref": "A", "status": "compliant"},
        {"record_ref": "A", "status": "non_compliant"},
        {"record_ref": "B", "status": "compliant"},
        {"record_ref": "B", "status": "not_applicable"},
        {"record_ref": "C", "status": "compliant"},
        {"record_ref": "C", "status": "data_gap"},
        {"record_ref": "D", "status": "not_applicable"},
    ]
    _, statuses, _ = _index_item_statuses([{**i, "record_key": i["record_ref"]} for i in items], final=True)
    assert classify_record_statuses(statuses)[2] == {"B"}


def _worker_counts(items):
    keyed = [{**item, "record_key": item["record_ref"]} for item in items]
    by_status = lambda *values: {i["record_ref"] for i in items if i["status"] in values}
    na_ids, paused_ids, _ = classify_record_statuses(_index_item_statuses(keyed, final=True)[1])
    return _build_record_status_counts(
        total_records=len({i["record_ref"] for i in items}),
        issue_record_ids=by_status("non_compliant", "ai_suggested_non_compliant"),
        uncertain_record_ids=by_status("uncertain"), data_gap_record_ids=by_status("data_gap"),
        failed_record_ids=by_status("technical_error"),
        not_applicable_record_ids=na_ids, not_executed_record_ids=paused_ids,
    )


PAUSED = build_luxian_0609_pending_definition_result("LX0609-03-01-01")["status"]


@pytest.mark.parametrize("statuses,bucket", [
    (("not_applicable", "not_applicable"), "not_applicable"),
    ((PAUSED, PAUSED), "not_executed"),
    ((PAUSED, "not_applicable"), "not_executed"),
    (("compliant", PAUSED), "compliant"),
    (("compliant", "not_applicable"), "compliant"),
    (("data_gap", PAUSED), "data_gap"),
], ids=["all_na", "all_paused", "paused_and_na", "compliant_and_paused", "compliant_and_na", "gap_and_paused"])
def test_worker_and_customer_dto_classify_neutral_records_alike(statuses, bucket):
    assert PAUSED == "not_executed"
    items = [{"record_ref": "R1", "status": status} for status in statuses]
    counts = _worker_counts(items)
    assert counts[bucket] == 1 and sum(counts.values()) == 1
    na_ids, paused_ids, compliant = classify_record_statuses({"R1": set(statuses)})
    dto = {"compliant": len(compliant),
           "not_applicable": len(na_ids), "not_executed": len(paused_ids)}
    for key, value in dto.items():
        assert value == counts[key], (key, dto, counts)
    # 单条规则原始状态不因病历级分类改变。
    assert [item["status"] for item in items] == list(statuses)


def test_failed_record_is_failed_first_in_customer_dto_router_and_worker(monkeypatch):
    """整份作业投影：含暂停项的病历另有规则执行失败时，三端都按失败优先，不计未执行。"""
    import app.routers.qc_sichuan as router
    from app.services.custom_qc_workspace_service import project_customer_safe_batch_job

    ref = "rec_" + "a" * 24
    pending = {**build_luxian_0609_pending_definition_result("LX0609-03-01-01"), "record_ref": ref}
    job = {"id": "synthetic-job", "status": "failed", "items": [pending],
           "failed_records": [{"record_ref": ref, "rule_id": "LX0609-04-01-01"}],
           "filters": {"rule_set_key": "luxian_0609_qc_v1",
                       "selected_rule_ids": ["LX0609-03-01-01", "LX0609-04-01-01"]},
           "summary": {"total_records": 1, "success_count": 0, "failed_count": 1,
                       "execution_status": "partial_failed"}}
    dto = project_customer_safe_batch_job(job, hmac_key="synthetic-test-only")
    monkeypatch.setattr(router, "customer_safe_projection_key", lambda: "synthetic-test-only")
    response = router._workspace_batch_response_item(job)
    na_ids, paused_ids, _ = classify_record_statuses({ref: {pending["status"]}})
    counts = _build_record_status_counts(
        total_records=1, issue_record_ids=set(), uncertain_record_ids=set(), data_gap_record_ids=set(),
        failed_record_ids={ref}, not_applicable_record_ids=na_ids, not_executed_record_ids=paused_ids,
    )
    assert (counts["failed"], counts["not_executed"], counts["compliant"]) == (1, 0, 0)
    for summary in (dto["summary"], response["summary"]):
        assert (summary["not_executed_records"], summary["not_applicable_records"],
                summary["compliant_records"]) == (0, 0, 0)


def test_status_index_reads_each_item_once_and_keeps_legacy_display_fallback():
    items = iter([
        {"record_id": "A", "status": "data_gap"},
        {"record_key": "B", "display_status": "technical_error_internal"},
        {"record_id": "C", "display_status": "data_quality_gap"},
        {"record_id": "D", "display_status": "rejected_by_system"},
    ])
    counts, statuses, display = _index_item_statuses(items, final=True)
    assert counts["technical_error"] == counts["not_applicable"] == 1
    assert counts["data_gap"] == 2
    assert statuses["A"] == {"data_gap"}
    assert display == {
        "data_quality_gap": {"A", "C"}, "technical_error_internal": {"B"}, "rejected_by_system": {"D"},
    }


def test_progress_final_and_retry_do_not_promote_suggestions_or_rejected_items():
    from app.services.qc_workspace.case_ledger import batch_status_summary

    for final in (False, True):
        suggestions = [
            {"status": "ai_suggested_compliant", "record_id": "A"},
            {"status": "ai_suggested_non_compliant", "record_id": "B"},
        ]
        batch = batch_status_summary(suggestions, [], 2, final=final)
        assert batch["uncertain_records"] == 2
        assert batch["compliant_records"] == batch["not_applicable_records"] == batch["issue_records"] == 0

        raw = [{"status": "non_compliant", "record_id": "A", "display_status": "rejected_by_system",
                "can_show_as_defect": False}]
        batch = batch_status_summary(raw, [], 1, final=final, postprocessed=True)
        assert batch["rejected_by_system_records"] == batch["status_breakdown"]["non_compliant"] == 1
        assert batch["issue_records"] == batch["compliant_records"] == batch["not_applicable_records"] == 0
