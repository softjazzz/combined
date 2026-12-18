"""专用 PG16：完整获准 Caché 定时发布后，分别执行四类 Clinical 补缺与查房目录复核。"""

import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import psycopg2
import pytest
from test_clinical_daily_postgres import FixedSource, read, write
from test_daily_dual_postgres import CASE, ready
from test_delivery_postgres import ROOT, _admission_fixture, databases, synthetic_pg  # noqa: F401
from test_primary_metadata_postgres import baseline_environment, native  # noqa: F401
from test_primary_metadata_postgres import environment as dual_environment  # noqa: F401
from test_senior_time_postgres import VIEW

from medqc_ingest.config import PassfilePostgresSettings, source_zone
from medqc_ingest.control.accepted import PROFILE, AcceptedManualCatalog
from medqc_ingest.control.admission import AdmissionService
from medqc_ingest.control.cache_day_proof import verify_cache_day
from medqc_ingest.control.daily_followup import SENIOR_INTERFACE, DailyFiles, DailyFollowups
from medqc_ingest.control.models import Actor
from medqc_ingest.control.pipeline import PipelineBinding, PipelineExecutor
from medqc_ingest.control.postgres import PostgresJobRepository
from medqc_ingest.control.primary_pilot import PilotBinding
from medqc_ingest.control.profiles import (
    FOUR_DOCUMENT_SCHEDULE_INTERFACES,
    SENIOR_CACHE_INTERFACES,
    ProfileCatalog,
)
from medqc_ingest.control.runner import JobRunner
from medqc_ingest.control.scheduler import Scheduler, normalize_schedule_config
from medqc_ingest.daily_dual_runner import INTERFACE
from medqc_ingest.delivery import contract_identity
from medqc_ingest.senior_time_preview import CLINICAL_CLOCK

EMPTY = {
    "web.daily_admission_record",
    "web.daily_death_record",
    "web.daily_course_record",
    "web.postsurg_firstcourse_record",
    "web.presurg_summary",
}
SENIOR_DAYS = {
    "senior||2": "2026-11-17",
    "senior||6": "2026-11-19",
    "senior||8": "2026-11-21",
    "senior||9": "2026-11-23",
}
OWNERS = {
    "daily_course_record": "clinical_standard_daily_ownership",
    "presurg_summary": "clinical_standard_presurg_summary_owner",
    "postsurg_firstcourse_record": "clinical_standard_postsurg_firstcourse_record_owner",
    "surgery_record": "clinical_standard_surgery_owner",
}


def control_database(binding, tmp_path):
    database = f"medqc_sync_control_acceptance_20991101{uuid4().int % 1_000_000:06}"
    with closing(psycopg2.connect(**binding.source.connection_kwargs())) as conn:
        conn.autocommit = True
        with conn.cursor() as q:
            q.execute(f"CREATE DATABASE {database}")
    admin = replace(binding.source, database=database)
    for migration in sorted((ROOT / "control_migrations").glob("*.sql")):
        write(admin, migration.read_text("utf-8"))
    write(admin, "GRANT USAGE ON SCHEMA sync_control TO synthetic_worker")
    write(
        admin, "GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control TO synthetic_worker"
    )
    passfile = tmp_path / "control.pgpass"
    passfile.write_text(f"127.0.0.1:{admin.port}:*:synthetic_worker:synthetic\n", encoding="ascii")
    cfg = PassfilePostgresSettings("127.0.0.1", admin.port, database, "synthetic_worker", passfile)
    return PostgresJobRepository(cfg), admin


