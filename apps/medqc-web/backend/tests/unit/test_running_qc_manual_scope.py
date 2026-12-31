"""手动复查与凌晨任务范围一致性，纯合成数据，SQLite 内存库。"""
import pytest
from fastapi.testclient import TestClient

from app.routers import running_qc_workspace as router
from app.services.running_qc_manual_scope import index_scheduled_scopes, project_manual_feedback
from app.services.running_qc_rules import (
    RUNNING_EXECUTABLE_RULE_IDS,
    RUNNING_PHASE1_ADAPTED_RULE_IDS,
    RUNNING_TERMINAL_ONLY_RULE_IDS,
)
from app.services.running_qc_scheduled_pipeline import sync_running_batch_to_tracking_and_analytics
from tests.unit.test_running_qc_analytics_7day import INST, SRC
from tests.unit.test_running_qc_r3_architecture_consistency import (
    _bind_roster,
    _make_case_meta,
    _make_item,
    _setup_isolated_app,
)

DAY = "2026-12-30"
CUTOFF = f"{DAY}T00:00:00+08:00"
MANUAL = "/api/v1/qc/running/jobs/manual"
ALL = RUNNING_EXECUTABLE_RULE_IDS


def _item(ref, rule_id, status):
    return _make_item(
        inst=ref["institute_id"], pid=ref["patient_id"], vid=ref["visit_id"],
        rule_id=rule_id, rule_name="模拟核验", source_doc="模拟材料", state=status, conclusion="模拟",
    )


@pytest.mark.parametrize("restricted", [False, True])
def test_scheduled_scope_counts_replay_and_explicit_subset(monkeypatch, restricted):
    actor = {
        "id": "u-qc-scope", "username": "syn_qc_scope", "role": "admin", "roles": ["admin"],
        "is_demo_account": restricted, "demo_capabilities": {"full_business_access": True},
    }
    engine, factory, tracking, store, app, _ = _setup_isolated_app(monkeypatch, user=actor)
    try:
        case = _make_case_meta(pid="P1", vid="V1", name="模拟甲", qc_date=DAY)
        other = _make_case_meta(pid="P2", vid="V2", name="模拟乙", qc_date=DAY)
        _bind_roster(app, {DAY: [case, other]})
        sync_running_batch_to_tracking_and_analytics(
            factory, run_key="scheduled-scope", source_id=SRC, institute_id=INST, qc_date=DAY,
            evaluation_cutoff=CUTOFF, data_cutoff_time=CUTOFF, trigger_mode="scheduled",
            batch_job_id="scheduled-scope", evaluated_rule_ids=ALL, frozen_cases=[case],
            items=[_item(case, r, "S01") for r in ALL], failed_records=[],
            tracking_service=tracking, snapshot_store=store,
        )
        calls = []

        async def _evaluate(case, *, rule_ids, **kwargs):
            ids = tuple(rule_ids) if rule_ids else RUNNING_PHASE1_ADAPTED_RULE_IDS
            calls.append(ids)
            codes = {ALL[0]: "S07", ALL[1]: "S04", ALL[2]: "S04"}
            return [_item(case.ref.as_dict(), r, codes.get(r, "S01")) for r in ids]

        monkeypatch.setattr(router, "_evaluate_single_running_case", _evaluate)
        ref = {"institute_id": INST, "patient_id": "P1", "visit_id": "V1"}
        payload = {
            "source_id": SRC, "request_id": "scope-default", "record_refs": [ref],
            "evaluation_cutoff": f"{DAY}T10:00:00+08:00",
        }
        with TestClient(app) as client:
            for replay in (False, True):
                data = client.post(MANUAL, json=payload).json()["data"]
                assert data["idempotent_replay"] is replay
                assert len(calls) == 1 and set(calls[0]) == set(ALL)
                assert data["status"] == "completed" and data["error_count"] == 0
                row = data["executed_cases"][0]
                assert row["rule_scope_source"] == "scheduled" and row["original_rule_count"] == 40
                assert data["results"] == [row]
                assert row["technical_error_labels"] == (None if restricted else ["模拟核验"])
                records = client.get("/api/v1/qc/running/records", params={"source_id": SRC, "qc_date": DAY})
                latest = next(r for r in records.json()["data"]["items"] if r["visit_id"] == "V1")
                for view in (data, row, latest["latest_valid_recheck"]):
                    assert view["evaluated_rule_count"] == 40 and view["uncovered_rule_count"] == 0
                    assert view["technical_error_rule_count"] == (None if restricted else 1)
                    assert view["data_gap_rule_count"] == (None if restricted else 2)

            subset = {**payload, "request_id": "scope-subset", "rule_ids": [ALL[-1]]}
            data = client.post(MANUAL, json=subset).json()["data"]
            assert calls[-1] == (ALL[-1],)
            assert data["executed_cases"][0]["rule_scope_source"] == "explicit"
            assert data["uncovered_rule_count"] == 39 and data["evaluated_rule_count"] == 1
            blocked = {**payload, "request_id": "scope-terminal", "rule_ids": [RUNNING_TERMINAL_ONLY_RULE_IDS[0]]}
            assert client.post(MANUAL, json=blocked).status_code == 422
            assert len(calls) == 2
            unknown = {
                **payload, "request_id": "scope-no-history",
                "record_refs": [{**ref, "patient_id": "P2", "visit_id": "V2"}],
            }
            data = client.post(MANUAL, json=unknown).json()["data"]
            assert calls[-1] == RUNNING_PHASE1_ADAPTED_RULE_IDS
            assert data["uncovered_rule_count"] is None
            assert data["executed_cases"][0]["rule_scope_source"] == "default"
    finally:
        engine.dispose()


