"""用原 Caché 抽取发布入口验证隔离 PG16 中的双向顺序。"""

from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_clinical_daily_postgres import read, write
from test_clinical_primary_postgres import DAY, FixedSource
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401
from test_frozen_replay_postgres import extraction
from test_primary_metadata_postgres import baseline_environment  # noqa: F401
from test_primary_metadata_postgres import environment as dual_environment  # noqa: F401
from test_record_lifecycle_postgres import contracts, frozen, publish

from medqc_ingest import daily_dual, daily_dual_locked, primary_store
from medqc_ingest.config import source_zone
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import IngestError, RunMode
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService

CASE = ("NATIVE", "00001", "0002")


def ready(settings, *, reverse_setup=True):
    ingest, cdm, source = settings
    setup = ROOT / "candidate_setup"
    write(cdm, (setup / "clinical-standard-daily-isolated.sql").read_text(encoding="utf8"))
    if reverse_setup:
        write(cdm, (setup / "clinical-daily-dual-isolated.sql").read_text(encoding="utf8"))
    write(cdm, "INSERT INTO cdm.mr(institute_id,patient_id,visit_id) VALUES(%s,%s,%s)", CASE)
    return SimpleNamespace(ingest=ingest, cdm=cdm, source=source, contracts=contracts())


def cache(
    binding,
    doc,
    body,
    *,
    date_text="2026-01-01 12:05:06",
    fault=lambda _: None,
    operation=None,
    batch=None,
    require_reverse=False,
    kind=daily_dual.KIND,
    require_periop_reverse=False,
):
    spec = primary_store.cache_spec(kind)
    values = dict.fromkeys(spec.source_columns)
    values.update(dict(zip(("institute_id", "patient_id", "visit_id"), CASE, strict=True)))
    values.update(document_id=doc, record_content=body)
    if "record_datetime" in values:
        values["record_datetime"] = date_text
    if batch is None:
        start = datetime.combine(DAY, time.min, source_zone("Asia/Shanghai"))
        batch = (
            ExtractService(
                lambda: FixedSource([values]),
                PostgresIngestRepository(binding.ingest),
                1,
            )
            .run(spec, DAY.isoformat(), RunMode.REPLAY, start, start + timedelta(days=1))
            .batch_id
        )
    return VersionedPublishService(
        PostgresIngestRepository(binding.ingest),
        PostgresCdmRepository(binding.cdm),
        revision="SYNTHETIC_CACHE",
        daily_clinical_contract=binding.contracts[daily_dual.KIND],
        require_daily_cache_guard=require_reverse,
        require_periop_cache_guard=require_periop_reverse,
        fault=fault,
    ).run(spec, source_date=DAY, batch_ids=[batch], operation_id=operation or str(uuid4()))


def clinical(settings, binding, docs, *, times=None):
    c = binding.contracts[daily_dual.KIND]
    snapshot = frozen(c, docs)
    offset = c.columns.index("record_time")
    rows = []
    document_offset = c.columns.index("document_id")
    for row in snapshot.rows:
        default_time = datetime(2026, 1, 1, 4, 5, 6, tzinfo=timezone.utc)
        record_time = (times or {}).get(row[document_offset], default_time)
        encoded = {"$type": "datetime", "iso": record_time.isoformat()}
        rows.append((*row[:offset], encoded, *row[offset + 1 :]))
    batch, scope = extraction(settings, c, replace(snapshot, rows=tuple(rows)))
    publish(settings, c, batch, scope)


def rows(binding):
    return read(
        binding.cdm,
        "SELECT document_id,record_content FROM cdm.daily_course_record ORDER BY document_id",
    )


def test_reverse_only_blocks_cache_publish_without_setup(dual_environment):  # noqa: F811
    binding = ready(dual_environment, reverse_setup=False)
    with pytest.raises(IngestError, match="daily_cache_guard_missing"):
        cache(binding, "CACHE", "晚到正文", require_reverse=True)
    assert rows(binding) == []
    assert read(
        binding.cdm,
        "SELECT count(*) FROM sync_delivery.receipt WHERE interface_name=%s",
        (daily_dual.CACHE,),
    ) == [(0,)]


def test_formal_setup_rejects_isolated_database(dual_environment):  # noqa: F811
    import psycopg2

    _, target, _ = dual_environment
    setup = ROOT / "candidate_setup"
    formal = (setup / "clinical-daily-dual-formal.sql").read_text(encoding="utf8")
    # 正式与隔离只在入口校验上有差别，表和索引使用同一结构。
    for name in ("clinical-standard-daily-isolated.sql", "clinical-daily-dual-isolated.sql"):
        isolated = (setup / name).read_text(encoding="utf8")
        assert isolated.split("$$;\n", 1)[1].removesuffix("COMMIT;\n") in formal
    with pytest.raises(psycopg2.Error, match="daily_dual_formal_target"):
        write(target, formal)
    assert read(target, "SELECT to_regclass(%s)", (daily_dual.CACHE_EVENTS,)) == [(None,)]


def test_locked_batch_preserves_cache_rolls_back_then_recovers_committed_result(dual_environment):  # noqa: F811
    binding = ready(dual_environment)
    assert cache(binding, "CACHE", "既有病程").written == 1
    docs = (("ONE", "住院病程甲", "0", None), ("TWO", "住院病程乙", "0", None))
    clinical(dual_environment, binding, docs)
    members = []
    for document, body, _, _ in docs:
        result = daily_dual.reconcile_member(binding, CASE, CASE, document, execute=True)
        assert result["action"] == "inserted"
        keys = (*CASE, document)
        [(stamp,)] = read(
            binding.cdm,
            f"SELECT row_stamp FROM {daily_dual.OWNER} WHERE document_id=%s",
            (document,),
        )
        members.append(
            daily_dual_locked.Member(
                keys,
                keys,
                result["publication"]["source_key_hash"],
                result["generation"],
                result["pin"],
                result["publication"]["activation"],
                daily_dual.body_sha(body),
                stamp,
            )
        )

    for table in (daily_dual.TARGET, daily_dual.OWNER, daily_dual.AUDIT):
        write(binding.cdm, f"DELETE FROM {table} WHERE document_id IN ('ONE','TWO')")
    write(
        binding.cdm,
        "GRANT USAGE ON SCHEMA cdm,sync_material,sync_delivery TO synthetic_worker; "
        "GRANT SELECT ON ALL TABLES IN SCHEMA cdm,sync_material,sync_delivery TO synthetic_worker; "
        f"GRANT INSERT ON {daily_dual.TARGET},{daily_dual.OWNER},{daily_dual.AUDIT},"
        f"{daily_dual.BINDING} TO synthetic_worker",
    )
    restricted = replace(binding.cdm, user="synthetic_worker")
    writer = SimpleNamespace(ingest=binding.ingest, cdm=restricted, contracts=binding.contracts)
    apply = daily_dual_locked._reconcile
    approval = "synthetic-locked-test"
    assert apply(writer, members, execute=False, approval=None) == {"would_insert": 2}
    assert rows(binding) == [("CACHE", "既有病程")]

    bad_version = [members[0], replace(members[1], generation=members[1].generation + 1)]
    with pytest.raises(IngestError, match="daily_locked_current_version"):
        apply(writer, bad_version, execute=True, approval=approval)
    bad_stamp = [members[0], replace(members[1], ownership_row_stamp="0" * 64)]
    with pytest.raises(IngestError, match="daily_locked_ownership_fingerprint"):
        apply(writer, bad_stamp, execute=True, approval=approval)
    assert rows(binding) == [("CACHE", "既有病程")]
    assert read(binding.cdm, f"SELECT count(*) FROM {daily_dual.OWNER}") == [(0,)]
    assert read(binding.cdm, f"SELECT count(*) FROM {daily_dual.AUDIT}") == [(0,)]

    assert apply(writer, members, execute=True, approval=approval) == {"inserted": 2}
    # 模拟提交已成功、调用端未收到结果。
    assert apply(writer, members, execute=True, approval=approval) == {"unchanged": 2}
    assert apply(writer, members, execute=False, approval=None) == {"unchanged": 2}
    assert rows(binding) == [("CACHE", "既有病程"), ("ONE", "住院病程甲"), ("TWO", "住院病程乙")]
    assert read(binding.cdm, f"SELECT count(*) FROM {daily_dual.OWNER}") == [(2,)]
    assert read(binding.cdm, f"SELECT count(*) FROM {daily_dual.AUDIT}") == [(2,)]


