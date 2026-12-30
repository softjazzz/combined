"""合成住院快照，不接生产、正式评分或模型服务。"""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core.settings import get_settings
from app.services.case_identity import CaseRef
from app.services.running_qc import (
    DOCUMENTS,
    evaluate_trial,
    load_trial_case,
    trial_view,
)

REF = CaseRef("DEMO_HOST", "DEMO_P", "DEMO_V")
AT = "2026-04-10T16:00:00+08:00"
START = "2026-04-10T08:00:00+08:00"


def sample(status="HIGH", admission=START, complete=False):
    row = dict(
        **REF.as_dict(),
        status=status,
        native=["CLINICAL", "P", "V"],
        verified_inpatient=False,
        checked_at=AT,
        admission_at=admission,
        admission_precision="second",
        materials=[],
        coverage={
            "clinical": {
                "last_seen": AT,
                "completeness": "complete" if complete else "partial",
                "through": AT if complete else None,
                "complete_sources": sorted(DOCUMENTS),
            }
        },
    )
    return {"contract": "clinical_roster_v1", "as_of": AT, "rows": [row]}


def add(snap, kind, **fields):
    row = snap["rows"][0]
    m = dict(
        native=list(row["native"]),
        key=kind,
        source="clinical",
        kind=kind,
        at=START,
        seen=AT,
        state="active",
        version=1,
        data=fields,
    )
    row["materials"].append(m)
    return m


class Offline:
    async def generate(self, *args, **kwargs):
        raise AssertionError("network disabled")


def test_visible_activity_cannot_prove_completeness():
    snap = sample()
    add(snap, "admit", department="演示内科")
    checks = load_trial_case(snap, REF).schedule()
    assert [r["phase"] for r in checks] == ["need_document"] * 3 + ["need_coverage"] + [
        "not_due"
    ] * 3
    assert checks[3]["due"] == AT
    assert checks[-1]["due"] == "2026-04-13T08:00:00+08:00"
    assert all("code" not in c for c in checks)
    snap["rows"][0]["admission_precision"] = "day"
    assert all(
        r["phase"] == "need_clock" for r in load_trial_case(snap, REF).schedule()[3:]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["OUT", "LEAVING", "POSSIBLE", "CONFLICT", "NEW"])
async def test_only_high_can_evaluate(status):
    case = load_trial_case(sample(status), REF)
    assert not trial_view(case)["formal"]
    assert all(item["phase"] != "ready" for item in case.schedule())
    with pytest.raises(ValueError):
        await evaluate_trial(case, llm_client=None, settings=None)


@pytest.mark.parametrize(
    "patch",
    [
        {"native": ["CLINICAL", "P", "other"]},
        {"seen": "2026-04-10T16:00:01+08:00"},
        {"at": "2026-04-11T16:00:00+08:00"},
        {"state": "deleted"},
        {"data": {"patient_id": "other"}},
        {"kind": "discharge_record"},
    ],
)
def test_refuse_foreign_late_invalid_and_discharge(patch):
    snap = sample()
    add(snap, "admission_record", document_id="doc").update(patch)
    with pytest.raises(ValueError):
        load_trial_case(snap, REF)


def test_duplicate_identity_and_version():
    snap = sample()
    snap["rows"].append(dict(snap["rows"][0], visit_id="other"))
    with pytest.raises(ValueError):
        load_trial_case(snap, REF)
    snap = sample()
    for _ in range(2):
        add(snap, "admission_record", document_id="doc")
    with pytest.raises(ValueError):
        load_trial_case(snap, REF)


@pytest.mark.asyncio
async def test_same_day_deadline_uses_frozen_second_and_full_coverage_only():
    snap = sample(complete=True)
    case = load_trial_case(snap, REF)
    checks = await evaluate_trial(case, llm_client=Offline(), settings=get_settings())
    assert checks[3]["code"] == "S02"
    assert all("code" not in r for r in checks[:3] + checks[4:])
    snap["rows"][0]["coverage"]["clinical"]["through"] = "2026-04-10T15:59:59+08:00"
    assert load_trial_case(snap, REF).schedule()[3]["phase"] == "need_coverage"
    early = sample(admission="2026-04-10T08:00:01+08:00", complete=True)
    assert load_trial_case(early, REF).schedule()[3]["phase"] == "not_due"


