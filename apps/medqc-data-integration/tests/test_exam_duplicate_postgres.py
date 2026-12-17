"""隔离PG16：完整源观测、临床冲突回滚、正式版本投递及中断恢复。"""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401
from test_exam_duplicate_observations import SPEC, START, Source, payload

from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import IngestError, RunMode, project_record
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService


@pytest.fixture
def exam_db(databases):  # noqa: F811
    settings, _ = databases
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        types = {
            "text": "text",
            "date": "date",
            "datetime": "timestamp",
            "timestamptz": "timestamptz",
        }
        columns = [
            sql.SQL("{} {}").format(sql.Identifier(m.target), sql.SQL(types[m.target_type]))
            for m in SPEC.publish.mappings
        ]
        cur.execute(
            sql.SQL("CREATE TABLE cdm.exam_item_report ({}, PRIMARY KEY ({}))").format(
                sql.SQL(",").join(columns),
                sql.SQL(",").join(map(sql.Identifier, SPEC.publish.primary_key)),
            )
        )
        c.commit()
    return settings


def extract(settings, rows, repository=None):
    source = Source(rows)
    result = ExtractService(
        lambda: source, repository or PostgresIngestRepository(settings[0]), 1
    ).run(SPEC, "2026-11-06", RunMode.REPLAY, START, START + timedelta(days=1))
    return result


def publish(settings, batch, operation=None, fault=lambda _: None):
    return VersionedPublishService(
        PostgresIngestRepository(settings[0]),
        PostgresCdmRepository(settings[1]),
        revision="discharge-time-v1",
        fault=fault,
    ).run(SPEC, source_date=date(2026, 11, 6), batch_ids=[batch], operation_id=operation)


def scalar(settings, query, params=()):
    with closing(psycopg2.connect(**settings.connection_kwargs())) as c, c.cursor() as cur:
        cur.execute(query, params)
        return cur.fetchone()[0]


def test_309_observations_308_raw_keys_unchanged_pk_and_idempotent_delivery(exam_db):
    settings = exam_db
    rows = [payload(exam_id=f"exam-{i:04}") for i in range(308)]
    winner = dict(
        rows[0],
        mage_id="opaque-b",
        last_modified_datetime="2026-11-06T10:00:00",
        update_time="2026-11-06T10:00:01",
    )
    result = extract(settings, [winner, *rows])
    assert result.counts == {
        "fetched": 309,
        "inserted": 308,
        "updated": 0,
        "unchanged": 0,
        "canonical": 308,
        "duplicate_observations": 1,
    }
    assert scalar(settings[0], "SELECT count(*) FROM cache_raw.exam_observation") == 309
    assert scalar(settings[0], "SELECT count(*) FROM cache_raw.exam_selection") == 308
    assert scalar(settings[0], "SELECT count(*) FROM cache_raw.source_record") == 308
    assert scalar(settings[0], "SELECT bool_and(fully_read) FROM sync_ops.exam_capture")
    first = publish(settings, result.batch_id)
    assert first.selected == first.written == 308
    assert publish(settings, result.batch_id).selected == 0
    projected = project_record(SPEC, winner, START)
    assert (
        scalar(
            settings[1],
            "SELECT document_id FROM cdm.exam_item_report WHERE exam_id=%s",
            (winner["exam_id"],),
        )
        == projected["document_id"]
    )
    # 再抽同一合成结果仍保留每次观测；current raw、不可变投递版本与CDM不重复。
    again = extract(settings, list(reversed([winner, *rows])))
    assert again.counts["unchanged"] == 308 and again.counts["inserted"] == 0
    assert publish(settings, again.batch_id).written == 0
    assert scalar(settings[0], "SELECT count(*) FROM cache_raw.exam_observation") == 618
    assert scalar(settings[1], "SELECT count(*) FROM cdm.exam_item_report") == 308


def test_clinical_conflict_keeps_full_observations_no_raw_revision_or_target(exam_db):
    with pytest.raises(IngestError, match="exam_duplicate_clinical_conflict"):
        extract(exam_db, [payload(), payload(impression="不同报告"), payload(exam_id="other")])
    assert scalar(exam_db[0], "SELECT count(*) FROM cache_raw.exam_observation") == 3
    assert scalar(exam_db[0], "SELECT fully_read FROM sync_ops.exam_capture")
    for table in ("cache_raw.source_record", "cache_raw.exam_selection", "sync_delivery.revision"):
        assert scalar(exam_db[0], f"SELECT count(*) FROM {table}") == 0
    assert scalar(exam_db[0], "SELECT status FROM sync_ops.sync_batch") == "failed"