@pytest.mark.parametrize("reverse", (False, True))
@pytest.mark.parametrize("same_id", (False, True))
def test_real_cache_delivery_only_one_row_both_orders_and_both_receipts(
    dual_environment,  # noqa: F811
    reverse,
    same_id,
):
    binding = ready(dual_environment)
    cl, ca = "CL", "CL" if same_id else "CA"
    text = "同一份实际书写的病程\n逐字比对"
    if not reverse:
        assert cache(binding, ca, text).written == 1
    clinical(dual_environment, binding, [(cl, text, "0", None)])
    initial = daily_dual.reconcile_member(binding, CASE, CASE, cl, execute=True)
    assert initial["action"] == ("inserted" if reverse else "duplicate"), initial
    if reverse:
        assert cache(binding, ca, text).written == 1
        assert read(binding.cdm, "SELECT action FROM sync_material.daily_dual_cache_event") == [
            ("promoted",)
        ]
    repeat = daily_dual.reconcile_member(binding, CASE, CASE, cl, execute=True)
    assert repeat["action"] == "duplicate", repeat
    assert rows(binding) == [(ca, text)]
    assert read(
        binding.cdm,
        "SELECT count(*) FROM sync_delivery.receipt "
        "WHERE interface_name LIKE '%%daily_course_record'",
    ) == [(2,)]
    assert read(binding.cdm, "SELECT count(*) FROM " + daily_dual.OWNER) == [(0,)]


def test_same_id_conflict_keeps_cache_then_continues_other_members(dual_environment):  # noqa: F811
    binding = ready(dual_environment)
    cache(binding, "HIT", "既有Caché")
    clinical(
        dual_environment,  # noqa: F811
        binding,
        [("HIT", "不同Clinical", "0", None), ("NEW", "其他正常病程", "0", None)],
    )
    assert (
        daily_dual.reconcile_member(binding, CASE, CASE, "HIT", execute=True)["action"]
        == "conflict"
    )
    assert (
        daily_dual.reconcile_member(binding, CASE, CASE, "NEW", execute=True)["action"]
        == "inserted"
    )
    assert rows(binding) == [("HIT", "既有Caché"), ("NEW", "其他正常病程")]


def test_owned_update_then_current_hold_cannot_revive_old_version(dual_environment):  # noqa: F811
    binding = ready(dual_environment)
    clinical(dual_environment, binding, [("CL", "初版", "0", None)])
    first = daily_dual.reconcile_member(binding, CASE, CASE, "CL", execute=True)
    assert first["action"] == "inserted"
    assert (
        daily_dual.reconcile_member(binding, CASE, CASE, "CL", execute=True)["action"]
        == "unchanged"
    )
    clinical(dual_environment, binding, [("CL", "新版", "0", None)])
    assert (
        daily_dual.reconcile_member(binding, CASE, CASE, "CL", execute=True)["action"] == "updated"
    )
    clinical(dual_environment, binding, [("CL", "新版待核", "0", "待核")])
    assert (
        daily_dual.reconcile_member(binding, CASE, CASE, "CL", execute=True)["action"]
        == "held_withdrawn"
    )
    assert (
        daily_dual.reconcile_member(binding, CASE, CASE, "CL", execute=True, pin=first["pin"])[
            "reason"
        ]
        == "frozen_version_not_current"
    )
    assert rows(binding) == []