@pytest.mark.asyncio
async def test_real_native_copy_rule_no_raw_material_or_score_in_trial():
    snap = sample()
    body = "于入院前数天开始出现轻微不适，休息后稍好，今日再次反复出现，自行来院检查。"
    add(snap, "admission_record", document_id="a", history_of_present_illness=body)
    add(snap, "first_course_record", document_id="f", case_characteristic=body)
    case = load_trial_case(snap, REF)
    checks = await evaluate_trial(case, llm_client=Offline(), settings=get_settings())
    assert checks[2]["code"] == "S02"
    assert checks[3]["phase"] == "need_coverage"
    view = trial_view(case, checks)
    assert all(
        key not in str(view)
        for key in (body, REF.patient_id, "score", "native", "materials")
    )


@pytest.mark.asyncio
async def test_inspection_separate_from_formal_scene_and_stale_snapshot(monkeypatch):
    from app.routers import qc_sichuan as api
    from app.services import saved_result_access
    from app.services.ward_assistant import access

    record = dict(**REF.as_dict(), qc_scope="unknown", qc_admission_datetime=START)
    roster = sample()
    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                running_roster_reader=lambda source, ref: deepcopy(roster)
            )
        )
    )
    user = {"id": "u", "roles": ["admin"]}
    payload = api.RunningInspectionRequest(**REF.as_dict(), source_id="test_source")
    monkeypatch.setattr(
        access, "resolve_request_clinical_source_id", lambda *_: "test_source"
    )
    monkeypatch.setattr(access, "authorize_ward_case", lambda *a, **kw: None)
    monkeypatch.setattr(
        saved_result_access, "saved_result_institute_scope", lambda _: REF.institute_id
    )
    monkeypatch.setattr(api, "_is_confirmed_issues_only_viewer", lambda _: False)
    monkeypatch.setattr(
        api,
        "_sichuan_workspace_service",
        lambda **kw: SimpleNamespace(
            collect_records_for_admission=lambda **kw: (
                [record],
                [{"code": "case_scene_unknown"}],
            )
        ),
    )
    res = (await api.inspect_running_record(req, payload, user))["data"]
    assert res["formal"] is False and res["status"] == "HIGH"
    payload.evaluate_snapshot = START
    with pytest.raises(HTTPException) as exc:
        await api.inspect_running_record(req, payload, user)
    assert exc.value.status_code == 409

    async def service():
        return SimpleNamespace(adjudicator_client=Offline())

    monkeypatch.setattr(api, "get_qc_service", service)
    payload.evaluate_snapshot = AT
    body = "于入院前数天开始出现轻微不适，休息后稍好，今日再次反复出现，自行来院检查。"
    add(roster, "admission_record", document_id="a", history_of_present_illness=body)
    add(roster, "first_course_record", document_id="f", case_characteristic=body)
    result = (await api.inspect_running_record(req, payload, user))["data"]
    assert result["checks"][2]["code"] == "S02"
    assert result["formal"] is False
    reads = iter((roster, sample(status="OUT")))
    req.app.state.running_roster_reader = lambda *_: next(reads)
    with pytest.raises(HTTPException) as exc:
        await api.inspect_running_record(req, payload, user)
    assert exc.value.status_code == 409
    payload.evaluate_snapshot = None
    record["qc_discharge_datetime"] = AT
    assert (await api.inspect_running_record(req, payload, user))["data"][
        "status"
    ] == "BLOCKED"
    record["patient_id"] = "foreign"
    with pytest.raises(HTTPException) as exc:
        await api.inspect_running_record(req, payload, user)
    assert exc.value.status_code == 404