def prepare_sources(settings, binding, specs):
    # 复用完整映射创建相同结构的合成 CDM；底册及四类文书已由共用夹具准备。
    for spec in specs.values():
        write(
            binding.ingest,
            "INSERT INTO sync_ops.source_interface(interface_name,procedure_name,argument_count,"
            "key_fields,publish_target) VALUES(%s,%s,%s,%s::jsonb,%s) ON CONFLICT DO NOTHING",
            (
                spec.name,
                spec.procedure,
                spec.argument_count,
                json.dumps(spec.key_fields),
                spec.publish_target,
            ),
        )
        if read(binding.cdm, "SELECT to_regclass(%s)", (spec.publish_target,)) == [(None,)]:
            _admission_fixture(settings, spec.publish.table)
    for name in (
        "clinical-standard-surgery.sql",
        "clinical-four-standard-isolated.sql",
        "senior-directory-time-formal.sql",
    ):
        write(binding.cdm, (ROOT / "candidate_setup" / name).read_text("utf-8"))
    for column in ("dept_name", "surgery_name", "surgeon", "anesthesia_method"):
        write(binding.cdm, f"ALTER TABLE cdm.surgery_record ADD COLUMN IF NOT EXISTS {column} text")
    write(
        binding.cdm,
        "ALTER TABLE cdm.postsurg_firstcourse_record ADD COLUMN record_datetime timestamp",
    )
    [(epoch,)] = read(binding.ingest, "SELECT epoch FROM sync_delivery.identity")
    for kind, contract in binding.contracts.items():
        spec = contract.spec
        write(
            binding.cdm,
            "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash) "
            "VALUES(%s,%s,%s)",
            (spec.name, epoch, contract_identity(spec, spec.evidence_version)),
        )
        native(settings, kind, "合成正文\n" + kind)
        if kind in {"presurg_summary", "postsurg_firstcourse_record"}:
            write(
                binding.source,
                f"UPDATE public.{kind} SET record_time=%s",
                ("2026-01-01T04:05:06.123456Z",),
            )
    write(
        binding.source,
        "CREATE SCHEMA cache; CREATE TABLE cache.clinical_patient_visit_cache_data "
        "(institute_id text,patient_id text,visit_id text);",
    )
    write(
        binding.source, "INSERT INTO cache.clinical_patient_visit_cache_data VALUES(%s,%s,%s)", CASE
    )
    write(
        binding.source,
        "CREATE TABLE public.senior_course_record (institute_id text,patient_id text,"
        "visit_id text,document_id text, record_content text,record_time timestamptz,"
        "is_deleted text,record_status text,last_modified_time timestamptz)",
    )
    for doc, day in SENIOR_DAYS.items():
        write(
            binding.source,
            "INSERT INTO public.senior_course_record VALUES(%s,%s,%s,%s,%s,%s)",
            (*CASE, doc, "合成查房", day + "T08:00:00+08:00"),
        )
    write(
        binding.cdm,
        "INSERT INTO cdm.daily_course_record(institute_id,patient_id,visit_id,"
        "document_id,record_content) VALUES('HISTORY','OLD','OLD','HIST','历史记录')",
    )
    if not read(binding.cdm, "SELECT 1 FROM pg_roles WHERE rolname='full_cache_test_reader'"):
        write(
            binding.cdm,
            "CREATE ROLE full_cache_test_reader LOGIN; "
            "ALTER ROLE full_cache_test_reader SET default_transaction_read_only=on",
        )
    for cfg, schemas in (
        (binding.source, "public"),
        (binding.ingest, "sync_delivery"),
        (binding.cdm, "cdm,sync_material,sync_delivery"),
    ):
        write(
            cfg,
            f"GRANT USAGE ON SCHEMA {schemas} TO full_cache_test_reader; "
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {schemas} TO full_cache_test_reader",
        )


class DaySource(FixedSource):
    """只替代医院 Caché 的源游标，逐接口记录原抽取器实传的业务日期。"""

    def __init__(self, calls):
        super().__init__([])
        self.calls = calls

    def query(self, spec, arguments):
        self.calls.append((spec.name, tuple(arguments)))
        row = dict.fromkeys(spec.source_columns)
        row.update(dict(zip(("institute_id", "patient_id", "visit_id"), CASE, strict=True)))
        for key in spec.key_fields:
            if row[key] is None:
                row[key] = "SYN-" + key
        row.update(
            record_content="合成 " + spec.name,
            recordcontent="合成 " + spec.name,
            test_item_id="SYN-test_item_id",
            document_id="SYN-document_id",
        )
        for k, v in {
            "order_id": "A^B+C",
            "anesthesia_method": "synthetic",
            "sample_datetime": "2025-01-01 01:02:03",
            "received_datetime": "2025-01-01 02:03:04",
        }.items():
            if (
                spec.name in {"web.exam_item_report", "web.anesthesia_record", "web.labtest_master"}
                and k in row
            ):
                row[k] = v
        self.rows = [] if spec.name in EMPTY else [row]
        if spec.name == "web.senior_course_record":
            # D1 只在日常病程有同号，保留其原提交日期。
            self.rows = [
                row | {"documentid": doc, "submitdatetime": "2026-11-15 09:20:00"}
                for doc in [*SENIOR_DAYS, "D1"]
            ]
        return super().query(spec, arguments)