@pytest.mark.parametrize(
    "with_reverse_conflict, reverse_only, four_documents, single_day_trial, indexed",
    [
        (False, False, False, False, False),
        (True, False, False, False, False),
        (False, True, False, False, False),
        (True, True, False, False, False),
        (False, False, True, False, False),
        (False, False, True, True, False),
        (False, False, True, False, "isolated"),
        (False, False, True, False, "formal"),
    ],
    ids=[
        "daily",
        "daily-conflict",
        "reverse-only",
        "reverse-only-conflict",
        "four-documents",
        "four-single-day",
        "four-scheduled-visit-index",
        "four-scheduled-formal-on-isolated-pg",
    ],
)
def test_daily_schedule_publishes_cache_and_enqueues_clinical(
    dual_environment,  # noqa: F811
    synthetic_pg,  # noqa: F811
    tmp_path,
    with_reverse_conflict,
    reverse_only,
    four_documents,
    single_day_trial,
    indexed,
    monkeypatch,
    capsys,
):
    from contextlib import closing

    import psycopg2
    from test_primary_metadata_postgres import native

    from medqc_ingest.config import PassfilePostgresSettings
    from medqc_ingest.control.admission import AdmissionService
    from medqc_ingest.control.daily_followup import DailyFiles, DailyFollowups
    from medqc_ingest.control.models import Actor
    from medqc_ingest.control.pipeline import PipelineBinding, PipelineExecutor
    from medqc_ingest.control.postgres import PostgresJobRepository
    from medqc_ingest.control.primary_pilot import PilotBinding
    from medqc_ingest.control.profiles import FOUR_DOCUMENT_CACHE_INTERFACES, ProfileCatalog
    from medqc_ingest.control.runner import JobRunner
    from medqc_ingest.control.scheduler import Scheduler, normalize_schedule_config

    binding = ready(dual_environment)
    # 独立的控制库，复用同一受控PG集群。原生Clinical和Caché均为合成数据。
    database = f"medqc_sync_control_acceptance_20991101{uuid4().int % 1_000_000:06}"
    with closing(psycopg2.connect(**binding.source.connection_kwargs())) as conn:
        conn.autocommit = True
        conn.cursor().execute(f"CREATE DATABASE {database}")
    control_admin = replace(binding.source, database=database)
    for migration in sorted((ROOT / "control_migrations").glob("*.sql")):
        write(control_admin, migration.read_text(encoding="utf8"))
    write(control_admin, "GRANT USAGE ON SCHEMA sync_control TO synthetic_worker")
    write(
        control_admin,
        "GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control TO synthetic_worker",
    )
    passfile = synthetic_pg / f"{database}.pgpass"
    passfile.write_text(
        f"127.0.0.1:{control_admin.port}:*:synthetic_worker:synthetic\n", encoding="ascii"
    )
    control = PassfilePostgresSettings(
        "127.0.0.1", control_admin.port, database, "synthetic_worker", passfile
    )
    queue = PostgresJobRepository(control)

    clinical(dual_environment, binding, [("FIRST", "合成已保存病程", "0", None)])
    native(dual_environment, daily_dual.KIND, "合成新增病程")
    if four_documents:
        from medqc_ingest.delivery import contract_identity

        (epoch,) = read(binding.ingest, "SELECT epoch FROM sync_delivery.identity")[0]
        for name in ("clinical-standard-surgery.sql", "clinical-four-standard-isolated.sql"):
            write(binding.cdm, (ROOT / "candidate_setup" / name).read_text(encoding="utf8"))
        for kind in ("presurg_summary", "postsurg_firstcourse_record", "surgery_record"):
            spec = binding.contracts[kind].spec
            write(
                binding.cdm,
                "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash) "
                "VALUES(%s,%s,%s)",
                (spec.name, epoch, contract_identity(spec, spec.evidence_version)),
            )
            fields = native(dual_environment, kind, "合成文书-" + kind)
            if kind == "presurg_summary":
                write(
                    binding.source,
                    "UPDATE public.presurg_summary SET record_time=%s WHERE document_id='D1'",
                    ("2026-01-01T04:05:06.123456Z",),
                )
                fields["document_id"] = "D2"
                fields["record_content"] = "同号 Clinical 内容"
                c = binding.contracts[kind]
                write(
                    binding.source,
                    "INSERT INTO public.presurg_summary VALUES("
                    + ",".join(["%s"] * len(fields))
                    + ")",
                    tuple(fields[col] for col in c.columns),
                )
        for name in ("dept_name", "surgery_name", "surgeon", "anesthesia_method"):
            write(
                binding.cdm, f"ALTER TABLE cdm.surgery_record ADD COLUMN IF NOT EXISTS {name} text"
            )
        write(
            binding.cdm,
            "ALTER TABLE cdm.postsurg_firstcourse_record ADD COLUMN record_datetime timestamp",
        )
        write(
            binding.source,
            "UPDATE public.postsurg_firstcourse_record SET record_time=%s",
            ("2026-01-01T04:05:06.123456Z",),
        )
    if with_reverse_conflict or reverse_only:
        assert (
            daily_dual.reconcile_member(binding, CASE, CASE, "FIRST", execute=True)["action"]
            == "inserted"
        )
    case_path = tmp_path / "bindings.csv"
    tmp_path.chmod(0o700)
    ambiguous = ("NATIVE", "00002", "0003")
    case_path.write_text(
        "institute_id,patient_id,visit_id,clinical_institute_id,clinical_patient_id,clinical_visit_id\n"
        + "\n".join(
            ",".join((*business, *clinical_key))
            for business, clinical_key in (
                (CASE, CASE),
                (ambiguous, ambiguous),
                (ambiguous, ("NATIVE", "00002", "0004")),
            )
        )
        + "\n",
        encoding="utf8",
    )
    case_path.chmod(0o600)
    files = DailyFiles(case_path, tmp_path, four_documents=four_documents)
    if indexed:
        files = DailyFiles.load(
            {
                "state_directory": str(tmp_path),
                "four_documents": True,
                "visit_index": {
                    "business_institute": CASE[0],
                    "clinical_institute": CASE[0],
                    "first_discharge_day": DAY.isoformat(),
                    "target": indexed,
                    "approval_ref": "SYNTHETIC-SCHEDULE",
                },
            }
        )
        write(binding.source, "CREATE SCHEMA IF NOT EXISTS cache")
        write(
            binding.source,
            "CREATE TABLE cache.clinical_patient_visit_cache_data "
            "(institute_id text,patient_id text,visit_id text)",
        )
        write(
            binding.source,
            "INSERT INTO cache.clinical_patient_visit_cache_data VALUES(%s,%s,%s)",
            CASE,
        )
    interfaces = (
        sorted(FOUR_DOCUMENT_CACHE_INTERFACES) if four_documents else ["web.mr", daily_dual.CACHE]
    )
    if four_documents and not single_day_trial:
        interfaces = sorted([*interfaces, "web.admission_record", "web.discharge_record"])
        from test_delivery_postgres import _admission_fixture

        _admission_fixture((binding.ingest, binding.cdm))
        _admission_fixture((binding.ingest, binding.cdm), "discharge_record")
    catalog = ProfileCatalog(
        {
            "accepted_manual": {
                "enabled": True,
                "ready": True,
                "scheduled_interfaces": interfaces,
            }
        }
    )
    actor = Actor("synthetic-scheduler", frozenset({"schedule"}))
    when = datetime.combine(DAY + timedelta(days=1), time(0, 1), source_zone("Asia/Shanghai"))
    admission = AdmissionService(catalog, queue, clock=lambda: when)
    config = normalize_schedule_config(
        {
            "request": {
                "profile": "accepted_manual",
                "interfaces": interfaces,
                "mode": "replay",
                "publish": True,
                "plan_version": 2,
            },
            "frequency": "daily",
            "local_time": "00:00",
            "window_days": 1,
        },
        admission,
        actor,
        when,
    )
    schedule = queue.create_schedule(config, actor.actor_id)
    queue.set_schedule_enabled(schedule["schedule_id"], 1, True, actor.actor_id)
    # 日历使用冻结的合成日期。仅在本例隔离控制库推进下一次触发时间。
    write(
        control_admin,
        "UPDATE sync_control.schedule SET next_fire_at=%s, record_json="
        "jsonb_set(record_json,'{next_fire_at}',to_jsonb(%s::text)) WHERE schedule_id=%s",
        (when, when.isoformat(), schedule["schedule_id"]),
    )

    class CacheSource(FixedSource):
        def query(self, spec, arguments):
            keys = ("institute_id", "patient_id", "visit_id")
            self.rows = []
            if spec.name == "web.mr":
                self.rows = [
                    dict.fromkeys(spec.source_columns) | dict(zip(keys, case, strict=True))
                    for case in ((CASE,) if single_day_trial else (CASE, ambiguous))
                ]
            elif four_documents and spec.name == "web.presurg_summary":
                self.rows = [
                    dict.fromkeys(spec.source_columns)
                    | dict(zip(keys, CASE, strict=True))
                    | {"document_id": "D2", "record_content": "同号 Caché 内容"}
                ]
            elif spec.name == "web.admission_record":
                self.rows = [
                    dict.fromkeys(spec.source_columns)
                    | dict(zip(keys, CASE, strict=True))
                    | {"documentid": "A1", "recordcontent": "合成入院记录"}
                ]
            elif spec.name == "web.discharge_record" and indexed == "formal":
                self.rows = [
                    dict.fromkeys(spec.source_columns)
                    | dict(zip(keys, ambiguous, strict=True))
                    | {"document_id": "D1", "record_content": "合成出院记录"}
                ]  # 其他场景使用成功零行。
            elif with_reverse_conflict:
                self.rows = [
                    dict.fromkeys(spec.source_columns)
                    | dict(zip(keys, CASE, strict=True))
                    | {"document_id": "FIRST", "record_content": "另一次Caché病程"}
                ]
            elif reverse_only:
                self.rows = [
                    dict.fromkeys(spec.source_columns)
                    | dict(zip(keys, CASE, strict=True))
                    | {
                        "document_id": "CACHE-FIRST",
                        "record_content": "合成已保存病程",
                        "record_datetime": "2026-01-01 12:05:06",
                    }
                ]
            return super().query(spec, arguments)

    scheduler = Scheduler(queue, admission, clock=lambda: when)
    followups = (
        scheduler if reverse_only or single_day_trial else DailyFollowups(scheduler, queue, files)
    )
    assert followups.tick(when)["enqueued"] == 1
    assert len(queue.list_jobs()) == 1
    binding = PilotBinding(
        True, "synthetic-daily", binding.contracts, (), binding.source, binding.ingest, binding.cdm
    )
    clinical_binding = binding
    if indexed == "formal":
        from medqc_ingest import surgery_standard_single as single
        from medqc_ingest.frozen_replay import require_isolated_target

        _grant_formal_test_roles(binding)
        monkeypatch.setattr(single, "_endpoint", require_isolated_target)
        clinical_binding = replace(binding, cdm=replace(binding.cdm, user="medqc_sync"))
    cache_binding = PipelineBinding(
        SimpleNamespace(adapter="synthetic", host="127.0.0.1", port=1, namespace="test", user="synthetic"),
        binding.ingest,
        binding.cdm,
        delivery_revision="SYNTHETIC_CACHE",
    )
    executor = PipelineExecutor(
        catalog,
        {"accepted_manual": cache_binding, "clinical_primary_pilot": clinical_binding}
        | (
            {"daily_dual_reverse": True, "periop_dual_reverse": True}
            if reverse_only or single_day_trial
            else {"daily_dual": files}
        )
        | ({"daily_dual_reverse": True, "periop_dual_reverse": True} if indexed else {}),
        source_factory=lambda _: CacheSource([]),
    )
    runner = JobRunner(queue, executor)
    cache_job = queue.claim("synthetic-worker")
    assert runner.run(cache_job)["status"] == "succeeded"
    if single_day_trial:
        _assert_single_day_trial(
            binding, control, queue, interfaces, case_path, monkeypatch, capsys
        )
        return
    proof = queue.latest_daily_cache_units([DAY.isoformat()])
    assert {row["interface_name"]: row["result"]["written"] for row in proof} == {
        "web.mr": 2,
        daily_dual.CACHE: int(reverse_only and not with_reverse_conflict),
    }
    if four_documents and not single_day_trial:
        proof = queue.latest_daily_cache_units([DAY.isoformat()], tuple(interfaces))
        assert len(proof) == 6
        assert not DailyFollowups(
            scheduler,
            SimpleNamespace(
                latest_daily_cache_units=lambda *_: [
                    row for row in proof if row["interface_name"] != "web.discharge_record"
                ],
                submit=lambda *_args, **_kwargs: pytest.fail("缺少出院记录发布证据仍入队"),
            ),
            files,
        ).tick(when + timedelta(seconds=61))["enqueued"]
    followups.tick(when + timedelta(seconds=61))
    if reverse_only:
        assert len(queue.list_jobs()) == 1
        assert queue.claim("synthetic-worker") is None
        expected_doc = "FIRST" if with_reverse_conflict else "CACHE-FIRST"
        expected_action = "conflict_retained" if with_reverse_conflict else "promoted"
        incoming_body = "另一次Caché病程" if with_reverse_conflict else "合成已保存病程"
        incoming_time = None if with_reverse_conflict else "2026-01-01 12:05:06"
        replay = cache(
            binding, expected_doc, incoming_body, date_text=incoming_time, require_reverse=True
        )
        assert replay.written == 0
        assert rows(binding) == [(expected_doc, "合成已保存病程")]
        assert read(binding.cdm, f"SELECT action FROM {daily_dual.CACHE_EVENTS}") == [
            (expected_action,)
        ]
        assert read(binding.cdm, f"SELECT count(*) FROM {daily_dual.OWNER}") == [
            (int(with_reverse_conflict),)
        ]
        return
    clinical_job = queue.claim("synthetic-worker")
    reconcile = daily_dual.reconcile_member

    def interrupt_member(*args, **kwargs):
        raise RuntimeError("synthetic_interrupted_member")

    with monkeypatch.context() as patch:
        patch.setattr(daily_dual, "reconcile_member", interrupt_member)
        failed = runner.run(clinical_job)
    assert failed["status"] == "failed", failed
    if four_documents:
        failed_units = queue.units(clinical_job["job_id"])
        assert (tmp_path / f"daily-{clinical_job['job_id']}.sqlite3").is_file(), failed_units
        assert read(
            binding.cdm, "SELECT record_content FROM cdm.presurg_summary ORDER BY document_id"
        ) == [("合成文书-presurg_summary",), ("同号 Caché 内容",)]
        assert read(binding.cdm, "SELECT record_content FROM cdm.postsurg_firstcourse_record") == [
            ("合成文书-postsurg_firstcourse_record",)
        ]
        assert read(binding.cdm, "SELECT count(*) FROM cdm.surgery_record") == [(1,)]
    # 同一发布依赖下追加无关绑定，再模拟调度重启及原作业重试。
    with case_path.open("a", encoding="utf8") as stream:
        stream.write("NATIVE,00100,00101,NATIVE,00100,00101\n")
    if indexed:
        # 删除合成索引表，证明原任务重试只读绑定快照。
        write(binding.source, "DROP TABLE cache.clinical_patient_visit_cache_data")
    DailyFollowups(scheduler, queue, files).tick(when + timedelta(seconds=122))
    assert len(queue.list_jobs()) == 2
    queue.retry(clinical_job["job_id"], actor.actor_id)
    restarted = queue.claim("synthetic-worker")
    assert restarted["job_id"] == clinical_job["job_id"]
    assert daily_dual.reconcile_member is reconcile
    assert runner.run(restarted)["status"] == "succeeded"
    counts = queue.units(clinical_job["job_id"])[0]["result"]["counts"]
    assert counts["inserted"] == (4 if four_documents else 1)
    assert counts["daily_binding_conflicts"] == int(not indexed)
    assert counts["daily_binding_missing"] == int(bool(indexed))
    assert counts["daily_conflicts"] == 0
    if four_documents:
        assert {key: value for key, value in counts.items() if key.startswith("catalog_")} == {
            "catalog_roster": 2,
            "catalog_covered": 1 + int(indexed == "formal"),
            "catalog_receipt_covered": 1 + int(indexed == "formal"),
            "catalog_admission_receipt": 1,
            "catalog_discharge_receipt": int(indexed == "formal"),
            "catalog_covered_without_receipt": 0,
            "catalog_missing_no_batch_member": int(indexed != "formal"),
            "catalog_missing_target": 0,
        }
    assert counts["daily_cache_conflicts"] == int(with_reverse_conflict)
    expected = [("D1", "合成新增病程")]
    if with_reverse_conflict:
        expected.append(("FIRST", "合成已保存病程"))
    assert rows(binding) == expected
    if four_documents:
        rerun = {**clinical_job, "job_id": str(uuid4())}
        unit = queue.units(clinical_job["job_id"])[0]
        if indexed == "formal":
            reader = replace(binding.cdm, user="iso_cdm_ro")

            def versions():
                return {
                    kind: read(reader, f"SELECT document_id,xmin::text FROM cdm.{kind} ORDER BY 1")
                    for kind in binding.contracts
                }

            before = versions()
            assert sorted(len(values) for values in before.values()) == [1, 1, 1, 2]
        repeated = executor.execute(rerun, unit)["counts"]
        assert repeated["inserted"] == 0
        assert repeated["unchanged"] == 4
        if indexed == "formal":
            assert versions() == before
        assert repeated["periop_conflicts"] == 1
        _assert_late_periop_cache(binding)
        write(
            binding.source,
            "UPDATE public.postsurg_firstcourse_record SET is_deleted='1',record_status='删除'",
        )
        held = executor.execute({**rerun, "job_id": str(uuid4())}, unit)["counts"]
        assert held["periop_withdrawn"] == 1
        assert read(binding.cdm, "SELECT count(*) FROM cdm.postsurg_firstcourse_record") == [(0,)]
        assert read(
            binding.cdm,
            "SELECT document_id FROM cdm.presurg_summary ORDER BY document_id",
        ) == [("D2",), ("PRE-INDEPENDENT",), ("PRE-LATE",)]


