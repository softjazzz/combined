"""手动复查先闭环，定时批次独立确认。只用内存 SQLite 与合成病例。"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.routers import running_qc_workspace as router
from app.services.running_qc_scheduled_pipeline import sync_running_batch_to_tracking_and_analytics
from tests.unit.test_running_qc_analytics_7day import INST, SRC
from tests.unit.test_running_qc_r3_architecture_consistency import (
    RULES_3, _bind_roster, _make_case_meta, _make_item, _setup_isolated_app,
)

RID, NAME, DOC = RULES_3[2][:3]
D1, D2, D3 = "2026-12-28", "2026-12-29", "2026-12-30"
MANUAL_AT = f"{D1}T16:15:00+08:00"


def _result(code, obj=""):
    return _make_item(
        inst=INST, pid="P01", vid="V01", rule_id=RID, rule_name=NAME,
        source_doc=DOC, state=code, conclusion=f"模拟结果 {code}", issue_object_key=obj,
    )


@pytest.fixture
def scene(monkeypatch):
    engine, factory, tracking, store, app, _actor = _setup_isolated_app(monkeypatch)
    roster = {d: [_make_case_meta(pid="P01", vid="V01", name="模拟甲", qc_date=d)] for d in (D1, D2, D3)}
    _bind_roster(app, roster)

    def run(day, code, *, obj="", trial=False, mode="scheduled"):
        case = roster[day][0]
        if trial:
            case = {**case, "is_trial": True, "verified_inpatient": False, "roster_status": "HIGH"}
        return sync_running_batch_to_tracking_and_analytics(
            factory, run_key=f"{mode}-{day}-{trial}", source_id=SRC, institute_id=INST,
            trigger_mode=mode,
            qc_date=day, evaluation_cutoff=f"{day}T00:00:00+08:00",
            evaluated_rule_ids=[RID], frozen_cases=[case], items=[_result(code, obj)] if code else [],
            failed_records=[] if code else [{**case, "error": "timeout"}],
            tracking_service=tracking, snapshot_store=store,
        )

    def issues(run):
        with factory() as session:
            _, table = store._tables(session)
            return session.execute(select(table).where(table.c.run_id == run["run_id"])).mappings().all()

    async def evaluate(*args, **kwargs):
        return [_result("S01")]

    monkeypatch.setattr(router, "_evaluate_single_running_case", evaluate)
    try:
        with TestClient(app) as client:
            def manual():
                response = client.post("/api/v1/qc/running/jobs/manual", json={
                    "source_id": SRC, "request_id": "sim-closure-001",
                    "record_refs": [{"institute_id": INST, "patient_id": "P01", "visit_id": "V01"}],
                    "rule_ids": [RID], "evaluation_cutoff": MANUAL_AT,
                })
                assert response.status_code == 200, response.text
                assert response.json()["data"]["completed_count"] == 1

            def overview(day, **kwargs):
                return client.get("/api/v1/qc/running/analytics/dashboard", params={
                    "source_id": SRC, "qc_date": day, "cohort_mode": "formal", **kwargs,
                }).json()["data"]["overview"]

            yield run, issues, manual, overview
    finally:
        engine.dispose()


@pytest.mark.parametrize("obj", ["", "event-1"])
def test_manual_closure_confirmed_once_with_original_time_and_frozen_day(scene, obj):
    run, issues, manual, overview = scene
    first = run(D1, "S02", obj=obj)
    original, = issues(first)
    manual()
    manual()
    assert overview(D1)["today_rectified_issues"] == 0
    second = run(D2, "S01")
    assert second["counts"]["rectified_issues"] == 1
    assert run(D2, "S01")["idempotent_replay"]
    confirmed, = issues(second)
    assert confirmed["track_id"] == original["track_id"]
    assert confirmed["first_seen_date"] == D1
    assert confirmed["rectified_at"] == MANUAL_AT
    assert confirmed["issue_state"] == "rectified"
    assert confirmed["business_status_code"] == "S01"
    assert overview(D2)["today_rectified_issues"] == 1
    assert run(D3, "S01")["counts"]["rectified_issues"] == 0
    assert overview(D3, preset="custom", start_date=D1, end_date=D3)["range_summary"]["range_rectified_issues"] == 1
    assert issues(first) == [original]


@pytest.mark.parametrize("code", ["S04", "S07", None])
def test_unproven_or_failed_batch_cannot_report_manual_closure(scene, code):
    run, issues, manual, overview = scene
    run(D1, "S02")
    manual()
    assert run(D2, code)["counts"]["rectified_issues"] == 0
    assert run(D3, "S01")["counts"]["rectified_issues"] == 1


def test_scheduled_only_closes_once(scene):
    run, issues, manual, overview = scene
    run(D1, "S02")
    second = run(D2, "S01")
    assert second["counts"]["rectified_issues"] == 1
    assert issues(second)[0]["rectified_at"] == f"{D2}T00:00:00+08:00"
    assert run(D3, "S01")["counts"]["rectified_issues"] == 0


def test_trial_does_not_confirm_formal_manual_closure(scene):
    run, issues, manual, overview = scene
    run(D1, "S02")
    manual()
    assert run(D2, "S01", trial=True)["counts"]["rectified_issues"] == 0
    assert run(D3, "S01")["counts"]["rectified_issues"] == 1


def test_manual_only_defect_cannot_inflate_scheduled_rectification(scene):
    run, issues, manual, overview = scene
    run(D1, "S02", mode="manual")
    manual()
    assert run(D2, "S01")["counts"]["rectified_issues"] == 0
    assert overview(D2)["today_rectified_issues"] == 0
