"""只用临时 PG 集群、合成诊断及真实抽取和发布。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
import test_delivery_postgres as pg
import test_primary_metadata_postgres as metadata
from test_phase1_postgres import Source, prepare, read, row, write

from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import IngestError, RunMode
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService

baseline_environment = metadata.baseline_environment
native = metadata.native
dual_environment = metadata.environment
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


def publish(db, s, r, day=DAY, operation_id=None, **kw):
    return VersionedPublishService(
        PostgresIngestRepository(db[0]),
        PostgresCdmRepository(db[1]),
        revision="discharge-time-v1:delivery-1",
        **kw,
    ).run(s, source_date=date.fromisoformat(day), batch_ids=[r.batch_id], operation_id=operation_id)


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


def timeline(s, k):
    data = [r for r in cases(s, k >= 3) if r["visit_id"] not in ("V1", "V30")]
    if k >= 5:
        data += [item(s, 30, j) for j in range(1, 18)]
    for j in range(1, 12 if k >= 3 else 11):
        changed = k >= 3 and 2 <= j <= 10
        kind = {1: "门急诊诊断", 2: "出院主诊断"}.get(j, "出院其他诊断")
        if changed:
            kind = {2: "入院诊断", 3: "出院主诊断"}.get(j, kind)
        data.append(
            item(
                s,
                1,
                j,
                2 if changed else 1,
                diagnosis_type=kind,
                MainDiag_Flag="Y" if j == 2 or j == 3 and changed else "N",
                discharge_condition="2" if j >= 3 and k >= 3 else None,
            )
        )
    if k > 7:
        data.append(item(s, 30, 18))
    return data


def check_values(binding, s, k):
    from medqc_ingest.domain import project_record

    expected = timeline(s, k)
    raw = read(
        binding.ingest,
        "select source_key_hash,payload from cache_raw.source_record where "
        "interface_name='web.diagnosis'",
    )
    versions = read(
        binding.ingest,
        "select "
        "r.source_key_hash,r.generation,r.payload,r.completed_at,c.generation,"
        "a.key_hash=sync_delivery.target_key_hash(r.payload,%s) "
        "from sync_delivery.revision r join sync_delivery.current_revision c "
        "using(interface_name,source_key_hash) join sync_delivery.key_owner a "
        "using(interface_name,source_key_hash) where r.interface_name='web.diagnosis' "
        "order by r.generation",
        (list(s.key_fields),),
    )
    receipts = dict(
        read(
            binding.cdm,
            "select source_key_hash,generation from sync_delivery.receipt where "
            "interface_name='web.diagnosis'",
        )
    )
    fields = s.publish.target_columns
    pk = s.publish.primary_key
    actual = [
        dict(zip(fields, row, strict=True))
        for row in read(binding.cdm, "select " + ",".join(fields) + " from cdm.diagnosis")
    ]

    def key(p):
        return tuple(p[x] for x in pk)

    targets = {key(r): r for r in actual}
    assert len(actual) == len(targets) == len(raw) == len(receipts) == len(expected)
    assert {key(r): r for _, r in raw} == {key(r): r for r in expected}
    history = {}
    for digest, gen, p, done, current, owner in versions:
        history.setdefault(key(p), []).append(p)
        assert owner is True and current == receipts[digest]
        if gen == current:
            assert targets[key(p)] == project_record(s, p, done)
            if k == 7 and p["visit_id"] == "V1":
                print(
                    "KEY", p["diagnosis_id"], gen, current, receipts[digest], len(history[key(p)])
                )
    assert len(versions) == len(expected) + (9 if k >= 3 else 0)
    for p in timeline(s, 1):
        assert history[key(p)][0] == p


def test_late_timeline(dual_environment, tmp_path):
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    import test_full_cache_schedule_postgres as fg

    from medqc_ingest.control.diagnosis_followup import NAME, PROFILE, DiagnosisFollowups
    from medqc_ingest.control.worker import WorkerSupervisor

    binding = fg.ready(dual_environment)
    specs = fg.AcceptedManualCatalog().get(PROFILE).specs
    interfaces = sorted(specs)
    catalog = fg.ProfileCatalog(
        {PROFILE: {"enabled": True, "ready": True, "scheduled_interfaces": interfaces}}
    )
    fg.prepare_sources(dual_environment, binding, specs)
    queue, control = fg.control_database(binding, tmp_path)
    clock = datetime.fromisoformat(DAY + "T02:30:00+08:00") + timedelta(days=1)
    admission = fg.AdmissionService(catalog, queue, clock=lambda: clock)
    actor = fg.Actor("synthetic-planner", frozenset({"schedule"}))
    cfg = fg.normalize_schedule_config(
        {
            "frequency": "daily",
            "local_time": "02:30",
            "window_days": 1,
            "request": {
                "profile": PROFILE,
                "interfaces": interfaces,
                "mode": "replay",
                "plan_version": 2,
                "publish": True,
            },
        },
        admission,
        actor,
        clock,
    )
    entry = queue.create_schedule(cfg, actor.actor_id)
    queue.set_schedule_enabled(entry["schedule_id"], 1, True, actor.actor_id)

    def due(dt):
        write(
            control,
            "UPDATE sync_control.schedule SET "
            "next_fire_at=%s,record_json=jsonb_set(record_json,'{next_fire_at}',to_jsonb(%s::text))",
            (dt, dt.isoformat()),
        )

    due(clock)
    calls = []

    class Feed(fg.DaySource):
        def query(self, spec, args):
            if spec.name == NAME:
                assert tuple(args) == (DAY,)
                calls.append(k)
                return Source(timeline(spec, k)).query(spec, args)
            return super().query(spec, args)

    runner = fg.schedule_runner(queue, catalog, binding, None, lambda _: Feed([]))

    def child(job_id, token):
        job = queue.get_job(job_id)
        result = runner.run(dict(job, lease_token=token))
        units = queue.units(job_id)
        assert result["status"] == "succeeded", [
            (u["phase"], u["result"]) for u in units if u["status"] == "failed"
        ]
        a, b = [u["result"] for u in units if u["interface_name"] == NAME]
        print(
            "FIRED",
            k,
            clock.isoformat(),
            job["created_at"],
            read(
                control,
                "SELECT record_json->>'started_at' FROM sync_control.job_attempt WHERE job_id=%s",
                (job_id,),
            )[0][0],
            job["request"]["start_date"],
            a["counts"],
            b["counts"],
            result["status"],
        )
        assert (b["counts"]["diag_insert"], b["counts"]["diag_update"]) == {
            1: (244, 0),
            3: (95, 9),
            7: (17, 0),
            14: (1, 0),
        }[k]
        return SimpleNamespace(poll=lambda: 0)

    for k in range(1, 15):
        clock = datetime.fromisoformat(
            DAY + ("T02:30:00+08:00" if k == 1 else "T04:05:00+08:00")
        ) + timedelta(days=k)
        # 模拟重启。D+7 04:00 暂停，04:05 恢复。其他出院日无合成材料。
        sched = fg.Scheduler(
            queue, admission, clock=lambda now=clock: now, verify_cache_day=lambda *_: None
        )

        def cycle(late=False, sched=sched, clock=clock):
            follow = DiagnosisFollowups(
                sched, queue, runner.executor, date.fromisoformat(DAY), late
            )
            follow.tick(clock)
            for job in queue.list_jobs():
                if job["status"] == "queued" and job["request"]["start_date"] != DAY:
                    queue.cancel(job["job_id"], actor.actor_id)
            worker = WorkerSupervisor(queue, child, worker_id="test")
            result = worker.tick()["status"]
            follow.tick(clock)
            assert not any(j["status"] == "queued" for j in queue.list_jobs())
            return result

        assert cycle() == ("started" if k in (1, 3, 7) else "idle")
        if k == 1:
            due(clock + timedelta(days=15))
        if k == 7:
            assert cycle() == "idle"
        day = 1 if k < 3 else 3 if k < 7 else 7
        check_values(binding, specs[NAME], day)
        print(
            "LATE",
            k,
            len(timeline(specs[NAME], k)),
            *read(binding.cdm, "select count(*),count(distinct visit_id) from cdm.diagnosis")[0],
        )
    assert calls == [1, 3, 7]
    assert cycle(True) == "started"
    check_values(binding, specs[NAME], 14)
    assert calls == [1, 3, 7, 14]


def test_association_sides(databases):
    db, _ = databases
    s = prepare(db, "diagnosis")

    def pair(n, t=1):
        return [
            item(s, n, j, t, MainDiag_Flag="Y" if j == (1 if t == 1 else 2) else "N")
            for j in (1, 2)
        ]

    def state(n, expected):
        for conn, query in [
            (
                db[0],
                "SELECT payload->>'MainDiag_Flag' FROM cache_raw.source_record WHERE "
                "payload->>'visit_id'=%s ORDER BY payload->>'diagnosis_id'",
            ),
            (
                db[1],
                "SELECT main_diag_flag FROM cdm.diagnosis WHERE visit_id=%s ORDER BY diagnosis_id",
            ),
        ]:
            assert [v for (v,) in read(conn, query, ("V" + str(n),))] == list(expected)

    assert (
        send(db, s, pair(1) + [item(s, 1, 3, MainDiag_Flag="Y", diagnosis_type="C")])[1].written
        == 3
    )
    a, b = pair(1, 3)
    for i, partial in enumerate(
        (
            [b],
            [a],
            [
                a,
                dict(
                    b,
                    **dict.fromkeys(
                        ("diagnosis_updatetime", "last_modified_datetime", "update_time")
                    ),
                ),
            ],
            [a, item(s, 1, 2, 1, MainDiag_Flag="Y")],
        )
    ):
        counts, pub = send(db, s, [*partial, item(s, 100 + i)])
        assert counts["diag_related"] >= 1 and pub.written == 1
        state(1, "YNY")
    assert send(db, s, [a, b])[1].written == 2
    state(1, "NYY")
    counts, pub = send(db, s, [item(s, 1, 1, 4, MainDiag_Flag="Y"), item(s, 1, 2, 2)])
    assert counts["diag_older"] == 1 and counts["diag_related"] == 1 and pub.written == 0
    state(1, "NYY")
    assert send(db, s, [item(s, 1, 1, 4, diagnosis_no="8")])[1].written == 1
    assert send(db, s, [])[1].written == 0
    state(1, "NYY")
    for n in range(2, 6):
        send(db, s, pair(n))
    write(
        db[0],
        "update sync_delivery.key_owner set key_hash='bad' where source_key_hash in (select "
        "source_key_hash from cache_raw.source_record where payload->>'visit_id'='V2' and "
        "payload->>'diagnosis_id'='1')",
    )
    assert send(db, s, pair(2, 2))[1].written == 0
    state(2, "YN")
    write(
        db[1],
        "update cdm.diagnosis set diagnosis_no='external' where visit_id='V3' and diagnosis_id='2'",
    )
    key = read(
        db[0],
        "select source_key_hash from cache_raw.source_record where payload->>'visit_id'='V4' "
        "and payload->>'diagnosis_id'='1'",
    )[0][0]
    write(
        db[1],
        "update sync_delivery.receipt set target_key_hash=%s where source_key_hash=%s",
        ("a" * 64, key),
    )
    for n in (3, 4):
        p = send(db, s, pair(n, 2))[1]
        assert p.written == 0 and p.diagnosis_counts["review_rows"] == 2
        assert read(
            db[1],
            "select main_diag_flag from cdm.diagnosis where visit_id=%s order by diagnosis_id",
            ("V" + str(n),),
        ) == [("Y",), ("N",)]
    assert read(db[0], "select count(*) from sync_delivery.pending where desired>acknowledged") == [
        (4,)
    ]
    r = extract(db, s, pair(5, 2))

    def cut(stage):
        if stage == "after_cdm_commit":
            raise RuntimeError("synthetic")

    from uuid import uuid4

    op = str(uuid4())
    with pytest.raises(RuntimeError):
        publish(db, s, r, fault=cut, operation_id=op)
    state(5, "NY")
    old = read(db[1], "select count(*) from sync_delivery.operation")
    publish(db, s, r, operation_id=op)
    assert old == read(db[1], "select count(*) from sync_delivery.operation")
    assert read(db[0], "select count(*) from sync_delivery.pending where desired>acknowledged") == [
        (4,)
    ]
    state(5, "NY")


@pytest.mark.parametrize(
    "failure",
    [
        "idempotency_conflict",
        "diagnosis_submit_busy",
        "binding_mismatch",
        "storage_unavailable",
        "main",
        "identity",
    ],
)
def test_followup_faults(failure, caplog):
    from datetime import datetime, timedelta
    from types import SimpleNamespace as NS

    from medqc_ingest.control.diagnosis_followup import (
        NAME,
        PROFILE,
        ControlError,
        DiagnosisFollowups,
    )
    from medqc_ingest.control.worker import WorkerSupervisor

    events = []
    now = datetime.fromisoformat("2025-12-23T04:05:00+08:00")

    def main(local):
        events.append("main")
        if failure == "main":
            raise ControlError("schedule_conflict", "main")
        return {}

    def submit(req, actor, token, source):
        period = int(actor.split(":")[1])
        events.append((period, req["start_date"]))
        if req["start_date"] == "2025-12-20":
            raise ControlError(failure, "control.submit", 409)
        return {"request": req, "source": source, "actor_id": actor, "status": "succeeded"}

    def identity(job):
        if failure == "identity":
            raise ControlError("configuration_error", "pipeline_binding")
        return "v1:" + "0" * 64

    repo = NS(
        list_schedules=lambda: [
            {
                "enabled": True,
                "config": {
                    "frequency": "daily",
                    "request": {"profile": PROFILE, "interfaces": [NAME]},
                },
            }
        ],
        submit=submit,
        claim=lambda *a: events.append("claim"),
        heartbeat=lambda *a: events.append("heartbeat") or True,
    )
    executor = NS(
        catalog={PROFILE: NS(full_cache_schedule=True, specs=[NAME])}, execution_identity=identity
    )

    def follow():
        return DiagnosisFollowups(NS(tick=main), repo, executor, date.fromisoformat(DAY))

    wrapper = follow()
    worker = WorkerSupervisor(
        repo, None, worker_id="test", scheduler=NS(tick=lambda: wrapper.tick(now))
    )
    if failure not in ("idempotency_conflict", "diagnosis_submit_busy"):
        with pytest.raises(ControlError) as exc:
            worker.tick()
        assert exc.value.code == {
            "identity": "configuration_error",
            "main": "schedule_conflict",
        }.get(failure, failure)
        assert "claim" not in events
        return
    assert worker.tick()["status"] == "idle"
    assert events == ["main", (3, "2025-12-19"), (3, "2025-12-20"), (7, DAY), "claim"]
    for seconds in [1, 2, 30, 32, 90, 100, 120]:
        wrapper.tick(now + timedelta(seconds=seconds))
    assert events.count((3, "2025-12-20")) == (3 if failure == "diagnosis_submit_busy" else 1)
    assert events.count((7, DAY)) == 1 and events.count((3, "2025-12-19")) == 1
    assert "day=2025-12-20" in caplog.text and "status=review" in caplog.text
    wrapper = follow()
    worker.process = NS(poll=lambda: None)
    worker.job = {"job_id": "test", "lease_token": "test"}
    worker.started_at = worker.clock()
    assert worker.tick()["status"] == "running" and "heartbeat" in events
    assert not worker.lease_lost


def test_followup_reuse():
    from datetime import datetime
    from types import SimpleNamespace as NS

    from medqc_ingest.control.diagnosis_followup import (
        NAME,
        PROFILE,
        ControlError,
        DiagnosisFollowups,
        scope,
    )
    from medqc_ingest.control.memory import MemoryJobRepository

    now = datetime.fromisoformat("2025-12-19T04:01:00+08:00")
    repo = MemoryJobRepository()
    repo.list_schedules = lambda: [
        {
            "enabled": True,
            "config": {"frequency": "daily", "request": {"profile": PROFILE, "interfaces": [NAME]}},
        }
    ]

    def tick(token="a"):
        ex = NS(
            catalog={PROFILE: NS(full_cache_schedule=True, specs=[NAME])},
            execution_identity=lambda job: "v1:" + token * 64,
        )
        DiagnosisFollowups(NS(tick=lambda local: {}), repo, ex, date.fromisoformat(DAY)).tick(now)

    tick()
    job = next(iter(repo.jobs.values()))
    job.update(status="failed", attempt_count=3)
    tick()
    assert len(repo.jobs) == 1 and job["attempt_count"] == 3 and repo.claim("test") is None
    with pytest.raises(ControlError, match="binding_mismatch"):
        tick("b")
    with pytest.raises(ControlError, match="idempotency_conflict"):
        repo.submit(scope("2025-12-17"), job["actor_id"], job["idempotency_key"], source="schedule")


def test_real_submission_lock(databases, tmp_path):
    from contextlib import closing
    from types import SimpleNamespace

    import psycopg2
    from test_full_cache_schedule_postgres import control_database

    from medqc_ingest.control.diagnosis_followup import ControlError, scope
    from medqc_ingest.control.postgres import _LOCK

    db, _ = databases
    queue, admin = control_database(SimpleNamespace(source=db[0]), tmp_path)

    def submit(t):
        actor = "diagnosis-followup:3:v1:" + t * 64
        return queue.submit(scope(DAY), actor, "schedule:" + actor + ":" + DAY, source="schedule")

    with closing(psycopg2.connect(**admin.connection_kwargs())) as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s,%s)", _LOCK)
        with pytest.raises(ControlError, match="diagnosis_submit_busy"):
            submit("a")
        conn.rollback()
    job = submit("a")
    assert submit("a")["job_id"] == job["job_id"]
    with pytest.raises(ControlError, match="binding_mismatch"):
        submit("b")
    assert len(queue.list_jobs()) == 1


def test_publish_lock_lifetime(databases, monkeypatch):
    """原控制连接保持打开，不能靠断开连接释放；检查重入次数和逆序清理。"""
    from uuid import uuid4

    db, _ = databases
    s = prepare(db, "diagnosis")
    r = extract(db, s, [item(s, 1)])
    op = str(uuid4())
    pub, ext = "publish:" + s.name, "extract:" + s.name
    cls = PostgresIngestRepository
    acquire, release, close = cls.acquire_lock, cls.release_lock, cls.close
    events, sessions = [], []

    def take(repo, key):
        ok = acquire(repo, key)
        if ok:
            events.append(("take", key))
        return ok

    def free(repo, key):
        events.append(("free", key))
        release(repo, key)

    def check(expected):
        assert events == expected
        assert len(sessions) == 1
        repo = sessions.pop()
        try:
            assert not read(
                db[0],
                "SELECT 1 FROM pg_locks WHERE locktype='advisory' AND pid=%s",
                (repo._control.get_backend_pid(),),
            )
            contender = cls(db[0])
            contender.connect_control()
            try:
                for key in (ext, pub):
                    assert acquire(contender, key)
                    release(contender, key)
            finally:
                close(contender)
        finally:
            close(repo)
        events.clear()

    def interrupt(place):
        if place == "before_cdm_commit":
            raise RuntimeError("cut")

    both = [("take", pub), ("take", ext)]
    normal = both + [("take", ext), ("free", ext)] + [("free", ext), ("free", pub)]
    with monkeypatch.context() as patch:
        patch.setattr(cls, "acquire_lock", take)
        patch.setattr(cls, "release_lock", free)
        patch.setattr(cls, "close", lambda repo: sessions.append(repo))
        with pytest.raises(RuntimeError, match="cut"):
            publish(db, s, r, fault=interrupt)
        check(normal)
        assert publish(db, s, r, operation_id=op).written == 1
        check(normal)
        assert publish(db, s, r, operation_id=op).confirmed_after_recovery == 1
        check(both + [("free", ext), ("free", pub)])
        holder = cls(db[0])
        holder.connect_control()
        try:
            for key, reason, expected in (
                (pub, "publish_lock_busy", []),
                (ext, "extract_lock_busy", [("take", pub), ("free", pub)]),
            ):
                assert acquire(holder, key)
                with pytest.raises(IngestError) as err:
                    publish(db, s, r)
                assert err.value.location == reason
                # 竞争者只能取得非冲突锁，持有方仍有自己的锁。
                assert events == expected
                loser = sessions.pop()
                try:
                    assert not acquire(loser, key)
                    if key == ext:
                        assert acquire(loser, pub)
                        release(loser, pub)
                finally:
                    close(loser)
                release(holder, key)
                events.clear()
        finally:
            close(holder)
    assert extract(db, s, [item(s, 1)]).counts["unchanged"] == 1


def test_publish_lock_contention(databases, monkeypatch):
    """在实际抽取、发布各自的临界区用独立连接竞争，不靠时延。"""
    db, _ = databases
    s = prepare(db, "diagnosis")
    r = extract(db, s, [item(s, 1)])
    events = []

    def compete(place):
        if place == "before_cdm_commit":
            with pytest.raises(IngestError) as exc:
                extract(db, s, [item(s, 2)])
            events.append(exc.value.location)
            other = PostgresIngestRepository(db[0])
            other.connect_control()
            try:
                assert other.acquire_lock("extract:web.mr")
                other.release_lock("extract:web.mr")
            finally:
                other.close()

    assert publish(db, s, r, fault=compete).written == 1

    def during_extract(self):
        with pytest.raises(IngestError) as exc:
            publish(db, s, r)
        events.append(exc.value.location)

    with monkeypatch.context() as patch:
        patch.setattr(Source, "open", during_extract)
        next_batch = extract(db, s, [item(s, 2)])
    assert events == ["extract_lock_busy", "extract_lock_busy"]
    assert publish(db, s, next_batch).written == 1


def test_publish_lock_cleanup(databases, monkeypatch):
    db, other = databases
    s = prepare(db, "diagnosis")
    r = extract(db, s, [item(s, 1)])
    events = []
    cls = PostgresIngestRepository
    release, close, target_close = cls.release_lock, cls.close, PostgresCdmRepository.close

    def fail_once(repo):
        repo.drop_publish_data = lambda: drop(repo)
        raise RuntimeError("cleanup")

    drop = cls.drop_publish_data

    def fail(repo):
        raise RuntimeError("cleanup")

    def free(repo, key):
        events.append(key)
        release(repo, key)

    def finish(repo):
        events.append("audit")
        close(repo)

    def finish_target(repo):
        events.append("target")
        target_close(repo)

    def interrupt(place):
        if place == "before_cdm_commit":
            raise ValueError("original")

    monkeypatch.setattr(cls, "release_lock", free)
    monkeypatch.setattr(cls, "close", finish)
    monkeypatch.setattr(PostgresCdmRepository, "close", finish_target)
    with monkeypatch.context() as patch:
        patch.setattr(cls, "drop_publish_data", fail_once)
        with pytest.raises(ValueError, match="original"):
            publish(db, s, r, fault=interrupt)
    assert events[-4:] == ["extract:" + s.name, "publish:" + s.name, "target", "audit"]
    events.clear()
    with monkeypatch.context() as patch:
        patch.setattr(PostgresCdmRepository, "begin", fail)
        with pytest.raises(RuntimeError, match="cleanup"):
            publish(db, other, r)
    assert events == ["publish:" + other.name, "target", "audit"]