def test_only_inherit_same_source_case_day_and_cohort_in_mixed_batches():
    tri = (INST, "PX", "VX")
    case = {
        "institute_id": INST, "patient_id": "PX", "visit_id": "VX", "qc_status": "completed",
        "is_trial": False, "evaluation_cutoff": CUTOFF, "rule_outcomes": [{"rule_id": ALL[1]}],
    }
    trial = {**case, "is_trial": True, "rule_outcomes": [{"rule_id": ALL[2]}]}
    invalid = {**case, "rule_outcomes": [{"rule_id": ALL[3]}]}
    batch = {
        "trigger_mode": "scheduled", "source_id": SRC, "institute_id": INST, "is_trial": False,
        "task_status": "partial_failed", "qc_date": DAY, "evaluation_cutoff": CUTOFF,
        "summary": {"case_snapshots": [case, trial]}, "id": "valid",
    }
    mismatches = [
        {"trigger_mode": "manual"}, {"source_id": "SRC2"}, {"institute_id": "OTHER"},
        {"task_status": "failed"}, {"qc_date": "2026-12-31"},
    ]
    wrong_cases = [
        {**invalid, **change} for change in (
            {"institute_id": "OTHER"}, {"patient_id": "OTHER"}, {"visit_id": "OTHER"},
            {"source_id": "OTHER"}, {"is_trial": None}, {"qc_status": "failed"},
            {"evaluation_cutoff": f"{DAY}T13:00:00+08:00"}, {"evaluated_rule_count": 40},
        )
    ]
    runs = [batch, {**batch, "summary": {"case_snapshots": wrong_cases}}]
    runs.extend({**batch, **change} for change in mismatches)
    index = index_scheduled_scopes(runs, SRC, {tri})
    assert [ids for _, ids in index[tri, False]] == [(ALL[1],)]
    assert [ids for _, ids in index[tri, True]] == [(ALL[2],)]


def test_multi_case_rule_receipt_excludes_task_failures_and_never_invents_legacy_counts():
    row = {
        "evaluated_rule_count": 40, "uncovered_rule_count": 0,
        "data_gap_rule_count": 2, "technical_error_rule_count": 1,
    }
    payload = {
        "completed_count": 2, "error_count": 1, "status": "partial_failed",
        "executed_cases": [row, {**row, "evaluated_rule_count": 24, "uncovered_rule_count": 16}],
    }
    projected = project_manual_feedback(payload, restricted=False)
    assert projected["evaluated_rule_count"] == 64 and projected["uncovered_rule_count"] == 16
    assert projected["data_gap_rule_count"] == 4 and projected["technical_error_rule_count"] == 2
    assert projected["status"] == "partial_failed" and projected["error_count"] == 1
    legacy = project_manual_feedback({**payload, "executed_cases": [row, {}]}, restricted=False)
    assert legacy["technical_error_rule_count"] is None and legacy["uncovered_rule_count"] is None