def test_capture_permission_failure_is_fail_closed_before_raw(exam_db):
    class Broken(PostgresIngestRepository):
        def append_exam_observations(self, *args):
            raise IngestError("ingest_write_error", "exam_observation_write")

    with pytest.raises(IngestError, match="exam_observation_write"):
        extract(exam_db, [payload()], Broken(exam_db[0]))
    assert not scalar(exam_db[0], "SELECT fully_read FROM sync_ops.exam_capture")
    assert scalar(exam_db[0], "SELECT count(*) FROM cache_raw.source_record") == 0


@pytest.mark.parametrize("point", ["before_cdm_commit", "after_cdm_commit", "after_ingest_commit"])
def test_selected_observation_survives_cross_database_interruption(exam_db, point):
    rows = [
        payload(),
        payload(
            mage_id="b",
            last_modified_datetime="2026-11-06T10:00:00",
            update_time="2026-11-06T10:00:01",
        ),
    ]
    batch = extract(exam_db, rows).batch_id
    operation = str(uuid4())

    def fail(stage):
        if stage == point:
            raise RuntimeError("合成提交中断")

    with pytest.raises(RuntimeError):
        publish(exam_db, batch, operation, fail)
    recovered = publish(exam_db, batch, operation)
    assert recovered.written == 1
    assert scalar(exam_db[0], "SELECT count(*) FROM cache_raw.exam_observation") == 2
    assert scalar(exam_db[1], "SELECT count(*) FROM cdm.exam_item_report") == 1
    assert publish(exam_db, batch).written == 0


