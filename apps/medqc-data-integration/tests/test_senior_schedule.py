from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from medqc_ingest.control.daily_followup import DailyFiles, DailyFollowups
from medqc_ingest.control.memory import MemoryJobRepository
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.profiles import FOUR_DOCUMENT_SCHEDULE_INTERFACES, ProfileCatalog

SENIOR = "clinical.public.senior_course_record"
UPSTREAM = "web.senior_course_record"
DAY = "2026-11-23"
NOW = datetime.fromisoformat("2026-11-24T01:00:00+08:00")


def config(tmp_path):
    return {
        "state_directory": str(tmp_path),
        "four_documents": True,
        "visit_index": {
            "business_institute": "B",
            "clinical_institute": "C",
            "first_discharge_day": DAY,
            "target": "isolated",
            "approval_ref": "FOUR-TEST",
        },
        "senior_directory_time": {"approval_ref": "SENIOR-TEST"},
    }


class Queue(MemoryJobRepository):
    def __init__(self, interfaces):
        super().__init__()
        self.published = [
            {
                "unit_id": str(uuid4()),
                "interface_name": name,
                "extract_batch": batch,
                "phase": "publish",
                "source_date": DAY,
                "status": "succeeded",
                "result": {"written": 0, "selected": 0},
            }
            for batch, name in enumerate(sorted(interfaces), 1)
        ]

    def latest_daily_cache_units(self, days, interfaces):
        return [
            u
            for u in self.published
            if u["source_date"] in days and u["interface_name"] in interfaces
        ]


def test_late_senior_receipt_creates_independent_jobs_for_seven_observations(tmp_path):
    from medqc_ingest.control.api import public_job

    queue = Queue(FOUR_DOCUMENT_SCHEDULE_INTERFACES | {UPSTREAM})
    senior = next(u for u in queue.published if u["interface_name"] == UPSTREAM)
    senior["status"] = "failed"
    files = DailyFiles.load(config(tmp_path))
    trigger = DailyFollowups(SimpleNamespace(tick=lambda _: {}), queue, files)
    trigger.tick(NOW)
    assert len(queue.list_jobs()) == 1
    senior["status"] = "succeeded"
    trigger.tick(NOW + timedelta(minutes=2))
    trigger.tick(NOW + timedelta(minutes=4))
    assert len(queue.list_jobs()) == 2
    requests = [j["request"] for j in queue.list_jobs() if j["request"]["interfaces"] == [SENIOR]]
    assert len(requests) == 1
    assert set(requests[0]["daily_dual_evidence"]["dependencies"]) == {"web.mr", UPSTREAM}
    report = public_job(next(j for j in queue.list_jobs() if j["request"] == requests[0]))
    assert report["request"]["observation_date"] == "2026-11-24"
    assert "created_at" in report and "daily_dual_evidence" not in report["request"]
    for offset in range(1, 8):
        trigger.tick(NOW + timedelta(days=offset))
    assert sum(j["request"]["interfaces"] == [SENIOR] for j in queue.list_jobs()) == 7


def test_senior_schedule_requires_own_approval_and_exact_upstream_scope(tmp_path):
    from medqc_ingest.control.admission import AdmissionService
    from medqc_ingest.control.models import Actor
    from medqc_ingest.control.scheduler import normalize_schedule_config

    cfg = config(tmp_path)
    for ref in ("", "has whitespace"):
        with pytest.raises(ControlError):
            DailyFiles.load(cfg | {"senior_directory_time": {"approval_ref": ref}})
    assert (
        DailyFiles.load(
            cfg | {"senior_directory_time": {"approval_ref": "FOUR-TEST"}}
        ).senior_approval_ref
        == "FOUR-TEST"
    )
    base = {"enabled": True, "ready": True}
    seven = FOUR_DOCUMENT_SCHEDULE_INTERFACES | {UPSTREAM}
    for scope in (seven, FOUR_DOCUMENT_SCHEDULE_INTERFACES):
        catalog = ProfileCatalog(
            {"accepted_manual": base | {"scheduled_interfaces": sorted(scope)}}
        )
        assert catalog.get("accepted_manual").scheduled_interfaces == scope
        admission = AdmissionService(catalog, MemoryJobRepository())
        schedule = {
            "frequency": "daily",
            "local_time": "03:00",
            "request": {
                "profile": "accepted_manual",
                "mode": "replay",
                "publish": True,
                "plan_version": 2,
                "interfaces": sorted(seven),
            },
        }
        actor = Actor("test", frozenset({"schedule"}))
        if scope == seven:
            accepted = normalize_schedule_config(schedule, admission, actor, NOW)
            assert accepted["request"]["interfaces"] == sorted(seven)
        else:
            with pytest.raises(ControlError, match="catalog_schedule"):
                normalize_schedule_config(schedule, admission, actor, NOW)
    with pytest.raises(ControlError):
        ProfileCatalog({"accepted_manual": base | {"scheduled_interfaces": [UPSTREAM]}})
    cfg.pop("senior_directory_time")
    queue = Queue(seven)
    DailyFollowups(SimpleNamespace(tick=lambda _: {}), queue, DailyFiles.load(cfg)).tick(NOW)
    assert all(j["request"]["interfaces"] != [SENIOR] for j in queue.list_jobs())