def _grant_formal_test_roles(binding):
    write(
        binding.cdm,
        "DO $$ BEGIN CREATE ROLE medqc_sync LOGIN; "
        "EXCEPTION WHEN duplicate_object THEN NULL; END $$",
    )
    write(binding.cdm, "GRANT USAGE ON SCHEMA cdm,sync_material,sync_delivery TO medqc_sync")
    write(
        binding.cdm,
        "GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES "
        "IN SCHEMA cdm,sync_material,sync_delivery TO medqc_sync",
    )
    write(
        binding.cdm,
        "GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA sync_delivery,sync_material TO medqc_sync",
    )
    write(
        binding.cdm,
        "DO $$ BEGIN CREATE ROLE iso_cdm_ro LOGIN; "
        "EXCEPTION WHEN duplicate_object THEN NULL; END $$",
    )
    write(binding.cdm, "GRANT USAGE ON SCHEMA cdm TO iso_cdm_ro")
    write(binding.cdm, "GRANT SELECT ON ALL TABLES IN SCHEMA cdm TO iso_cdm_ro")


def _assert_single_day_trial(binding, control, queue, interfaces, case_path, monkeypatch, capsys):
    import json
    from hashlib import sha256

    from medqc_ingest import clinical_four_trial as trial
    from medqc_ingest import surgery_standard_single as single
    from medqc_ingest.frozen_replay import require_isolated_target

    _grant_formal_test_roles(binding)
    read_only = replace(binding.cdm, user="iso_cdm_ro")
    runtime = SimpleNamespace(
        postgres=control,
        load_bindings=lambda: {
            "clinical_primary_pilot": replace(binding, cdm=replace(binding.cdm, user="medqc_sync")),
            "daily_dual_reverse": True,
            "periop_dual_reverse": True,
        },
    )
    monkeypatch.setattr(trial.ControlRuntime, "load", lambda *args, **kwargs: runtime)
    monkeypatch.setattr(trial, "_endpoint", require_isolated_target)
    monkeypatch.setattr(single, "_endpoint", require_isolated_target)
    monkeypatch.setattr(trial, "LAST_HISTORICAL_DAY", DAY - timedelta(days=1))
    observation = DAY + timedelta(days=1)
    proofs = queue.latest_daily_cache_units([DAY.isoformat()], tuple(interfaces))
    args = [
        "--worker-config",
        str(case_path.parent / "worker.json"),
        "--case-bindings",
        str(case_path),
        "--state-dir",
        str(case_path.parent),
        "--day",
        DAY.isoformat(),
        "--observation-day",
        observation.isoformat(),
        "--case-bindings-sha256",
        sha256(case_path.read_bytes()).hexdigest(),
        "--approval-ref",
        "SYNTHETIC-PG16-TRIAL",
        "--execute",
    ]
    for proof in proofs:
        args.extend(["--cache-operation", f"{proof['interface_name']}={proof['unit_id']}"])

    def interrupt(*args, **kwargs):
        raise RuntimeError("synthetic_interrupted_member")

    bad_proof = [*args[:-1], args[-1].partition("=")[0] + "=" + str(uuid4())]
    assert trial.main(bad_proof) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "four_trial_cache_operations_changed"
    assert read(binding.cdm, "SELECT count(*) FROM cdm.surgery_record") == [(0,)]
    with monkeypatch.context() as patch:
        patch.setattr(daily_dual, "reconcile_member", interrupt)
        assert trial.main(args) == 1
        assert json.loads(capsys.readouterr().out)["error"] == "daily_dual_queue_units"

    def readback():
        return {
            kind: read(
                read_only,
                f"SELECT document_id,{body},xmin::text FROM cdm.{kind} ORDER BY document_id",
            )
            for kind, body in (
                (daily_dual.KIND, "record_content"),
                ("presurg_summary", "record_content"),
                ("postsurg_firstcourse_record", "record_content"),
                ("surgery_record", "surgery_process"),
            )
        }

    with monkeypatch.context() as patch:
        patch.setattr(trial.roster, "ClinicalPgSource", interrupt)
        assert trial.main(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["counts"]["inserted"] == 4
        assert result["counts"]["periop_conflicts"] == 1
        initial = readback()
        [(surgery_process,)] = read(
            binding.source, "SELECT surgery_process FROM public.surgery_record"
        )
        assert surgery_process.strip()
        assert {kind: [body for _, body, _ in docs] for kind, docs in initial.items()} == {
            daily_dual.KIND: ["合成新增病程"],
            "presurg_summary": ["合成文书-presurg_summary", "同号 Caché 内容"],
            "postsurg_firstcourse_record": ["合成文书-postsurg_firstcourse_record"],
            "surgery_record": [surgery_process],
        }
        assert trial.main(args) == 0
        assert json.loads(capsys.readouterr().out) == result
        assert readback() == initial
    assert len(queue.list_jobs()) == 1
    assert queue.claim("synthetic-worker") is None


def _assert_late_periop_cache(binding):
    from medqc_ingest.periop_cache_guard import EVENTS

    presurg = "presurg_summary"
    postsurg = "postsurg_firstcourse_record"
    pre_checks = {"kind": presurg, "require_periop_reverse": True}
    post_checks = {"kind": postsurg, "require_periop_reverse": True}
    pre_body = "合成文书-presurg_summary"
    post_body = "合成文书-postsurg_firstcourse_record"
    assert cache(binding, "D1", "晚到的同号不同正文", **pre_checks).written == 0
    assert cache(binding, "D1", "晚到的术后同号不同正文", **post_checks).written == 0
    assert cache(binding, "D1", post_body, **post_checks).written == 0
    assert cache(binding, "POST-TIME-MISSING", post_body, **post_checks).written == 0
    assert read(
        binding.cdm,
        "SELECT document_id,record_content,record_datetime FROM cdm.postsurg_firstcourse_record",
    ) == [("D1", post_body, datetime(2026, 1, 1, 12, 5, 6, 123456))]
    assert (
        cache(
            binding, "PRE-INDEPENDENT", pre_body, date_text="2026-01-01 13:05:06", **pre_checks
        ).written
        == 1
    )
    time_match = {"date_text": "2026-01-01 12:05:06.123456", **pre_checks}
    assert cache(binding, "PRE-LATE", pre_body, **time_match).written == 1
    assert cache(binding, "PRE-LATE", pre_body, **time_match).written == 0
    assert read(
        binding.cdm,
        "SELECT document_id,record_content FROM cdm.presurg_summary ORDER BY document_id",
    ) == [("D2", "同号 Caché 内容"), ("PRE-INDEPENDENT", pre_body), ("PRE-LATE", pre_body)]
    assert read(binding.cdm, f"SELECT action,reason FROM {EVENTS} ORDER BY action,reason") == [
        ("conflict_retained", "multiple_matches"),
        ("conflict_retained", "record_time_not_comparable"),
        ("conflict_retained", "same_id_body_conflict"),
        ("conflict_retained", "same_id_body_conflict"),
        ("promoted", "cross_id_exact"),
    ]
    assert read(
        binding.cdm,
        "SELECT count(*) FROM sync_material.clinical_standard_presurg_summary_owner "
        "WHERE document_id='D1' AND row_stamp IS NULL",
    ) == [(1,)]
    assert read(
        binding.cdm,
        f"SELECT count(*) FROM {EVENTS} e JOIN sync_delivery.operation_item i "
        "USING (operation_id,source_key_hash,generation)",
    ) == [(5,)]


def test_commit_before_sqlite_confirmation_recovers_under_readonly_role(
    dual_environment,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    from contextlib import closing

    import psycopg2

    from medqc_ingest import clinical_roster, daily_dual_runner

    binding = ready(dual_environment)
    clinical(dual_environment, binding, [("FIRST", "合成已提交正文", "0", None)])
    original = daily_dual.reconcile_member
    result = original(binding, CASE, CASE, "FIRST", execute=False)

    class Interrupt(BaseException):
        pass

    def interrupted(*args, **kwargs):
        output = original(*args, **kwargs)
        assert output["action"] == "inserted"
        raise Interrupt

    member = {
        "case": CASE,
        "native": CASE,
        "document": "FIRST",
        "pin": result["pin"],
        "baseline": "missing",
        "frozen": {},
        "prior_action": "would_insert",
    }
    with closing(clinical_roster.open_run(tmp_path / "run.sqlite3")) as db:
        monkeypatch.setattr(daily_dual, "reconcile_member", interrupted)
        with pytest.raises(Interrupt):
            daily_dual_runner.run_members(
                db, "standard", binding, {"member": member}, execute=True, retry=False, day=DAY
            )
        assert clinical_roster.count_states(db, "standard") == {"running": 1}
        monkeypatch.setattr(daily_dual, "reconcile_member", original)
        recovered = daily_dual_runner.run_members(
            db, "standard", binding, {"member": member}, execute=True, retry=True, day=DAY
        )
        assert recovered["actions"] == {"unchanged": 1}
    write(binding.cdm, "GRANT USAGE ON SCHEMA cdm,sync_material,sync_delivery TO synthetic_worker")
    write(
        binding.cdm,
        "GRANT SELECT ON cdm.daily_course_record, "
        "sync_material.clinical_standard_daily_ownership, "
        "sync_delivery.receipt TO synthetic_worker",
    )
    settings = replace(binding.cdm, user="synthetic_worker")
    with closing(psycopg2.connect(**settings.connection_kwargs())) as conn, conn.cursor() as q:
        q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        q.execute("SELECT current_user,current_setting('transaction_read_only')")
        assert q.fetchone() == ("synthetic_worker", "on")
        q.execute(
            "SELECT d.document_id,o.generation,length(d.record_content) "
            "FROM cdm.daily_course_record d "
            "JOIN sync_material.clinical_standard_daily_ownership o "
            "USING(institute_id,patient_id,visit_id,document_id) "
            "JOIN sync_delivery.receipt r USING(source_epoch,source_key_hash,generation,activation)"
        )
        assert q.fetchall() == [("FIRST", result["generation"], len("合成已提交正文"))]
        conn.rollback()


def test_late_cache_publisher_and_clinical_cannot_commit_parallel_standard_rows(
    dual_environment,  # noqa: F811
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from medqc_ingest.domain import IngestError

    binding = ready(dual_environment)
    clinical(dual_environment, binding, [("CL", "同一正文", "0", None)])
    holding, release = Event(), Event()

    def block_before_commit(stage):
        if stage == "before_cdm_commit":
            holding.set()
            assert release.wait(20)

    with ThreadPoolExecutor(max_workers=1) as workers:
        later = workers.submit(cache, binding, "CA", "同一正文", fault=block_before_commit)
        try:
            assert holding.wait(20)
            with pytest.raises(IngestError) as error:
                daily_dual.reconcile_member(binding, CASE, CASE, "CL", execute=True)
            assert error.value.location == "standard_busy"
        finally:
            release.set()
        assert later.result(timeout=20).written == 1
    result = daily_dual.reconcile_member(binding, CASE, CASE, "CL", execute=True)
    assert result["action"] == "duplicate"
    assert rows(binding) == [("CA", "同一正文")]


def test_confirmed_deletion_withdraws_only_owned_row(dual_environment):  # noqa: F811
    binding = ready(dual_environment)
    cache(binding, "CACHE", "保留的Caché病程")
    clinical(
        dual_environment,
        binding,
        [("CL", "初稿", "0", None), ("CACHE", "", "1", "删除")],
    )
    assert (
        daily_dual.reconcile_member(binding, CASE, CASE, "CL", execute=True)["action"] == "inserted"
    )
    excluded = daily_dual.reconcile_member(binding, CASE, CASE, "CACHE", execute=True)
    assert excluded["action"] == "excluded"
    clinical(dual_environment, binding, [("CL", "", "1", "删除")])
    withdrawal = daily_dual.reconcile_member(binding, CASE, CASE, "CL", execute=True)
    assert withdrawal["action"] == "withdrawn"
    assert rows(binding) == [("CACHE", "保留的Caché病程")]


def test_late_cache_keeps_owned_note_with_same_body_at_different_time(dual_environment):  # noqa: F811
    binding = ready(dual_environment)
    body = "两次正常事件使用相同文字"
    time_y = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
    clinical(dual_environment, binding, [("Y", body, "0", None)], times={"Y": time_y})
    assert (
        daily_dual.reconcile_member(binding, CASE, CASE, "Y", execute=True)["action"] == "inserted"
    )
    row_sql = (
        "SELECT to_jsonb(s),o.row_stamp,to_jsonb(o) FROM cdm.daily_course_record s "
        f"JOIN {daily_dual.OWNER} o USING(institute_id,patient_id,visit_id,document_id) "
        "WHERE document_id='Y'"
    )
    before = read(binding.cdm, row_sql)
    assert len(before) == 1
    clinical(dual_environment, binding, [("X", body, "0", None)])
    assert cache(binding, "X", body, require_reverse=True).written == 1
    assert cache(binding, "X", body, require_reverse=True).written == 0
    assert read(binding.cdm, row_sql) == before
    assert rows(binding) == [("X", body), ("Y", body)]


def test_replacement_with_cache_duplicate_withdraws_old_clinical_once(dual_environment):  # noqa: F811
    binding = ready(dual_environment)
    clinical(dual_environment, binding, [("ID||1", "可核实的旧版", "0", None)])
    old = daily_dual.reconcile_member(binding, CASE, CASE, "ID||1", execute=True)
    assert old["action"] == "inserted"
    body = "可核实的新版"
    clinical(dual_environment, binding, [("ID||2", body, "0", None)])
    new = daily_dual.reconcile_member(binding, CASE, CASE, "ID||2", execute=False)
    write(
        binding.cdm,
        "INSERT INTO sync_material.daily_dual_identity VALUES "
        "(%s,%s,%s,%s,%s,%s,%s,'replaces','synthetic-replacement')",
        (*CASE, "ID||2", new["pin"], "ID||1", old["pin"]),
    )
    assert cache(binding, "CACHENEW", body).written == 1
    first = daily_dual.reconcile_member(binding, CASE, CASE, "ID||2", execute=True)
    assert first["action"] == "duplicate"
    assert first["replacement_withdrawn"] == 1
    assert rows(binding) == [("CACHENEW", body)]
    assert read(binding.cdm, f"SELECT count(*) FROM {daily_dual.OWNER}") == [(0,)]
    after = read(binding.cdm, f"SELECT count(*) FROM {daily_dual.AUDIT}")
    row_version_sql = "SELECT to_jsonb(s),xmin::text FROM cdm.daily_course_record s"
    kept_row = read(binding.cdm, row_version_sql)
    second = daily_dual.reconcile_member(binding, CASE, CASE, "ID||2", execute=True)
    assert second["action"] == "duplicate" and second["replacement_withdrawn"] == 0
    assert rows(binding) == [("CACHENEW", body)]
    assert read(binding.cdm, row_version_sql) == kept_row
    assert read(binding.cdm, f"SELECT count(*) FROM {daily_dual.AUDIT}") == after
    old_replay = daily_dual.reconcile_member(binding, CASE, CASE, "ID||1", execute=False)
    assert old_replay["reason"] == "current_version_retracted"


def _identity_link(binding, first, second, relation):
    evidence = [
        daily_dual.reconcile_member(binding, CASE, CASE, doc, execute=False)
        for doc in (first, second)
    ]
    write(
        binding.cdm,
        "INSERT INTO sync_material.daily_dual_identity VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (*CASE, first, evidence[0]["pin"], second, evidence[1]["pin"], relation, "synthetic"),
    )


def _standard_state(binding):
    return (
        read(
            binding.cdm,
            "SELECT to_jsonb(s),xmin::text FROM cdm.daily_course_record s ORDER BY document_id",
        ),
        read(
            binding.cdm,
            f"SELECT to_jsonb(o),xmin::text FROM {daily_dual.OWNER} o ORDER BY document_id",
        ),
        read(
            binding.cdm,
            f"SELECT to_jsonb(a),xmin::text FROM {daily_dual.AUDIT} a "
            "ORDER BY source_key_hash,generation,action,reason",
        ),
    )


@pytest.mark.parametrize("order", [("OLD", "NEW"), ("NEW", "OLD"), ("late",)])
def test_replacement_converges_in_any_order_and_after_late_evidence(dual_environment, order):  # noqa: F811
    binding = ready(dual_environment)
    clinical(
        dual_environment, binding, [("OLD", "有效旧版", "0", None), ("NEW", "有效新版", "0", None)]
    )
    if order == ("late",):
        for doc in ("OLD", "NEW"):
            assert (
                daily_dual.reconcile_member(binding, CASE, CASE, doc, execute=True)["action"]
                == "inserted"
            )
        assert rows(binding) == [("NEW", "有效新版"), ("OLD", "有效旧版")]
        order = ("NEW", "OLD")
    _identity_link(binding, "NEW", "OLD", "replaces")
    for doc in order:
        daily_dual.reconcile_member(binding, CASE, CASE, doc, execute=True)
    assert rows(binding) == [("NEW", "有效新版")]
    before = _standard_state(binding)
    assert [json[0]["document_id"] for json in before[1]] == ["NEW"]
    for doc in reversed(order):
        daily_dual.reconcile_member(binding, CASE, CASE, doc, execute=True)
    assert _standard_state(binding) == before


def test_independent_same_template_clinical_notes_remain_separate(dual_environment):  # noqa: F811
    binding = ready(dual_environment)
    body = "模板原文相同"
    clinical(dual_environment, binding, [("A", body, "0", None)])
    assert (
        daily_dual.reconcile_member(binding, CASE, CASE, "A", execute=True)["action"] == "inserted"
    )
    times = {"B": datetime(2026, 1, 1, 6, 5, 6, tzinfo=timezone.utc)}
    clinical(dual_environment, binding, [("B", body, "0", None)], times=times)
    _identity_link(binding, "A", "B", "independent")
    result = daily_dual.reconcile_member(binding, CASE, CASE, "B", execute=True)
    assert result["action"] == "inserted", result
    assert rows(binding) == [("A", body), ("B", body)]
    before = _standard_state(binding)
    assert [row[0]["document_id"] for row in before[1]] == ["A", "B"]
    for doc in ("A", "B"):
        assert (
            daily_dual.reconcile_member(binding, CASE, CASE, doc, execute=True)["action"]
            == "unchanged"
        )
    assert _standard_state(binding) == before


def test_standard_row_with_unconfirmed_source_remains_for_review(dual_environment):  # noqa: F811
    binding = ready(dual_environment)
    clinical(dual_environment, binding, [("SOURCE", "模板正文", "0", None)])
    write(
        binding.cdm,
        "INSERT INTO cdm.daily_course_record (institute_id,patient_id,visit_id,"
        "document_id,record_content,record_datetime) VALUES(%s,%s,%s,%s,%s,%s)",
        (*CASE, "UNKNOWN", "模板正文", datetime(2026, 1, 1, 12, 5, 6)),
    )
    result = daily_dual.reconcile_member(binding, CASE, CASE, "SOURCE", execute=True)
    assert (result["action"], result["reason"]) == ("review", "cache_provenance_unconfirmed")
    assert rows(binding) == [("UNKNOWN", "模板正文")]


def test_same_id_format_review_keeps_verified_cache_row_and_receipt(dual_environment):  # noqa: F811
    binding = ready(dual_environment)
    kept = "同一内容,观察中."
    assert cache(binding, "SAME", kept).written == 1
    body = "查房内容：同一内容，观察中。\n医生签名：甲"
    clinical(dual_environment, binding, [("SAME", body, "0", None)])
    before = _standard_state(binding)
    outcome = daily_dual.reconcile_member(binding, CASE, CASE, "SAME", execute=True)
    assert (outcome["action"], outcome["reason"]) == ("review", "same_id_normalized_body_match")
    assert outcome["counterpart"]["publication"]["interface"] == daily_dual.CACHE
    after = _standard_state(binding)
    assert before[:2] == after[:2]
    assert rows(binding) == [("SAME", kept)]
    assert daily_dual.reconcile_member(binding, CASE, CASE, "SAME", execute=True) == outcome
    assert _standard_state(binding) == after


def test_historical_prior_hold_stays_held_in_both_modes(dual_environment, tmp_path):  # noqa: F811
    from contextlib import closing

    from medqc_ingest import clinical_roster, daily_dual_runner

    binding = ready(dual_environment)
    clinical(dual_environment, binding, [("HOLD", "历史冻结的实质正文", "0", None)])
    item = daily_dual.reconcile_member(binding, CASE, CASE, "HOLD", execute=False)
    assert item["action"] == "would_insert"
    member = {
        "case": CASE,
        "native": CASE,
        "document": "HOLD",
        "pin": item["pin"],
        "baseline": "missing",
        "frozen": {},
        "prior_action": "held",
    }
    before = _standard_state(binding)
    with closing(clinical_roster.open_run(tmp_path / "run.sqlite3")) as db:
        for phase, execute in (("preview", False), ("write", True)):
            summary = daily_dual_runner.run_members(
                db,
                phase,
                binding,
                {"member": member},
                execute=execute,
                retry=False,
                day=DAY,
            )
            assert summary["by_prior"] == {"held": {"held": 1}}
            assert summary["reasons"] == {"historical_hold_preserved": 1}
            assert clinical_roster.count_states(db, phase) == {"held": 1}
    assert _standard_state(binding) == before


def test_historical_same_id_signature_suffix_is_review_only(dual_environment, tmp_path):  # noqa: F811
    import json
    from contextlib import closing

    from medqc_ingest import clinical_roster, daily_dual_runner

    binding = ready(dual_environment)
    # 合成复现：重复冒号、行内签名、签名后仍有实质文字。
    cache_body = "查房内容：:状态稳定,观察中。医师签名：甲\n另记补液方案。"
    clinical_body = "状态稳定，观察中。\n医师签名：乙"
    assert cache(binding, "SAME", cache_body).written == 1
    assert cache(binding, "DIFF", "继续观察。医师签名：甲").written == 1
    clinical(
        dual_environment,
        binding,
        [("SAME", clinical_body, "0", None), ("DIFF", "调整用药。医师签名：乙", "0", None)],
    )
    members = {}
    for doc in ("SAME", "DIFF"):
        result = daily_dual.reconcile_member(binding, CASE, CASE, doc, execute=False)
        assert result["action"] == "conflict"
        members[doc] = {
            "case": CASE,
            "native": CASE,
            "document": doc,
            "pin": result["pin"],
            "baseline": "consistent",
            "frozen": {},
            "prior_action": None,
        }

    before = _standard_state(binding)
    receipts = read(
        binding.cdm,
        "SELECT to_jsonb(r) FROM sync_delivery.receipt r ORDER BY interface_name,source_key_hash",
    )
    with closing(clinical_roster.open_run(tmp_path / "run.sqlite3")) as db:
        for phase, execute in (("preview", False), ("write", True), ("replay", True)):
            summary = daily_dual_runner.run_members(
                db,
                phase,
                binding,
                members,
                execute=execute,
                retry=False,
                day=DAY,
            )
            assert summary["by_baseline"] == {"consistent": {"review": 1, "conflict": 1}}
            outcomes = {
                key: json.loads(raw)
                for key, raw in db.execute(
                    "SELECT unit_key,result FROM units WHERE phase=?", (phase,)
                )
            }
            outcome = outcomes["SAME"]
            assert outcome["reason"] == "historical_normalized_body_review"
            assert outcome["pin"] == members["SAME"]["pin"]
            assert outcome["counterpart"]["publication"]["interface"] == daily_dual.CACHE
            assert outcomes["DIFF"]["reason"] == "same_id_body_conflict"
            if phase == "write":
                first_write = _standard_state(binding)
        assert _standard_state(binding) == first_write
    assert _standard_state(binding)[:2] == before[:2]
    assert rows(binding) == [("DIFF", "继续观察。医师签名：甲"), ("SAME", cache_body)]
    assert (
        read(
            binding.cdm,
            "SELECT to_jsonb(r) FROM sync_delivery.receipt r "
            "ORDER BY interface_name,source_key_hash",
        )
        == receipts
    )


def test_independent_days_without_cache_inserts_distinct_dates_c083_shape(dual_environment):  # noqa: F811
    """无 Cache 同前缀时，Clinical 多日异文独立日常病程全部放行（C083 形态：3条/3日，Cache=0）。"""
    binding = ready(dual_environment)
    times = {
        "P||8": datetime(2026, 12, 16, 1, 0, tzinfo=timezone.utc),
        "P||9": datetime(2026, 12, 17, 1, 0, tzinfo=timezone.utc),
        "P||10": datetime(2026, 12, 18, 1, 0, tzinfo=timezone.utc),
    }
    clinical(
        dual_environment,
        binding,
        [
            ("P||8", "12月16日日常病程：体温平稳。", "0", None),
            ("P||9", "12月17日日常病程：复查血常规好转。", "0", None),
            ("P||10", "12月18日日常病程：拟明日评估出院。", "0", None),
        ],
        times=times,
    )
    for doc in ("P||8", "P||9", "P||10"):
        res = daily_dual.reconcile_member(
            binding, CASE, CASE, doc, execute=True, independent_dates=True
        )
        assert res["action"] == "inserted", (doc, res)
    assert rows(binding) == [
        ("P||10", "12月18日日常病程：拟明日评估出院。"),
        ("P||8", "12月16日日常病程：体温平稳。"),
        ("P||9", "12月17日日常病程：复查血常规好转。"),
    ]
    for doc in ("P||8", "P||9", "P||10"):
        replay = daily_dual.reconcile_member(
            binding, CASE, CASE, doc, execute=True, independent_dates=True
        )
        assert replay["action"] == "unchanged"


def test_independent_days_isolates_same_day_conflict_only_c008_shape(dual_environment):  # noqa: F811
    """单日两篇仅拦截当日两篇，不毒化其余唯一日期（C008/C062 形态：5条/4日，Cache=0）。"""
    binding = ready(dual_environment)
    times = {
        "P||4": datetime(2026, 12, 19, 1, 0, tzinfo=timezone.utc),
        "P||5": datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc),
        "P||7": datetime(2026, 12, 20, 1, 0, tzinfo=timezone.utc),
        "P||9": datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc),
        "P||10": datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc),
    }
    clinical(
        dual_environment,
        binding,
        [
            ("P||4", "12月19日上午病程：入院后完善检查。", "0", None),
            ("P||5", "12月19日下午病程：根据检验结果调整用药。", "0", None),
            ("P||7", "12月20日病程：胸闷较前缓解。", "0", None),
            ("P||9", "12月21日病程：复查心电图平稳。", "0", None),
            ("P||10", "12月22日病程：一般情况良好。", "0", None),
        ],
        times=times,
    )
    outcomes = {}
    for doc in ("P||4", "P||5", "P||7", "P||9", "P||10"):
        res = daily_dual.reconcile_member(
            binding, CASE, CASE, doc, execute=True, independent_dates=True
        )
        outcomes[doc] = (res["action"], res["reason"])
    # 同日两篇均严格留在 review/ambiguous_revision，严禁按后缀猜最新
    assert outcomes["P||4"] == ("review", "ambiguous_revision")
    assert outcomes["P||5"] == ("review", "ambiguous_revision")
    # 其余 3 个唯一日期均正常落库
    assert outcomes["P||7"][0] == "inserted"
    assert outcomes["P||9"][0] == "inserted"
    assert outcomes["P||10"][0] == "inserted"
    assert [doc for doc, _ in rows(binding)] == ["P||10", "P||7", "P||9"]