def test_actual_missing_observation_privilege_fails_closed(exam_db):
    role = "exam_limited_" + uuid4().hex[:8]
    with closing(psycopg2.connect(**exam_db[0].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
        cur.execute(
            sql.SQL("GRANT USAGE ON SCHEMA sync_ops,cache_raw TO {}").format(sql.Identifier(role))
        )
        cur.execute(
            sql.SQL(
                "GRANT SELECT,INSERT,UPDATE ON sync_ops.sync_batch,"
                "sync_ops.source_schema,sync_ops.exam_capture TO {}"
            ).format(sql.Identifier(role))
        )
        cur.execute(
            sql.SQL("GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA sync_ops TO {}").format(
                sql.Identifier(role)
            )
        )
        c.commit()
    runtime = replace(exam_db[0], user=role)
    with pytest.raises(IngestError, match="exam_observation_write"):
        extract(exam_db, [payload()], PostgresIngestRepository(runtime))
    assert scalar(exam_db[0], "SELECT count(*) FROM cache_raw.source_record") == 0
    assert not scalar(exam_db[0], "SELECT fully_read FROM sync_ops.exam_capture")


def test_persistent_date_retry_keeps_successful_date_and_only_reexecutes_failed_extract(
    exam_db,
    synthetic_pg,  # noqa: F811
):
    from test_delivery_postgres import PORT, ROOT

    from medqc_ingest.config import PassfilePostgresSettings, SourceSettings
    from medqc_ingest.control.admission import AdmissionService
    from medqc_ingest.control.models import Actor
    from medqc_ingest.control.pipeline import PipelineBinding, PipelineExecutor
    from medqc_ingest.control.postgres import PostgresJobRepository
    from medqc_ingest.control.profiles import ProfileCatalog
    from medqc_ingest.control.runner import JobRunner

    with closing(psycopg2.connect(**exam_db[2].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute((ROOT / "control_migrations/001_job_control.sql").read_text(encoding="utf-8"))
        cur.execute("GRANT USAGE ON SCHEMA sync_control TO synthetic_worker")
        cur.execute(
            "GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control TO synthetic_worker"
        )
        c.commit()
    passfile = synthetic_pg / (exam_db[2].database + ".pgpass")
    passfile.write_text(
        f"127.0.0.1:{PORT}:{exam_db[2].database}:synthetic_worker:synthetic\n", encoding="utf-8"
    )
    settings = PassfilePostgresSettings(
        "127.0.0.1", PORT, exam_db[2].database, "synthetic_worker", passfile
    )
    catalog = ProfileCatalog(
        {
            "accepted_manual": {
                "enabled": True,
                "ready": True,
                "projection_revision": "discharge-time-v1",
            }
        }
    )
    source_settings = SourceSettings(
        "jdbc",
        "synthetic.invalid",
        1,
        "synthetic",
        "synthetic",
        exam_db[0].password_file,
        None,
        None,
        None,
        (),
    )
    binding = PipelineBinding(
        source_settings,
        exam_db[0],
        exam_db[1],
        chunk_size=1,
        delivery_revision="discharge-time-v1:delivery-1",
    )
    calls = []
    conflict = [True]

    class DatedSource(Source):
        def query(self, spec, arguments):
            day = arguments[0]
            calls.append(day)
            a = payload(exam_id=day)
            b = dict(
                a,
                mage_id="b",
                last_modified_datetime="2026-11-06T10:00:00",
                update_time="2026-11-06T10:00:01",
            )
            if conflict[0] and day == "2026-11-06":
                b["impression"] = "不同所见"
            Source.__init__(self, [a, b])
            return self.cursor

    executor = PipelineExecutor(
        catalog, {"accepted_manual": binding}, source_factory=lambda _: DatedSource([])
    )
    repository = PostgresJobRepository(settings)
    body = {
        "profile": "accepted_manual",
        "interfaces": [SPEC.name],
        "mode": "replay",
        "publish": True,
        "plan_version": 2,
        "start_date": "2026-11-05",
        "end_date": "2026-11-06",
    }
    job = AdmissionService(
        catalog, repository, clock=lambda: datetime(2026, 11, 10, tzinfo=timezone.utc)
    ).submit(body, Actor("synthetic", frozenset({"run"})), "date-retry")
    assert JobRunner(repository, executor).run(repository.claim("worker"))["status"] == "failed"
    before = [u for u in repository.units(job["job_id"]) if u["status"] == "succeeded"]
    assert len(before) == 2
    conflict[0] = False
    restarted = PostgresJobRepository(settings)
    restarted.retry(job["job_id"], "synthetic")
    result = JobRunner(restarted, executor).run(restarted.claim("worker"))
    assert result["status"] == "succeeded", result
    assert calls == ["2026-11-05", "2026-11-06", "2026-11-06"]
    assert [
        u for u in restarted.units(job["job_id"]) if u["unit_id"] in {b["unit_id"] for b in before}
    ] == before
    assert restarted.get_job(job["job_id"])["counts"]["duplicate_observations"] == 2


def test_upgrade_sql_runs_as_owner_and_grants_only_observation_privileges(exam_db, monkeypatch):
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "tools"))
    import upgrade_exam_observations as upgrade

    name = "exam_upgrade_" + uuid4().hex[:12]
    with closing(psycopg2.connect(**exam_db[0].connection_kwargs())) as c:
        c.autocommit = True
        with c.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            for role in ("medqc_owner", "medqc_sync"):
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
                if cur.fetchone() is None:
                    cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
            cur.execute("ALTER ROLE medqc_sync LOGIN")
    settings = replace(exam_db[0], database=name)
    with closing(psycopg2.connect(**settings.connection_kwargs())) as c, c.cursor() as cur:
        cur.execute(
            "CREATE SCHEMA sync_ops AUTHORIZATION medqc_owner;"
            "CREATE SCHEMA cache_raw AUTHORIZATION medqc_owner;"
            "SET LOCAL ROLE medqc_owner;"
            "CREATE TABLE sync_ops.sync_batch(batch_id bigint PRIMARY KEY);"
            "GRANT USAGE ON SCHEMA sync_ops,cache_raw TO medqc_sync;"
        )
        c.commit()

    class MigrationRoot:
        def __truediv__(self, requested):
            assert requested == "migration/008_exam_observations.sql"
            return root / "migrations/008_exam_observations.sql"

    monkeypatch.setattr(upgrade, "PACKAGE", MigrationRoot())

    def admin(kind, statement, *, write=False):
        assert kind == "ingest"
        with closing(psycopg2.connect(**settings.connection_kwargs())) as c:
            c.autocommit = True
            with c.cursor() as cur:
                cur.execute(statement)
                import json

                value = cur.fetchone()[0] if cur.description else ""
                return json.dumps(value) if isinstance(value, (list, dict)) else value

    monkeypatch.setattr(upgrade, "admin", admin)
    upgrade.install_metadata()
    runtime = replace(settings, user="medqc_sync")
    monkeypatch.setattr(
        upgrade,
        "connect",
        lambda kind: psycopg2.connect(
            **runtime.connection_kwargs(), options="-c default_transaction_read_only=on"
        ),
    )
    upgrade.metadata_gate()
    upgrade.install_metadata()
    upgrade.metadata_gate()
    assert scalar(settings, "SELECT count(*) FROM sync_ops.sync_batch") == 0


def test_source_read_interruption_keeps_partial_capture_incomplete(exam_db):
    source = Source([payload(), payload()])
    original_fetch = source.cursor.fetchmany
    calls = []

    def fetch(size):
        calls.append(True)
        if len(calls) > 1:
            raise IngestError("source_query_error", "synthetic_fetch_interrupted")
        return original_fetch(size)

    source.cursor.fetchmany = fetch
    with pytest.raises(IngestError, match="synthetic_fetch_interrupted"):
        ExtractService(lambda: source, PostgresIngestRepository(exam_db[0]), 1).run(
            SPEC, "2026-11-06", RunMode.REPLAY, START, START + timedelta(days=1)
        )
    assert scalar(exam_db[0], "SELECT count(*) FROM cache_raw.exam_observation") == 1
    assert not scalar(exam_db[0], "SELECT fully_read FROM sync_ops.exam_capture")
    assert scalar(exam_db[0], "SELECT count(*) FROM cache_raw.source_record") == 0
