import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from medqc_ingest.control.accepted import PROFILE, AcceptedManualCatalog
from medqc_ingest.control.admission import AdmissionService
from medqc_ingest.control.memory import MemoryJobRepository
from medqc_ingest.control.models import Actor, ControlError
from medqc_ingest.control.pipeline import PipelineExecutor
from medqc_ingest.control.profiles import DAILY_CACHE_SCOPES, ProfileCatalog
from medqc_ingest.control.scheduler import Scheduler, normalize_schedule_config

APPROVAL = Path(__file__).resolve().parents[1] / "contracts/accepted-manual-approval.json"
APPROVED = frozenset(json.loads(APPROVAL.read_bytes())["interfaces"])
NOW = datetime.fromisoformat("2026-12-02T19:00:00+08:00")
ACTOR = Actor("operator", frozenset({"run", "schedule"}))


def catalog(interfaces):
    return ProfileCatalog(
        {PROFILE: {"enabled": True, "ready": True, "scheduled_interfaces": sorted(interfaces)}}
    )


def template(interfaces):
    return {
        "profile": PROFILE,
        "interfaces": sorted(interfaces),
        "mode": "replay",
        "publish": True,
        "plan_version": 2,
    }


def test_scheduler_expands_frozen_inventory_to_daily_extract_publish_pairs():
    directory = catalog(APPROVED)
    assert set(directory.get(PROFILE).specs) == APPROVED
    assert len(APPROVED) == 40
    clock = [NOW]
    repo = MemoryJobRepository(clock=lambda: clock[0])
    admission = AdmissionService(directory, repo, clock=lambda: clock[0])
    config = normalize_schedule_config(
        {"frequency": "daily", "local_time": "19:00", "request": template(APPROVED)},
        admission,
        ACTOR,
        NOW,
    )
    schedule = repo.create_schedule(config, ACTOR.actor_id)
    enabled = repo.set_schedule_enabled(schedule["schedule_id"], 1, True, ACTOR.actor_id)
    clock[0] = datetime.fromisoformat(enabled["next_fire_at"])
    scheduler = Scheduler(repo, admission, clock=lambda: clock[0], verify_cache_day=lambda *_: None)
    assert scheduler.tick()["enqueued"] == 1
    assert scheduler.tick()["enqueued"] == 0
    (job,) = repo.list_jobs()
    units = repo.units(job["job_id"])
    days = ["2026-12-02"]
    assert config["window_days"] == 1
    assert job["request"]["interfaces"] == sorted(APPROVED)
    assert [(u["interface_name"], u["source_date"], u["phase"]) for u in units] == [
        (name, day, phase)
        for name in sorted(APPROVED)
        for day in days
        for phase in ("extract", "publish")
    ]


def test_full_configuration_rejects_smaller_requests_at_admission_and_execution():
    directory = catalog(APPROVED)
    admission = AdmissionService(directory, MemoryJobRepository(), clock=lambda: NOW)
    executor = PipelineExecutor(directory, {})
    for scope in (*DAILY_CACHE_SCOPES, APPROVED - {"web.outpat_record"}):
        request = template(scope) | {"start_date": "2026-12-01", "end_date": "2026-12-01"}
        with pytest.raises(ControlError, match="scope|catalog_schedule"):
            admission.prepare(request, ACTOR, origin="schedule")
        unit = {"interface_name": "web.mr", "phase": "extract", "source_date": "2026-12-01"}
        with pytest.raises(ControlError, match="scope|catalog_schedule"):
            executor.execute({"request": request, "source": "schedule"}, unit)


def test_full_worker_checks_complete_days_and_membership_before_opening_bindings():
    directory = catalog(APPROVED)
    executor = PipelineExecutor(directory, {})
    request = AdmissionService(directory, MemoryJobRepository(), clock=lambda: NOW).prepare(
        template(APPROVED) | {"start_date": "2026-12-01", "end_date": "2026-12-01"},
        ACTOR,
        origin="schedule",
    )
    job = {"request": request, "source": "schedule", "job_id": str(uuid4())}
    unit = request["units"][0] | {"unit_id": str(uuid4())}
    # 正常排程通过范围及日期校验，随后才检查数据面绑定。
    with pytest.raises(ControlError, match="pipeline_binding"):
        executor.execute(job, unit)
    for bad_unit in (
        unit | {"interface_name": "web.mr_cost"},
        unit | {"phase": "publish", "source_date": None},
        unit | {"source_date": "2026-11-30"},
    ):
        with pytest.raises(ControlError, match="scope"):
            executor.execute(job, bad_unit)
    broken = job | {"request": request | {"units": request["units"][:-1]}}
    with pytest.raises(ControlError, match="scope"):
        executor.execute(broken, unit)


def test_full_schedule_rejects_weekly_and_multi_day_windows():
    directory = catalog(APPROVED)
    admission = AdmissionService(directory, MemoryJobRepository(), clock=lambda: NOW)
    config = {"frequency": "daily", "local_time": "19:00", "request": template(APPROVED)}
    for change in ({"window_days": 2}, {"frequency": "weekly", "weekday": 1}):
        with pytest.raises(ControlError):
            normalize_schedule_config(config | change, admission, ACTOR, NOW)
    request = template(APPROVED) | {"start_date": "2026-11-30", "end_date": "2026-12-01"}
    with pytest.raises(ControlError):
        admission.prepare(request, ACTOR, origin="schedule")
    # 即使通过手工受理生成完整的多日计划，也不能以 schedule 来源在 worker 执行。
    multi = admission.prepare(request, ACTOR, origin="manual")
    with pytest.raises(ControlError, match="scope"):
        PipelineExecutor(directory, {}).execute(
            {"request": multi, "source": "schedule"}, multi["units"][0]
        )


def test_partial_unknown_and_financial_configuration_never_grants_full_schedule():
    for scope in (APPROVED - {"web.mr"}, APPROVED | {"web.mr_cost"}, APPROVED | {"web.unknown"}):
        with pytest.raises(ControlError):
            catalog(scope)
    with pytest.raises(ControlError):
        AcceptedManualCatalog().validate(PROFILE, sorted(APPROVED), "replay", "schedule")
    directory = catalog(APPROVED)
    with pytest.raises(ControlError):
        directory.validate(PROFILE, ["web.mr"], "incremental", "manual")
    admission = AdmissionService(directory, MemoryJobRepository(), clock=lambda: NOW)
    assert admission.prepare(
        template({"web.mr"}) | {"start_date": "2026-12-01", "end_date": "2026-12-01"},
        ACTOR,
        origin="manual",
    )["interfaces"] == ["web.mr"]