def test_independent_days_with_partial_cache_isolates_conflicted_day_c077_shape(dual_environment):  # noqa: F811
    """存在部分 Cache 同前缀时，与 Cache 同日及 Clinical 同日多条均严格拦截，其余独立日放行（C077 形态）。"""
    binding = ready(dual_environment)
    assert (
        cache(
            binding,
            "P||1",
            "12月15日Cache日常病程。",
            date_text="2026-12-15 09:00:00",
        ).written
        == 1
    )
    times = {
        "P||2": datetime(2026, 12, 15, 7, 0, tzinfo=timezone.utc),  # 12-15 15:00 上海，与 Cache 同日
        "P||3": datetime(2026, 12, 16, 1, 0, tzinfo=timezone.utc),  # 12-16 同日两条之一
        "P||4": datetime(2026, 12, 16, 5, 0, tzinfo=timezone.utc),  # 12-16 同日两条之二
        "P||5": datetime(2026, 12, 17, 1, 0, tzinfo=timezone.utc),  # 独立日 12-17
        "P||6": datetime(2026, 12, 18, 1, 0, tzinfo=timezone.utc),  # 独立日 12-18
    }
    clinical(
        dual_environment,
        binding,
        [
            ("P||2", "12月15日下午修订病程。", "0", None),
            ("P||3", "12月16日上午病程。", "0", None),
            ("P||4", "12月16日下午病程。", "0", None),
            ("P||5", "12月17日独立病程。", "0", None),
            ("P||6", "12月18日独立病程。", "0", None),
        ],
        times=times,
    )
    outcomes = {
        doc: (res["action"], res["reason"])
        for doc in ("P||2", "P||3", "P||4", "P||5", "P||6")
        for res in [
            daily_dual.reconcile_member(
                binding, CASE, CASE, doc, execute=True, independent_dates=True
            )
        ]
    }
    assert outcomes["P||2"] == ("review", "ambiguous_revision")
    assert outcomes["P||3"] == ("review", "ambiguous_revision")
    assert outcomes["P||4"] == ("review", "ambiguous_revision")
    assert outcomes["P||5"][0] == "inserted"
    assert outcomes["P||6"][0] == "inserted"
    assert [doc for doc, _ in rows(binding)] == ["P||1", "P||5", "P||6"]


