"""只用临时 PG 集群、合成诊断及真实抽取和发布。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
import test_delivery_postgres as pg
from test_phase1_postgres import Source, prepare, read, row, write

from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import IngestError, RunMode
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService

synthetic_pg = pg.synthetic_pg
databases = pg.databases


DAY = "2025-12-16"


def item(s, n, j=1, t=1, **kw):
    stamp = None if not t else f"2025-12-17 00:00:{t:02}"
    return dict(
        row(
            s,
            patient_id=f"P{n}",
            visit_id=f"V{n}",
            diagnosis_id=str(j),
            diagnosis_type="A",
            MainDiag_Flag="N",
            diagnosis_no=str(j),
            diagnosis_updatetime=stamp,
            last_modified_datetime=stamp,
            update_time=stamp,
        ),
        **kw,
    )


def extract(db, s, rows, day=DAY):
    return ExtractService(lambda: Source(rows), PostgresIngestRepository(db[0]), 500).run(
        s, day, RunMode.REPLAY, *explicit_window(day)
    )


def publish(db, s, r, day=DAY, **kw):
    return VersionedPublishService(
        PostgresIngestRepository(db[0]),
        PostgresCdmRepository(db[1]),
        revision="discharge-time-v1:delivery-1",
        **kw,
    ).run(s, source_date=date.fromisoformat(day), batch_ids=[r.batch_id])


def send(db, s, rows, day=DAY):
    r = extract(db, s, rows, day)
    p = publish(db, s, r, day)
    print(day, r.counts, p.written, p.diagnosis_counts)
    return r.counts, p


def test_mixed(databases):
    db, _ = databases
    s = prepare(db, "diagnosis")
    for offset, kind, expected in [
        (0, "duplicate", 100),
        (100, "tie", 99),
        (200, "invalid", 100),
        (300, "newer", 100),
    ]:
        batch = [item(s, n + offset) for n in range(100)]
        extra = {
            "duplicate": batch[0],
            "tie": dict(batch[0], diagnosis_type="B"),
            "invalid": dict(batch[0], diagnosis_id=" "),
            "newer": item(s, offset, t=2, diagnosis_type="B"),
        }[kind]
        counts, p = send(db, s, batch + [extra])
        assert p.written == expected
        assert counts.get("review_rows", 0) == {"tie": 2, "invalid": 1}.get(kind, 0)
    assert read(db[0], "select count(*) from cache_raw.replay_review") == [(3,)]
    assert read(db[1], "select count(*) from cdm.diagnosis") == [(399,)]


def test_versions(databases):
    db, _ = databases
    s = prepare(db, "diagnosis")
    a = item(s, 1, MainDiag_Flag="Y")
    b = item(s, 1, 2)
    assert send(db, s, [a, b, item(s, 2, t=None)])[1].written == 3
    x = item(s, 1, t=2)
    y = item(s, 1, 2, t=2, MainDiag_Flag="Y")
    conflict = dict(b, MainDiag_Flag="Y")
    counts, p = send(db, s, [x, conflict, item(s, 2, t=None, diagnosis_name="Z"), item(s, 3)])
    assert counts["diag_related"] == counts["diag_unknown"] == counts["diag_tie"] == 1
    assert p.written == 1
    assert send(db, s, [x, y])[1].written == 2
    assert send(db, s, [x, y])[1].written == 0
    late = item(s, 1, t=5)
    assert send(db, s, [late])[0]["diag_clock_only"] == 1
    for payload, reason in [
        (a, "diag_older"),
        (item(s, 1, t=4), "diag_older"),
        (item(s, 1, t=None), "diag_unknown"),
        (dict(a, last_modified_datetime="2025-12-19 01:00:00"), "diag_unknown"),
    ]:
        counts, p = send(db, s, [payload])
        assert counts[reason] == 1 and p.written == 0
    assert send(db, s, [])[1].written == 0
    assert send(db, s, [item(s, 1, 3)])[1].written == 1
    assert read(
        db[1],
        "select diagnosis_id,main_diag_flag from cdm.diagnosis where visit_id='V1' order by 1",
    ) == [("1", "N"), ("2", "Y"), ("3", "N")]
    assert read(db[0], "select count(*) from sync_delivery.revision") == [(8,)]
    assert read(db[0], "select count(*) from cache_raw.source_record_version") == [(8,)]
    assert read(db[0], "select count(*) from sync_delivery.current_revision") == [(5,)]
    assert read(db[0], "select count(*) from sync_delivery.key_owner") == [(5,)]
    assert read(db[1], "select count(*) from sync_delivery.receipt") == [(5,)]


def test_target_and_interrupt(databases):
    db, _ = databases
    s = prepare(db, "diagnosis")
    send(db, s, [item(s, 1)])
    write(db[1], "update cdm.diagnosis set diagnosis_type='external'")
    _, p = send(db, s, [item(s, 1, t=2), item(s, 2)])
    assert p.written == 1 and p.diagnosis_counts["diag_target"] == 1
    assert read(db[1], "select diagnosis_type from cdm.diagnosis where visit_id='V1'") == [
        ("external",)
    ]

    def cut(place):
        if place == "before_cdm_commit":
            raise RuntimeError("synthetic")

    r = extract(db, s, [item(s, 4)])
    with pytest.raises(RuntimeError):
        publish(db, s, r, fault=cut)
    assert publish(db, s, r).written == 1
    with ThreadPoolExecutor(2) as pool:

        def attempt(t):
            try:
                extract(db, s, [item(s, 4, t=t, diagnosis_no=str(t))])
            except IngestError as exc:
                assert exc.location == "extract_lock_busy"

        list(pool.map(attempt, [4, 3]))
    send(db, s, [item(s, 4, t=4, diagnosis_no="4")])
    send(db, s, [item(s, 4, t=3, diagnosis_no="3")])
    assert read(db[1], "select diagnosis_no from cdm.diagnosis where visit_id='V4'") == [("4",)]
    assert read(
        db[0],
        "select payload->>'diagnosis_no' from cache_raw.source_record "
        "where payload->>'visit_id'='V4'",
    ) == [("4",)]


def cases(s, stage):
    missing = {2: 6, 7: 14, 9: 11, 10: 4, 17: 16, 18: 16, 21: 12, 24: 5, 28: 10, 30: 17}
    rest = [n for n in range(2, 31) if n not in missing]
    nums = {1: 10, **{n: 12 + (idx < 6) for idx, n in enumerate(rest)}}
    if stage:
        nums.update(missing)
        nums[1] = 11
    values = []
    for n, v in nums.items():
        for j in range(1, v + 1):
            change = stage and n == 1 and j <= 9
            values.append(
                item(
                    s,
                    n,
                    j,
                    2 if change else 1,
                    diagnosis_type="B" if change and j <= 2 else "A",
                    MainDiag_Flag="Y" if j == (2 if change else 1) else "N",
                    discharge_condition="7" if change and j >= 3 else None,
                )
            )
    return values


def test_auto(databases, tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from test_full_cache_schedule import ACTOR, APPROVED, catalog, template
    from test_full_cache_schedule_postgres import control_database

    from medqc_ingest.control.admission import AdmissionService
    from medqc_ingest.control.diagnosis_followup import DiagnosisFollowups, configured
    from medqc_ingest.control.pipeline import PipelineBinding, PipelineExecutor
    from medqc_ingest.control.runner import JobRunner
    from medqc_ingest.control.scheduler import Scheduler, normalize_schedule_config
    from medqc_ingest.control.worker import WorkerSupervisor

    db, _ = databases
    s = prepare(db, "diagnosis")
    cat = catalog(APPROVED)
    queue, admin = control_database(SimpleNamespace(source=db[0]), tmp_path)
    calls = []

    class Feed(Source):
        def query(self, spec, arguments):
            calls.append(arguments)
            return super().query(spec, arguments)

    binding = PipelineBinding(
        SimpleNamespace(
            adapter="synthetic", host="127.0.0.1", port=1, namespace="test", user="synthetic"
        ),
        db[0],
        db[1],
        delivery_revision="discharge-time-v1:delivery-1",
    )
    executor = PipelineExecutor(
        cat,
        {"accepted_manual": binding},
        source_factory=lambda _: Feed(
            cases(s, 1) + ([dict(item(s, 1), diagnosis_id=None)] if len(calls) == 2 else [])
        ),
    )
    runner = JobRunner(queue, executor)
    clock = [datetime.fromisoformat(DAY + "T00:00:00+08:00")]
    admission = AdmissionService(cat, queue, clock=lambda: clock[0])
    config = normalize_schedule_config(
        {
            "frequency": "daily",
            "local_time": "02:30",
            "request": template(APPROVED),
            "window_days": 1,
        },
        admission,
        ACTOR,
        clock[0],
    )
    entry = queue.create_schedule(config, ACTOR.actor_id)
    queue.set_schedule_enabled(entry["schedule_id"], 1, True, ACTOR.actor_id)

    def scheduler():
        return Scheduler(queue, admission, clock=lambda: clock[0], verify_cache_day=lambda *_: None)

    monkeypatch.delenv("MEDQC_DIAGNOSIS_FOLLOWUP_FROM", raising=False)
    initial = scheduler()
    assert configured(initial, None) is initial

    def tick():
        return DiagnosisFollowups(scheduler(), queue, executor, date.fromisoformat(DAY), True).tick(
            clock[0]
        )

    def child(job_id, token):
        job = queue.get_job(job_id)
        result = runner.run(dict(job, lease_token=token))
        print(
            "worker",
            job["actor_id"][:23],
            job["request"]["start_date"],
            result,
            queue.units(job_id),
        )
        assert result["status"] == (
            "completed_with_source_limitations" if len(calls) == 3 else "succeeded"
        )
        return SimpleNamespace(poll=lambda: 0)

    def observe(k):
        raw = read(db[0], "select count(*) from cache_raw.source_record")[0][0]
        result = read(
            db[1],
            "select count(*),count(distinct visit_id),count(*) filter "
            "(where diagnosis_type='B' or discharge_condition='7') from cdm.diagnosis",
        )[0]
        print("AUTO", k, raw, *result)
        assert raw == result[0] and result == ((244, 20, 0) if k < 3 else (356, 30, 9))

    send(db, s, cases(s, 0))
    for k in range(1, 15):
        clock[0] = datetime.fromisoformat(DAY + "T04:01:00+08:00") + timedelta(days=k)
        if k == 3:
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda _: tick(), [1, 2]))
        tick()
        # 只消费本次研究的原出院日。其他日无模拟病人。
        for job in queue.list_jobs():
            if job["status"] == "queued" and job["request"]["start_date"] != DAY:
                queue.cancel(job["job_id"], ACTOR.actor_id)
        worker = WorkerSupervisor(queue, child, worker_id="probe")
        status = worker.tick()["status"]
        assert status == ("started" if k in (3, 7, 14) else "idle")
        tick()
        assert not any(j["status"] == "queued" for j in queue.list_jobs())
        observe(k)
    assert calls == [(DAY,)] * 3
    assert not read(db[0], "select * from sync_ops.sync_checkpoint")


def test_owner_and_storage(databases):
    db, _ = databases
    s = prepare(db, "diagnosis")
    send(db, s, [item(s, 1)])
    write(
        db[0],
        "update sync_delivery.key_owner set key_hash='bad' where interface_name='web.diagnosis'",
    )
    counts, p = send(db, s, [item(s, 1, t=3, diagnosis_no="9"), item(s, 2)])
    assert counts["diag_target"] == 1 and p.written == 1
    assert read(
        db[0],
        "select payload->>'diagnosis_no' from cache_raw.source_record "
        "where payload->>'visit_id'='V1'",
    ) == [("1",)]
    write(db[1], "alter table cdm.diagnosis add constraint simulated check (visit_id<>'V4')")
    r = extract(db, s, [item(s, 3), item(s, 4)])
    with pytest.raises(IngestError):
        publish(db, s, r)
    assert read(db[1], "select count(*) from cdm.diagnosis") == [(2,)]
    assert read(db[1], "select count(*) from sync_delivery.receipt") == [(2,)]


def test_closed_day_priority():
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from test_full_cache_schedule import ACTOR, APPROVED, catalog, template

    from medqc_ingest.control.admission import AdmissionService
    from medqc_ingest.control.diagnosis_followup import DiagnosisFollowups
    from medqc_ingest.control.memory import MemoryJobRepository
    from medqc_ingest.control.scheduler import Scheduler, normalize_schedule_config

    cat = catalog(APPROVED)
    clock = [datetime.fromisoformat(DAY + "T01:00:00+08:00")]
    queue = MemoryJobRepository(clock=lambda: clock[0])
    admission = AdmissionService(cat, queue, clock=lambda: clock[0])
    config = normalize_schedule_config(
        {
            "frequency": "daily",
            "local_time": "02:30",
            "request": template(APPROVED),
            "window_days": 1,
        },
        admission,
        ACTOR,
        clock[0],
    )
    schedule = queue.create_schedule(config, ACTOR.actor_id)
    queue.set_schedule_enabled(schedule["schedule_id"], 1, True, ACTOR.actor_id)
    scheduler = Scheduler(
        queue, admission, clock=lambda: clock[0], verify_cache_day=lambda *_: None
    )
    wrapper = DiagnosisFollowups(
        scheduler,
        queue,
        SimpleNamespace(catalog=cat, execution_identity=lambda _: "v1:" + "a" * 64),
        date.fromisoformat(DAY),
    )
    clock[0] = datetime.fromisoformat(DAY + "T02:30:00+08:00") + timedelta(days=1)
    wrapper.tick(clock[0])
    assert len(queue.list_jobs()) == 1
    assert len(queue.list_jobs()[0]["request"]["interfaces"]) == 40
    assert queue.list_jobs()[0]["request"]["start_date"] == DAY
    clock[0] += timedelta(days=3, hours=2)
    wrapper.tick(clock[0])
    jobs = [j for j in queue.list_jobs() if j["actor_id"].startswith("diagnosis-followup:")]
    assert sorted(j["request"]["start_date"] for j in jobs) == [DAY, "2025-12-17"]
    assert len(queue.claim("probe")["request"]["interfaces"]) == 40