def run_next(queue, runner):
    job = queue.claim("synthetic-full-cache")
    assert job and job["source"] == "schedule"
    outcome = runner.run(job)
    units = queue.units(job["job_id"])
    assert outcome["status"] == "succeeded", [
        (u["interface_name"], u["phase"], u["result"]) for u in units if u["status"] == "failed"
    ]
    assert all(u["status"] == "succeeded" for u in units)
    return job, units


def schedule_runner(queue, catalog, binding, files, source_factory, revision="SYNTHETIC_CACHE"):
    pilot = PilotBinding(
        True, "synthetic-full", binding.contracts, (), binding.source, binding.ingest, binding.cdm
    )
    return JobRunner(
        queue,
        PipelineExecutor(
            catalog,
            {
                PROFILE: PipelineBinding(
                    SimpleNamespace(
                        adapter="synthetic",
                        host="127.0.0.1",
                        port=1,
                        namespace="test",
                        user="synthetic",
                    ),
                    binding.ingest,
                    binding.cdm,
                    delivery_revision=revision,
                ),
                "clinical_primary_pilot": pilot,
                "daily_dual": files,
                "daily_dual_reverse": True,
                "periop_dual_reverse": True,
            },
            source_factory=source_factory,
        ),
    )


def read_documents(binding):
    source, ingest, cdm = (
        replace(cfg, user="full_cache_test_reader")
        for cfg in (binding.source, binding.ingest, binding.cdm)
    )
    assert all(
        read(cfg, "SHOW transaction_read_only") == [("on",)] for cfg in (source, ingest, cdm)
    )
    snapshots = []
    for kind, owner in OWNERS.items():
        column = "surgery_process" if kind == "surgery_record" else "record_content"
        [(body,)] = read(source, f"SELECT {column} FROM public.{kind} WHERE document_id='D1'")
        assert body.strip()
        [(key, generation, frozen)] = read(
            ingest,
            "SELECT source_key_hash,generation,"
            "(payload->>'source_payload')::jsonb FROM sync_delivery.revision "
            "WHERE interface_name=%s",
            (binding.contracts[kind].spec.name,),
        )
        assert dict(zip(frozen["columns"], frozen["values"], strict=True))[column] == body
        [(actual, stamp, s_version, o_version)] = read(
            cdm,
            f"SELECT s.{column},o.row_stamp,s.xmin::text,o.xmin::text FROM cdm.{kind} s "
            f"JOIN sync_material.{owner} o USING(institute_id,patient_id,visit_id,document_id) "
            "JOIN sync_delivery.receipt r USING(source_key_hash,generation,source_epoch) "
            "WHERE (s.institute_id,s.patient_id,s.visit_id,s.document_id)=(%s,%s,%s,'D1') "
            "AND o.source_key_hash=%s AND o.generation=%s AND r.interface_name=%s",
            (*CASE, key, generation, binding.contracts[kind].spec.name),
        )
        assert actual == body and stamp
        snapshots.append((kind, stamp, s_version, o_version))
    seniors = read(
        cdm,
        f"SELECT s.document_id,COALESCE((m.record_datetime AT TIME ZONE "
        "'Asia/Shanghai')::date,s.submit_datetime::date)::text,m.record_time_source,s.xmin::text "
        f"FROM cdm.senior_course_record s LEFT JOIN {VIEW} m "
        "USING(institute_id,patient_id,visit_id,document_id) ORDER BY s.document_id",
    )
    assert [(doc, day, origin) for doc, day, origin, _ in seniors] == [
        ("D1", "2026-11-15", None),
        *((doc, day, CLINICAL_CLOCK) for doc, day in sorted(SENIOR_DAYS.items())),
    ]
    return snapshots, seniors