def test_independent_days_blocks_same_body_and_deleted_siblings(dual_environment):  # noqa: F811
    """异日同正文（含仅标点/签名差异）仍严格拦截；存在删除/HOLD 同族成员时整族保守拦截。"""
    binding = ready(dual_environment)
    times = {
        "P||1": datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc),
        "P||2": datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc),
        "P||3": datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc),
    }
    clinical(
        dual_environment,
        binding,
        [
            ("P||1", "患者一般情况稳定，继续原方案治疗。", "0", None),
            ("P||2", "查房内容：患者一般情况稳定,继续原方案治疗.\n医师签名：甲", "0", None),
            ("P||3", "12月12日独立新病程：复查炎症指标下降。", "0", None),
        ],
        times=times,
    )
    r1 = daily_dual.reconcile_member(binding, CASE, CASE, "P||1", execute=True, independent_dates=True)
    r2 = daily_dual.reconcile_member(binding, CASE, CASE, "P||2", execute=True, independent_dates=True)
    r3 = daily_dual.reconcile_member(binding, CASE, CASE, "P||3", execute=True, independent_dates=True)
    assert (r1["action"], r1["reason"]) == ("review", "ambiguous_revision")
    assert (r2["action"], r2["reason"]) == ("review", "ambiguous_revision")
    assert r3["action"] == "inserted"
    assert [doc for doc, _ in rows(binding)] == ["P||3"]

    # 新增删除态同族兄弟（is_deleted='1' -> family_clues）后，新的异日文书也必须保守拦截
    times_del = {
        "P||4": datetime(2026, 12, 13, 1, 0, tzinfo=timezone.utc),
        "P||5": datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc),
    }
    clinical(
        dual_environment,
        binding,
        [
            ("P||4", "已删同族记录", "1", "删除"),
            ("P||5", "12月14日新病程正文", "0", None),
        ],
        times=times_del,
    )
    r5 = daily_dual.reconcile_member(binding, CASE, CASE, "P||5", execute=True, independent_dates=True)
    assert (r5["action"], r5["reason"]) == ("review", "ambiguous_revision")
