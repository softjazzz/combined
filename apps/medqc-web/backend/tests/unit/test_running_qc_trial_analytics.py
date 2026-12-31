"""纯试评三日、混合批次和授权范围的统计回归，仅使用合成病例及内存数据库。"""

import pytest
from openpyxl import load_workbook

from app.services.running_qc_analytics import RunningQCAnalyticsService, select_official_daily_batches
from app.services.running_qc_analytics_export import render_running_qc_analytics_workbook
from app.services.running_qc_scheduled_pipeline import sync_running_batch_to_tracking_and_analytics
from tests.unit.test_running_qc_analytics_7day import INST, SRC, _build_env
from tests.unit.test_running_qc_r3_architecture_consistency import RULES_3, _make_case_meta, _make_item

DAYS = ["2026-12-28", "2026-12-29", "2026-12-30"]
SCOPE = dict(source_id=SRC, institute_id=INST, scope_filter=lambda _: True, restricted_viewer=False)


@pytest.fixture
def memory():
    engine, factory = _build_env()
    try:
        yield factory, RunningQCAnalyticsService(factory)
    finally:
        engine.dispose()


def _seed(factory, day, *, mixed=False):
    cases, items = [], []
    for pid in (["T", "F"] if mixed else ["T"]):
        vid = f"SIM-{pid}"
        cases.append(_make_case_meta(pid=pid, vid=vid, name="合成", qc_date=day, trial=pid == "T"))
        for (rule_id, name, doc, *_), state in zip(RULES_3, ["S01", "S02", "S03"]):
            items.append(_make_item(
                inst=INST, pid=pid, vid=vid, rule_id=rule_id, rule_name=name,
                source_doc=doc, state=state, conclusion="合成",
            ))
    sync_running_batch_to_tracking_and_analytics(
        factory, run_key=f"trial-test-{day}", source_id=SRC, institute_id=INST,
        qc_date=day, evaluation_cutoff=f"{day}T00:00:00+08:00", trigger_mode="scheduled",
        batch_job_id=f"batch-{day}", evaluated_rule_ids=[r[0] for r in RULES_3],
        frozen_cases=cases, items=items,
    )


def test_trial_days_visible_without_formal_counts_or_export_label(memory):
    factory, analytics = memory
    for day in DAYS:
        _seed(factory, day)
    tasks = analytics.list_task_records(**SCOPE)
    assert (tasks["official_date_count"], tasks["trial_date_count"]) == (0, 3)
    assert len(tasks["items"]) == 3
    for task in tasks["items"]:
        assert task["cohort_mode"] == task["batch_role"] == "trial"
        assert task["included_in_trial_stats"] and not task["included_in_official_stats"]
        assert task["official_run_id"] is None
        one = analytics.build_analytics_dashboard(**SCOPE, cohort_mode="trial", qc_date=task["qc_date"])
        assert one["scope"]["representative_run_id"] == task["id"]
        assert one["overview"]["should_qc_cases"] == 1
    period = dict(start_date=DAYS[0], end_date=DAYS[-1], preset="custom")
    formal = analytics.build_analytics_dashboard(**SCOPE, **period)
    assert formal["scope"]["official_run_id"] is None
    assert formal["overview"]["days_with_data"] == formal["overview"]["should_qc_cases"] == 0
    assert formal["overview"]["rule_returned_count"] is None
    assert formal["trial_isolation"]["trial_case_count"] == 1
    trial = analytics.build_analytics_dashboard(**SCOPE, **period, cohort_mode="trial")
    assert trial["scope"]["official_run_id"] is None
    assert [d["qc_date"] for d in trial["trends"]["daily_series"]] == DAYS
    overview = trial["overview"]
    assert overview["days_with_data"] == 3
    assert overview["rule_decided_count"] == 2 and overview["rule_returned_count"] == 3
    assert overview["rule_decided_rate"] == 0.6667
    stream = render_running_qc_analytics_workbook(
        dashboard=trial, new_issues=[], persisting_issues=[], rectified_issues=[],
        unverifiable_issues=[], abnormal_cases=[],
    )
    wb = load_workbook(stream)
    rows = {r[0]: r for r in wb.worksheets[0].values}
    assert rows["合规或确认缺陷占比"][1] == "66.67%"
    assert rows["冻结评价截止时刻"][3] == f"试评批次编号：{trial['scope']['representative_run_id']}"
    assert wb.worksheets[1]["A1"].value == "试评序号"


def test_mixed_day_uses_only_authorized_cohort_and_hides_redacted_rate(memory):
    factory, analytics = memory
    _seed(factory, DAYS[0], mixed=True)
    all_tasks = analytics.list_task_records(**SCOPE)
    assert all_tasks["trial_date_count"] == all_tasks["official_date_count"] == 1
    assert all_tasks["items"][0]["batch_role_label"] == "每日混合批次"
    for trial in (True, False):
        actor = {
            **SCOPE, "restricted_viewer": True,
            "scope_filter": lambda c: c.get("patient_id") == ("T" if trial else "F"),
        }
        tasks = analytics.list_task_records(**actor, is_scoped_actor=True)
        item = tasks["items"][0]
        assert item["included_in_trial_stats"] is trial
        assert item["included_in_official_stats"] is not trial
        assert (item["official_run_id"] is None) is trial
        dashboard = analytics.build_analytics_dashboard(**actor, cohort_mode=item["cohort_mode"])
        assert dashboard["overview"]["should_qc_cases"] == 1
        assert dashboard["overview"]["rule_decided_count"] is None
        assert dashboard["overview"]["rule_returned_count"] is None
        assert dashboard["overview"]["rule_decided_rate"] is None


def test_trial_manual_and_retry_never_count_as_formal():
    base = dict(qc_date=DAYS[0], is_trial=True, task_status="completed",
                trigger_mode="scheduled", summary={"batch_role": "official"})
    days, tasks = select_official_daily_batches([
        dict(base, id="trial"), dict(base, id="retry", task_status="failed"),
        dict(base, id="manual", trigger_mode="manual"),
    ])
    assert days[DAYS[0]]["id"] == "trial"
    assert {t["batch_role"] for t in tasks} == {"trial", "supplemental", "retry"}
    assert all(t["official_run_id"] is None and not t["included_in_official_stats"] for t in tasks)
    assert sum(t["included_in_trial_stats"] for t in tasks) == 1
    assert all(t["related_run_id"] == "trial" for t in tasks if t["id"] != "trial")


def test_rule_counts_exclude_not_executed_and_preserve_unknown(memory):
    _, analytics = memory
    def compute(**case):
        return analytics._compute_single_day_metrics(DAYS[0], [case], [], restricted_viewer=False)

    assert compute(rule_breakdown_available=False)["rule_returned_count"] is None
    empty = compute(not_executed_rule_count=10)
    assert empty["rule_returned_count"] == empty["rule_decided_count"] == 0
    assert empty["rule_decided_rate"] is None
    totals = compute(
        compliant_rule_count=4, confirmed_issue_rule_count=1,
        not_applicable_rule_count=2, data_gap_rule_count=1,
        manual_review_rule_count=1, not_due_rule_count=1, technical_error_rule_count=2,
        not_executed_rule_count=3,
    )
    assert totals["rule_returned_count"] == 12
    assert totals["rule_decided_count"] == 5
    assert totals["rule_decided_rate"] == 0.4167