def test_worker_retries_failed_visits_with_current_bindings_and_preserves_counts(
    tmp_path, monkeypatch
):
    from medqc_ingest import senior_time_followup as worker
    from medqc_ingest.control.daily_followup import execute_daily
    from medqc_ingest.control.memory import safe_result as stored
    from medqc_ingest.control.runner import UnitFailure, safe_result
    from medqc_ingest.daily_dual_runner import PublishedRoster

    cfg = config(tmp_path)
    files = DailyFiles.load(cfg)
    queue = Queue({"web.mr", UPSTREAM})
    DailyFollowups(SimpleNamespace(tick=lambda _: {}), queue, files).tick(NOW)
    (job,) = queue.list_jobs()
    cases = {("B", "P", str(i)) for i in range(3)} | {("out-of-scope", "P", "1")}

    def settings(role):
        return SimpleNamespace(
            host="127.0.0.1", port=15432, database=f"delivery_{role}_abcdef123456"
        )

    binding = SimpleNamespace(
        enabled=True, ingest=settings("ingest"), cdm=settings("cdm"), source=None
    )
    with pytest.raises(ControlError, match="senior_directory_policy_changed"):
        execute_daily(
            job, DailyFiles.load(cfg | {"senior_directory_time": {"approval_ref": "NEW"}}), binding
        )
    monkeypatch.setattr(
        worker, "_published_roster", lambda *a, **kw: PublishedRoster(cases, 0, {}, {})
    )
    visits = []

    def reconcile(_binding, case, native, *, execute, approval_ref, index_policy):
        assert execute and approval_ref == "SENIOR-TEST"
        assert case[0] == "B"
        assert native == ("C", *case[1:]) and index_policy == files.visit_index
        visits.append((case, native))
        if case[-1] == "1" and visits.count((case, native)) == 1:
            raise ConnectionError("合成连接中断")
        ok = case[-1] == "0"
        return [], {
            "count": 1,
            "eligible": int(ok),
            "inserted": int(ok),
            "updated": 0,
            "invalidated": int(not ok),
            "unchanged": 0,
            "fallback": int(not ok),
            "pending_retry": 0,
            "reasons": {"binding_unconfirmed": int(not ok)},
            "binding_missing": int(case[-1] == "1"),
            "binding_conflicts": int(case[-1] == "2"),
            "evidence_sha256": "a" * 64,
        }

    monkeypatch.setattr(worker, "reconcile_visit", reconcile)
    with pytest.raises(UnitFailure) as exc:
        execute_daily(job, files, binding)
    partial = stored(safe_result(exc.value.result))["counts"]
    assert partial["senior_pending_retry"] == 1 and partial["senior_technical_failures"] == 1
    done = stored(safe_result(execute_daily(job, files, binding)))["counts"]
    assert done["senior_eligible"] == done["senior_inserted"] == 1
    assert done["senior_invalidated"] == done["senior_fallback_binding_unconfirmed"] == 2
    assert done["senior_binding_missing"] == done["senior_binding_conflicts"] == 1
    assert done["senior_pending_retry"] == 0 and len(visits) == 4
    assert visits.count((("B", "P", "0"), ("C", "P", "0"))) == 1
    assert visits.count((("B", "P", "2"), ("C", "P", "2"))) == 1
    assert execute_daily(job, files, binding) == {"counts": done}
    assert len(visits) == 4