@pytest.mark.parametrize("combined", [False, True])
def test_due_full_cache_schedule_runs_both_followups(
    dual_environment,
    tmp_path,
    combined,  # noqa: F811
):
    from medqc_ingest.control.accepted import UNIFIED_REVISION

    revision = UNIFIED_REVISION if combined else "baseline"
    approval = json.loads((ROOT / "contracts/accepted-manual-approval.json").read_text("utf-8"))
    interfaces = sorted(approval["interfaces"])
    specs = AcceptedManualCatalog(projection_revision=revision).get(PROFILE).specs
    assert set(specs) == set(interfaces) and len(interfaces) == 40
    catalog = ProfileCatalog(
        {
            PROFILE: {
                "enabled": True,
                "ready": True,
                "scheduled_interfaces": interfaces,
                "projection_revision": revision,
            }
        }
    )
    binding = ready(dual_environment)
    prepare_sources(dual_environment, binding, specs)
    delivery = "SYNTHETIC_CACHE"
    if combined:
        import upgrade_final as u
        from test_upgrade_final import daily
        from dataclasses import replace
        from medqc_ingest.repositories.postgres import PostgresCdmRepository

        delivery = u.DELIVERY
        old = u.specs(u.DISCHARGE_TIME_REVISION)
        for name in u.CHANGED:
            daily((binding.ingest, binding.cdm, None), old[name], [])
        with psycopg2.connect(**binding.cdm.connection_kwargs()) as conn, conn.cursor() as cur:
            repo = PostgresCdmRepository(None)
            repo._connection = conn
            epoch = read(binding.ingest, "SELECT epoch FROM sync_delivery.identity")[0][0]
            for name in old.keys() - set(u.CHANGED):
                spec = old[name]
                target = repo.prepare_target_contract(spec.publish)
                cur.execute(
                    "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash) "
                    "VALUES(%s,%s,%s)",
                    (name, epoch, contract_identity(replace(spec, publish=target), delivery)),
                )
        for filename in ("sf03-exam.sql", "sf03-lab.sql", "anesthesia-method.sql"):
            write(binding.cdm, (ROOT / "candidate_setup" / filename).read_text("utf8"))
        write(binding.cdm, "CREATE ROLE medqc_owner NOLOGIN")
        with (
            psycopg2.connect(**binding.ingest.connection_kwargs()) as ic,
            psycopg2.connect(**binding.cdm.connection_kwargs()) as cc,
            ic.cursor() as iq,
            cc.cursor() as cq,
        ):
            for cur, schemas in ((iq, "sync_delivery,cache_raw"), (cq, "sync_delivery,cdm")):
                cur.execute(f"GRANT USAGE ON SCHEMA {schemas} TO medqc_owner")
                cur.execute(
                    f"GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA {schemas} TO medqc_owner"
                )
                cur.execute("SET ROLE medqc_owner")
            assert len(u.transition(iq, cq, apply=True)) == 3
    queue, control = control_database(binding, tmp_path)
    admission = AdmissionService(catalog, queue)
    actor = Actor("synthetic-planner", frozenset({"schedule"}))
    config = normalize_schedule_config(
        {
            "frequency": "daily",
            "local_time": "00:05",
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
    )
    schedule = queue.create_schedule(config, actor.actor_id)
    active = queue.set_schedule_enabled(
        schedule["schedule_id"], schedule["version"], True, actor.actor_id
    )
    # 固定在最近一次已到期的计划时刻，源日期在真实抽取器的时钟下也已结束。
    # 这里只设置合成计划的时钟，作业和执行单元必须由 Scheduler 创建。
    due = datetime.fromisoformat(active["next_fire_at"]) - timedelta(days=1)
    write(
        control,
        "UPDATE sync_control.schedule SET next_fire_at=%s,record_json="
        "jsonb_set(record_json,'{next_fire_at}',to_jsonb(%s::text)) WHERE schedule_id=%s",
        (due, due.isoformat(), active["schedule_id"]),
    )
    day = (due.astimezone(source_zone("Asia/Shanghai")).date() - timedelta(days=1)).isoformat()
    scheduler = Scheduler(
        queue,
        AdmissionService(catalog, queue, clock=lambda: due),
        clock=lambda: due,
        verify_cache_day=lambda d, proofs: verify_cache_day(
            binding, d, proofs, approved_interfaces=interfaces
        ),
    )
    files = DailyFiles.load(
        {
            "state_directory": str(tmp_path),
            "four_documents": True,
            "visit_index": {
                "business_institute": CASE[0],
                "clinical_institute": CASE[0],
                "first_discharge_day": day,
                "target": "isolated",
                "approval_ref": "FOUR-TEST",
            },
            "senior_directory_time": {"approval_ref": "SENIOR-TEST"},
        }
    )
    followups = DailyFollowups(scheduler, queue, files)
    calls = []
    runner = schedule_runner(queue, catalog, binding, files, lambda _: DaySource(calls), delivery)
    historic = (
        "SELECT to_jsonb(s),xmin::text FROM cdm.daily_course_record s WHERE institute_id='HISTORY'"
    )
    before = read(binding.cdm, historic)
    assert len(before) == 1
    assert scheduler.tick(due - timedelta(seconds=1))["enqueued"] == 0
    fired = followups.tick(due)
    assert fired["enqueued"] == 1 and not fired["errors"] and len(queue.list_jobs()) == 1, fired
    main, units = run_next(queue, runner)
    assert fired["job_ids"] == [main["job_id"]]
    assert read(
        control,
        "SELECT job_id::text FROM sync_control.schedule_fire WHERE schedule_id=%s",
        (schedule["schedule_id"],),
    ) == [(main["job_id"],)]
    assert len(units) == 2 * len(interfaces) and {u["source_date"] for u in units} == {day}
    assert sorted(calls) == [(name, (day,) * specs[name].argument_count) for name in interfaces]
    results = {u["interface_name"]: u for u in units if u["phase"] == "publish"}
    expected = {
        name: 0
        if name in EMPTY
        else len(SENIOR_DAYS) + 1
        if name == "web.senior_course_record"
        else 1
        for name in interfaces
    }
    assert {name: u["result"]["written"] for name, u in results.items()} == expected
    ops = read(
        binding.cdm,
        "SELECT interface_name,operation_id::text,selected,written "
        "FROM sync_delivery.operation WHERE interface_name LIKE %s ORDER BY 1",
        ("web.%",),
    )
    if combined:
        now_ids = {r["unit_id"] for r in results.values()}
        assert [(n, a, b) for n, k, a, b in ops if k not in now_ids] == [
            (n, 0, 0) for n in u.CHANGED
        ]
        ops = [r for r in ops if r[1] in now_ids]
        assert read(binding.cdm, "SELECT order_id FROM cdm.exam_item_report") == [("A^B+C",)]
        assert read(binding.cdm, "SELECT anesthesia_method FROM cdm.anesthesia_record") == [
            ("synthetic",)
        ]
        assert read(
            binding.cdm,
            "SELECT sample_datetime::text,received_datetime::text FROM cdm.labtest_master",
        ) == [("2025-01-01 01:02:03", "2025-01-01 02:03:04")]
    assert ops == [
        (name, results[name]["unit_id"], expected[name], expected[name]) for name in interfaces
    ]
    receipts = dict(
        read(
            binding.cdm,
            "SELECT interface_name,count(*) FROM sync_delivery.receipt "
            "WHERE interface_name LIKE %s GROUP BY interface_name",
            ("web.%",),
        )
    )
    assert receipts == {k: v for k, v in expected.items() if v}
    assert read(binding.cdm, "SELECT order_id,record_content FROM cdm.inpat_drug_order") == [
        ("SYN-order_id", "合成 web.inpat_drug_order")
    ]
    followups.tick(due + timedelta(minutes=2))
    assert len(queue.list_jobs()) == 3
    for _ in range(2):
        job, (unit,) = run_next(queue, runner)
        (interface,) = job["request"]["interfaces"]
        plan = job["request"]["daily_dual_evidence"]
        assert job["request"]["start_date"] == day
        counts = unit["result"]["counts"]
        if interface == SENIOR_INTERFACE:
            deps = SENIOR_CACHE_INTERFACES
            assert (counts["senior_eligible"], counts["senior_fallback_cross_type_only"]) == (4, 1)
        else:
            assert interface == INTERFACE and counts["inserted"] == 4
            deps = FOUR_DOCUMENT_SCHEDULE_INTERFACES
        assert {k: v["operation"] for k, v in plan["dependencies"].items()} == {
            name: results[name]["unit_id"] for name in deps
        }
    state = read_documents(binding)
    jobs = {j["job_id"] for j in queue.list_jobs() if j["status"] == "succeeded"}
    assert len(jobs) == 3
    DailyFollowups(scheduler, queue, files).tick(due + timedelta(minutes=5))
    assert {j["job_id"] for j in queue.list_jobs()} == jobs and queue.claim("recheck") is None
    assert read_documents(binding) == state and read(binding.cdm, historic) == before
