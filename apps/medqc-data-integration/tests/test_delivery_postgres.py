"""独占本机PG18集群；不读取.env、不连接5432或任何医院环境。"""

import os
import subprocess
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from medqc_ingest.config import PostgresSettings
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import build_records, resolve_interface, schema_signature
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository

ROOT = Path(__file__).resolve().parents[1]
PORT = 62996


@pytest.fixture(scope="module")
def synthetic_pg(tmp_path_factory):
    psycopg2 = pytest.importorskip("psycopg2")
    binary = Path(os.environ.get("MEDQC_TEST_PG_BIN", r"D:\Program Files\PostgreSQL\18\bin"))
    expected_major = int(os.environ.get("MEDQC_TEST_PG_MAJOR", "18"))
    suffix = ".exe" if os.name == "nt" else ""
    if not (binary / ("initdb" + suffix)).exists():
        if "MEDQC_TEST_PG_BIN" in os.environ:
            pytest.fail("指定的隔离PG程序不可用，禁止改用5432或其他实例")
        pytest.skip("本机专用PG18程序不可用，不回退其他服务器")
    folder = tmp_path_factory.mktemp("delivery-pg")
    data = folder / "data"

    def command(args):
        with (folder / "commands.log").open("ab") as output:
            result = subprocess.run(
                [str(binary / (args[0].removesuffix(".exe") + suffix)), *args[1:]],
                stdout=output,
                stderr=output,
                # 大矩阵在 Windows 的关闭检查点可能超过40秒；不把正常刷盘当产品失败。
                timeout=130 if "stop" in args else 120 if "initdb.exe" in args else 40,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        assert result.returncode == 0, "synthetic PG command failed"

    command(
        [
            "initdb.exe",
            "--no-sync",  # 短生命周期的本机测试库
            "-D",
            str(data),
            "-U",
            "postgres",
            "-A",
            "trust",
            "--no-locale",
            "-E",
            "UTF8",
        ]
    )
    with (data / "postgresql.conf").open("a", encoding="utf-8") as config:
        config.write(
            f"\nlisten_addresses='127.0.0.1'\nunix_socket_directories=''\nport={PORT}\ncluster_name='delivery_synthetic'\n"
        )
    command(["pg_ctl.exe", "-D", str(data), "-l", str(folder / "server.log"), "-w", "start"])
    try:
        with (
            closing(
                psycopg2.connect(host="127.0.0.1", port=PORT, dbname="postgres", user="postgres")
            ) as c,
            c.cursor() as cur,
        ):
            cur.execute(
                "SELECT current_setting('cluster_name'),current_setting('server_version_num')::int"
            )
            cluster_name, version = cur.fetchone()
            assert cluster_name == "delivery_synthetic" and version // 10000 == expected_major
        yield folder
    finally:
        command(["pg_ctl.exe", "-D", str(data), "-m", "fast", "-t", "120", "-w", "stop"])


@pytest.fixture
def databases(synthetic_pg, monkeypatch):
    import psycopg2
    from psycopg2 import sql

    monkeypatch.setenv("MEDQC_PG_DRIVER", "psycopg2")
    password = synthetic_pg / "synthetic-password"
    password.write_text("synthetic", encoding="utf-8")
    names = ["delivery_" + role + "_" + uuid4().hex[:12] for role in ("ingest", "cdm")]
    names.append("medqc_sync_control_acceptance_20991101" + f"{uuid4().int % 1000000:06}")
    with closing(
        psycopg2.connect(host="127.0.0.1", port=PORT, dbname="postgres", user="postgres")
    ) as c:
        c.autocommit = True
        with c.cursor() as cur:
            for name in names:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname='synthetic_worker'")
            if cur.fetchone() is None:
                cur.execute("CREATE ROLE synthetic_worker LOGIN")
    settings = [PostgresSettings("127.0.0.1", PORT, n, "postgres", password) for n in names]
    spec = resolve_interface("web.mr")
    for index, configuration in enumerate(settings[:2]):
        with closing(psycopg2.connect(**configuration.connection_kwargs())) as c:
            c.autocommit = True
            with c.cursor() as cur:
                if index == 0:
                    for file in sorted((ROOT / "migrations").glob("*.sql")):
                        cur.execute(file.read_text(encoding="utf-8"))
                else:
                    for file in sorted((ROOT / "target_migrations").glob("*.sql")):
                        cur.execute(file.read_text(encoding="utf-8"))
                    cur.execute("CREATE SCHEMA cdm")
                    types = {
                        "text": "text",
                        "date": "date",
                        "datetime": "timestamp",
                        "timestamptz": "timestamptz",
                    }
                    columns = [
                        sql.SQL("{} {}").format(
                            sql.Identifier(m.target), sql.SQL(types[m.target_type])
                        )
                        for m in spec.publish.mappings
                    ]
                    cur.execute(
                        sql.SQL(
                            "CREATE TABLE cdm.mr ({}, "
                            "PRIMARY KEY (institute_id,patient_id,visit_id))"
                        ).format(sql.SQL(",").join(columns))
                    )
    return settings, spec


def test_persistent_three_database_date_job_and_worker_restart(databases, synthetic_pg):
    import psycopg2

    from medqc_ingest.config import PassfilePostgresSettings, SourceSettings
    from medqc_ingest.control.admission import AdmissionService
    from medqc_ingest.control.models import Actor
    from medqc_ingest.control.pipeline import PipelineBinding, PipelineExecutor
    from medqc_ingest.control.postgres import PostgresJobRepository
    from medqc_ingest.control.profiles import ProfileCatalog
    from medqc_ingest.control.runner import JobRunner

    settings, spec = databases
    with closing(psycopg2.connect(**settings[2].connection_kwargs())) as c:
        c.autocommit = True
        with c.cursor() as cur:
            for migration in sorted((ROOT / "control_migrations").glob("*.sql")):
                cur.execute(migration.read_text(encoding="utf-8"))
            cur.execute("GRANT USAGE ON SCHEMA sync_control TO synthetic_worker")
            cur.execute(
                "GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control "
                "TO synthetic_worker"
            )
    passfile = synthetic_pg / (settings[2].database + ".pgpass")
    passfile.write_text(f"127.0.0.1:{PORT}:*:synthetic_worker:synthetic\n", encoding="utf-8")
    control = PassfilePostgresSettings(
        "127.0.0.1", PORT, settings[2].database, "synthetic_worker", passfile
    )
    repository = PostgresJobRepository(control)
    source = SourceSettings(
        "odbc",
        "synthetic",
        1,
        "synthetic",
        "synthetic",
        settings[0].password_file,
        "synthetic",
        None,
        None,
        (),
    )
    binding = PipelineBinding(source, settings[0], settings[1], delivery_revision="date-v1")

    class Source:
        def open(self):
            pass

        def close(self):
            pass

        def query(self, contract, arguments):
            self.columns = contract.source_columns
            self.source_types = ["text"] * len(self.columns)
            self.done = False
            return self

        def fetchmany(self, size):
            if self.done:
                return []
            self.done = True
            values = dict.fromkeys(self.columns)
            values.update(institute_id="synthetic", patient_id="P", visit_id="V", name="A")
            return [tuple(values[n] for n in self.columns)]

    executor = PipelineExecutor(
        ProfileCatalog(), {"core13": binding}, source_factory=lambda _: Source()
    )
    admission = AdmissionService(
        ProfileCatalog(), repository, clock=lambda: datetime(2026, 11, 4, tzinfo=timezone.utc)
    )
    body = {
        "profile": "core13",
        "interfaces": ["web.mr"],
        "mode": "replay",
        "publish": True,
        "plan_version": 2,
        "start_date": "2026-11-01",
        "end_date": "2026-11-03",
    }
    job = admission.submit(body, Actor("synthetic", frozenset({"run"})), "persistent")
    claimed = repository.claim("worker")
    # 新仓储对象模拟worker重启，真实控制库里的租约/计划仍在。
    restarted = PostgresJobRepository(control)
    result = JobRunner(restarted, executor).run(claimed)
    assert result["status"] == "succeeded", result
    assert len(restarted.units(job["job_id"])) == 6
    assert restarted.get_job(job["job_id"])["counts"]["written"] == 1
    # 在真实控制库里验证单元重试状态跨仓储实例保留，且成功日期不重做。
    from medqc_ingest.control.runner import UnitFailure

    second = admission.submit(body, Actor("synthetic", frozenset({"run"})), "persistent-failure")

    class RetryExecutor:
        fail = True

        def execute(self, job, unit):
            if self.fail and unit["source_date"] == "2026-11-01" and unit["phase"] == "extract":
                raise UnitFailure(
                    "synthetic",
                    "synthetic",
                    result={"error_kind": "source_query_error", "sqlstate": "40001"},
                )
            return {"batch_id": 1} if unit["phase"] == "extract" else {"written": 0}

    retry_executor = RetryExecutor()
    assert JobRunner(restarted, retry_executor).run(restarted.claim("worker"))["status"] == "failed"
    completed = [u for u in restarted.units(second["job_id"]) if u["status"] == "succeeded"]
    with closing(psycopg2.connect(**settings[2].connection_kwargs())) as c, c.cursor() as cur:
        # 测试时钟夹具：只把合成failed单元的期限移到过去，不跳过策略判定。
        cur.execute(
            "UPDATE sync_control.job_unit SET record_json=jsonb_set(record_json,"
            "'{retry_at}',to_jsonb('2000-01-01T00:00:00+00:00'::text)) "
            "WHERE job_id=%s AND record_json->'result'->>'retry_policy'='bounded'",
            (second["job_id"],),
        )
        c.commit()
    restarted_again = PostgresJobRepository(control)
    assert second["job_id"] in restarted_again.due_retry_jobs()
    assert restarted_again.retry_transient(second["job_id"], "worker")
    retry_executor.fail = False
    assert (
        JobRunner(restarted_again, retry_executor).run(restarted_again.claim("worker"))["status"]
        == "succeeded"
    )
    after = restarted_again.units(second["job_id"])
    assert after[0]["execution_attempts"] == 2
    assert [u for u in after if u["unit_id"] in {c["unit_id"] for c in completed}] == completed
    with pytest.raises(Exception, match="delivery_activation_required"):
        publish(databases)
    with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM sync_ops.sync_checkpoint")
        assert cur.fetchone()[0] == 0


def extract(settings, spec, text="A", day="2026-11-01", count=1):
    repository = PostgresIngestRepository(settings)
    repository.connect_control()
    start = datetime.fromisoformat(day).replace(tzinfo=timezone(timedelta(hours=8)))
    batch = repository.start_batch(spec.name, start, start + timedelta(days=1), "synthetic")
    repository.begin_data()
    schema = schema_signature(spec.source_columns)[0]
    repository.write_schema(spec.name, schema, spec.source_columns)
    payloads = []
    for i in range(count):
        values = dict.fromkeys(spec.source_columns)
        values.update(institute_id="synthetic", patient_id=f"P{i}", visit_id="V", name=text)
        if "record_content" in values:
            values["record_content"] = "synthetic long clinical document " * 1000
        if spec.name == "web.labtest_item_report":
            values.update(
                patient_id="shared-synthetic-patient",
                test_id="shared-test-id",
                test_item_id="shared-test-item",
            )
        for field in spec.key_fields:
            if values.get(field) is None:
                values[field] = "synthetic-" + field + str(i)
        payloads.append(tuple(values[n] for n in spec.source_columns))
    counts = repository.upsert_raw(
        spec.name,
        schema,
        build_records(spec.source_columns, payloads, spec.key_fields),
        batch,
        start,
        start + timedelta(days=1),
    )
    repository.commit_data()
    repository.mark_batch_succeeded(batch, {"fetched": count, **counts}, "held")
    repository.close()
    return batch


def publish(databases, **kwargs):
    settings, spec = databases
    fault = kwargs.pop("fault", lambda _: None)
    return VersionedPublishService(
        PostgresIngestRepository(settings[0]),
        PostgresCdmRepository(settings[1]),
        revision="synthetic-v1",
        fault=fault,
    ).run(spec, **kwargs)


def test_second_publish_selects_no_history_and_aba_is_new(databases):
    settings, spec = databases
    extract(settings[0], spec, count=50)
    assert publish(databases).selected == 50
    assert publish(databases).selected == 0
    extract(settings[0], spec, "B")
    assert publish(databases).selected == 1
    extract(settings[0], spec, "A")
    assert publish(databases).selected == 1
    assert publish(databases).selected == 0


def test_same_operation_with_different_scope_is_rejected(databases):
    settings, spec = databases
    batch = extract(settings[0], spec)
    operation = str(uuid4())
    publish(databases, operation_id=operation)
    with pytest.raises(Exception, match="delivery_operation_conflict"):
        publish(databases, operation_id=operation, source_date=date(2026, 11, 1), batch_ids=[batch])


@pytest.mark.parametrize("point", ["before_cdm_commit", "after_cdm_commit", "after_ingest_commit"])
def test_commit_gap_recovery_without_duplicate_clinical_write(databases, point):
    settings, spec = databases
    batch = extract(settings[0], spec)
    operation = str(uuid4())

    def fault(stage):
        if stage == point:
            raise RuntimeError("synthetic crash")

    with pytest.raises(RuntimeError, match="synthetic crash"):
        publish(
            databases,
            fault=fault,
            operation_id=operation,
            source_date=date(2026, 11, 1),
            batch_ids=[batch],
        )
    recovered = publish(
        databases, operation_id=operation, source_date=date(2026, 11, 1), batch_ids=[batch]
    )
    assert recovered.written == 1
    assert recovered.confirmed_after_recovery == (0 if point == "before_cdm_commit" else 1)
    assert publish(databases).selected == 0


def test_unchanged_read_date_membership_is_preserved(databases):
    settings, spec = databases
    extract(settings[0], spec)
    second = extract(settings[0], spec, day="2026-11-02")
    assert publish(databases, source_date=date(2026, 11, 2), batch_ids=[second]).selected == 1
    with pytest.raises(Exception, match="delivery_extract_not_succeeded"):
        publish(databases, source_date=date(2026, 11, 1), batch_ids=[second])


def test_mapping_activation_and_explicit_bootstrap(databases):
    from medqc_ingest.delivery import activate_contract, contract_identity

    settings, spec = databases
    extract(settings[0], spec)
    assert publish(databases).selected == 1
    old = contract_identity(spec, "synthetic-v1")
    activate_contract(
        PostgresIngestRepository(settings[0]),
        PostgresCdmRepository(settings[1]),
        spec,
        "synthetic-v2",
        old,
    )
    with pytest.raises(Exception, match="delivery_activation_required"):
        publish(databases)

    def next_publish():
        return VersionedPublishService(
            PostgresIngestRepository(settings[0]),
            PostgresCdmRepository(settings[1]),
            revision="synthetic-v2",
        ).run(spec)

    assert next_publish().selected == 1
    assert next_publish().selected == 0
    import psycopg2

    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("DELETE FROM cdm.mr")  # 合成夹具：模拟目标单独恢复/丢失。
        c.commit()
    # 同映射显式增加activation也重新核对，不复用旧ack。
    activate_contract(
        PostgresIngestRepository(settings[0]),
        PostgresCdmRepository(settings[1]),
        spec,
        "synthetic-v2",
        contract_identity(spec, "synthetic-v2"),
    )
    assert next_publish().selected == 1
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM cdm.mr")
        assert cur.fetchone()[0] == 1


def test_raw_new_version_while_old_publish_commits_remains_pending(databases):
    import threading

    settings, spec = databases
    extract(settings[0], spec, "A")
    exceptions = []
    threads = []

    def update():
        try:
            extract(settings[0], spec, "B")
        except Exception as error:
            exceptions.append(error)

    def fault(point):
        if point == "after_cdm_commit":
            thread = threading.Thread(target=update)
            threads.append(thread)
            thread.start()

    assert publish(databases, fault=fault).selected == 1
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert exceptions == []
    assert publish(databases).selected == 1
    assert publish(databases).selected == 0


def test_legacy_publish_cannot_bypass_active_delivery_contract(databases):
    from medqc_ingest.service import PublishService

    settings, spec = databases
    extract(settings[0], spec)
    publish(databases)
    with pytest.raises(Exception, match="delivery_legacy_publish_disabled"):
        PublishService(
            PostgresIngestRepository(settings[0]), PostgresCdmRepository(settings[1]), 1000
        ).run(spec)


def test_real_commit_response_lost_uses_durable_receipt(databases):
    from medqc_ingest.domain import ErrorKind, IngestError

    settings, spec = databases
    extract(settings[0], spec)
    operation = str(uuid4())

    class LostResponse(PostgresCdmRepository):
        def commit(self):
            super().commit()
            raise IngestError(ErrorKind.CDM_WRITE, "commit_cdm")

    with pytest.raises(IngestError, match="commit_cdm"):
        VersionedPublishService(
            PostgresIngestRepository(settings[0]),
            LostResponse(settings[1]),
            revision="synthetic-v1",
        ).run(spec, operation_id=operation)
    result = publish(databases, operation_id=operation)
    assert (result.selected, result.written, result.confirmed_after_recovery) == (1, 1, 1)
    assert publish(databases).selected == 0
    from medqc_ingest.delivery import inspect_operation

    assert inspect_operation(settings[1], operation)["committed"] is True


def test_contract_error_preserves_raw_and_leaves_version_pending(databases):
    import psycopg2
    from psycopg2 import sql

    settings, spec = databases
    name_column = next(m.target for m in spec.publish.mappings if m.source == "name")
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute(
            sql.SQL("ALTER TABLE cdm.mr ALTER COLUMN {} TYPE varchar(5)").format(
                sql.Identifier(name_column)
            )
        )
        c.commit()
    extract(settings[0], spec, "A" * 118)
    with pytest.raises(Exception, match="target_text_too_long"):
        publish(databases)
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM sync_delivery.receipt")
        assert cur.fetchone()[0] == 0
    with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM sync_delivery.pending WHERE desired>acknowledged")
        assert cur.fetchone()[0] == 1
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute(
            sql.SQL("ALTER TABLE cdm.mr ALTER COLUMN {} TYPE text").format(
                sql.Identifier(name_column)
            )
        )
        c.commit()
    assert publish(databases).written == 1  # 没有再次抽取，仍补发失败版本。


def test_incremental_selection_benchmark(databases):
    import json
    import time

    import psycopg2

    from medqc_ingest.service import PublishService

    settings, spec = databases
    extract(settings[0], spec, count=1000)
    started = time.perf_counter()
    legacy = PublishService(
        PostgresIngestRepository(settings[0]), PostgresCdmRepository(settings[1]), 1000
    ).run(spec)
    legacy_seconds = time.perf_counter() - started
    assert legacy.selected == 1000
    publish(databases)
    started = time.perf_counter()
    assert publish(databases).selected == 0
    unchanged_seconds = time.perf_counter() - started
    extract(settings[0], spec, "B")
    started = time.perf_counter()
    assert publish(databases).selected == 1
    changed_seconds = time.perf_counter() - started
    with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("ANALYZE sync_delivery.pending")
        cur.execute(
            "EXPLAIN (FORMAT JSON,ANALYZE) SELECT source_key_hash FROM "
            "sync_delivery.pending WHERE desired>acknowledged"
        )
        plan = cur.fetchone()[0]
    report = {
        "synthetic_only": True,
        "history_rows": 1000,
        "legacy_selected": 1000,
        "versioned_unchanged_selected": 0,
        "versioned_changed_selected": 1,
        "legacy_seconds": legacy_seconds,
        "unchanged_seconds": unchanged_seconds,
        "one_changed_seconds": changed_seconds,
        "pending_plan": plan,
    }
    output = ROOT / ".tmp/delivery-benchmark.json"
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")


def test_runtime_roles_can_publish_without_ddl_or_revision_update(databases):
    from dataclasses import replace

    import psycopg2

    settings, spec = databases
    with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c:
        c.autocommit = True
        with c.cursor() as cur:
            cur.execute("CREATE ROLE synthetic_publisher LOGIN")
            cur.execute(
                "GRANT USAGE ON SCHEMA cache_raw,sync_ops,sync_delivery TO synthetic_publisher"
            )
            cur.execute(
                "GRANT SELECT ON ALL TABLES IN SCHEMA cache_raw,sync_ops,sync_delivery "
                "TO synthetic_publisher"
            )
            cur.execute(
                "GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA "
                "cache_raw,sync_ops,sync_delivery TO synthetic_publisher"
            )
            cur.execute(
                "GRANT INSERT,UPDATE ON cache_raw.source_record,sync_ops.source_schema,"
                "sync_ops.sync_batch,sync_ops.sync_checkpoint,sync_ops.publish_batch,"
                "sync_ops.publish_lineage,sync_delivery.current_revision,"
                "sync_delivery.pending,sync_delivery.route,sync_delivery.destination_anchor,"
                "sync_delivery.key_owner TO synthetic_publisher"
            )
            cur.execute(
                "GRANT INSERT ON cache_raw.source_record_version,sync_delivery.revision,"
                "sync_delivery.membership,sync_delivery.destination_binding,"
                "sync_delivery.key_contract TO synthetic_publisher"
            )
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c:
        c.autocommit = True
        with c.cursor() as cur:
            cur.execute("GRANT USAGE ON SCHEMA cdm,sync_delivery TO synthetic_publisher")
            cur.execute(
                "GRANT SELECT ON ALL TABLES IN SCHEMA cdm,sync_delivery TO synthetic_publisher"
            )
            cur.execute(
                "GRANT INSERT,UPDATE ON cdm.mr,sync_delivery.receipt TO synthetic_publisher"
            )
            cur.execute(
                "GRANT INSERT ON sync_delivery.contract,sync_delivery.operation,"
                "sync_delivery.operation_item TO synthetic_publisher"
            )
            cur.execute(
                "GRANT USAGE ON SEQUENCE sync_delivery.operation_commit_order_seq "
                "TO synthetic_publisher"
            )
            cur.execute(
                "GRANT UPDATE(bootstrap_required) ON sync_delivery.contract TO synthetic_publisher"
            )
    runtime = [replace(s, user="synthetic_publisher") for s in settings]
    extract(runtime[0], spec)
    assert publish((runtime, spec)).selected == 1
    with (
        closing(psycopg2.connect(**runtime[1].connection_kwargs())) as c,
        c.cursor() as cur,
        pytest.raises(psycopg2.errors.InsufficientPrivilege),
    ):
        cur.execute("ALTER TABLE cdm.mr ADD COLUMN forbidden text")
    with (
        closing(psycopg2.connect(**runtime[0].connection_kwargs())) as c,
        c.cursor() as cur,
        pytest.raises(psycopg2.errors.InsufficientPrivilege),
    ):
        cur.execute("UPDATE sync_delivery.revision SET row_hash='forbidden'")


def test_all_40_contracts_three_date_memberships_and_republish(databases):
    import json

    import psycopg2
    from psycopg2 import sql

    from medqc_ingest.control.accepted import AcceptedManualCatalog

    settings, _ = databases
    catalog = AcceptedManualCatalog(projection_revision="discharge-time-v1").get("accepted_manual")
    types = {"text": "text", "date": "date", "datetime": "timestamp", "timestamptz": "timestamptz"}
    for spec in catalog.specs.values():
        with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c, c.cursor() as cur:
            cur.execute(
                "INSERT INTO sync_ops.source_interface(interface_name,procedure_name,"
                "argument_count,key_fields,publish_target) VALUES(%s,%s,%s,%s::jsonb,%s) "
                "ON CONFLICT DO NOTHING",
                (
                    spec.name,
                    spec.procedure,
                    spec.argument_count,
                    json.dumps(spec.key_fields),
                    spec.publish_target,
                ),
            )
            c.commit()
        with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
            columns = [
                sql.SQL("{} {}").format(sql.Identifier(m.target), sql.SQL(types[m.target_type]))
                for m in spec.publish.mappings
            ]
            cur.execute(
                sql.SQL("CREATE TABLE IF NOT EXISTS cdm.{} ({}, PRIMARY KEY ({}))").format(
                    sql.Identifier(spec.publish.table),
                    sql.SQL(",").join(columns),
                    sql.SQL(",").join(sql.Identifier(k) for k in spec.publish.primary_key),
                )
            )
            c.commit()
        for day in ("2026-11-01", "2026-11-02", "2026-11-03"):
            count = 3 if spec.name == "web.labtest_item_report" else 1
            batch = extract(settings[0], spec, day=day, count=count)
            result = publish(
                (settings, spec), source_date=date.fromisoformat(day), batch_ids=[batch]
            )
            assert result.selected == (count if day == "2026-11-01" else 0), spec.name
        assert publish((settings, spec)).selected == 0
        with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
            cur.execute(
                sql.SQL("SELECT count(*) FROM cdm.{}").format(sql.Identifier(spec.publish.table))
            )
            assert cur.fetchone()[0] == count
            if any(
                m.source == "record_content" and m.target == "record_content"
                for m in spec.publish.mappings
            ):
                cur.execute(
                    sql.SQL("SELECT min(char_length(record_content)) FROM cdm.{}").format(
                        sql.Identifier(spec.publish.table)
                    )
                )
                assert cur.fetchone()[0] > 30000


def test_populated_legacy_ingest_upgrade_is_idempotent_without_fabricated_history(databases):
    from dataclasses import replace

    import psycopg2
    from psycopg2 import sql

    settings, spec = databases
    upgraded = replace(settings[0], database=settings[0].database + "_upgrade")
    with closing(
        psycopg2.connect(host="127.0.0.1", port=PORT, user="postgres", dbname="postgres")
    ) as c:
        c.autocommit = True
        with c.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(upgraded.database)))
    with closing(psycopg2.connect(**upgraded.connection_kwargs())) as c:
        c.autocommit = True
        with c.cursor() as cur:
            for path in sorted((ROOT / "migrations").glob("*.sql")):
                if path.name[:3] < "006":
                    cur.execute(path.read_text(encoding="utf-8"))
    extract(upgraded, spec)
    with closing(psycopg2.connect(**upgraded.connection_kwargs())) as c:
        c.autocommit = True
        with c.cursor() as cur:
            cur.execute("SELECT row_to_json(t)::text FROM cache_raw.source_record t")
            before = cur.fetchall()
            for _ in range(2):
                for path in sorted((ROOT / "migrations").glob("*.sql")):
                    if path.name[:3] >= "006":
                        cur.execute(path.read_text(encoding="utf-8"))
            cur.execute("SELECT row_to_json(t)::text FROM cache_raw.source_record t")
            assert cur.fetchall() == before
            cur.execute("SELECT count(*) FROM sync_delivery.revision")
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT count(*) FROM sync_delivery.membership")
            assert cur.fetchone()[0] == 0
    assert publish(([upgraded, settings[1], settings[2]], spec)).selected == 1


def test_unconfirmed_source_commit_is_not_published(databases):
    import psycopg2

    settings, spec = databases
    batch = extract(settings[0], spec)
    with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute(
            "UPDATE sync_ops.sync_batch SET status='running',finished_at=NULL WHERE batch_id=%s",
            (batch,),
        )
        c.commit()
    with pytest.raises(Exception, match="delivery_source_commit_unconfirmed"):
        publish(databases)
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM cdm.mr")
        assert cur.fetchone()[0] == 0


def _target_name(settings, spec):
    import psycopg2
    from psycopg2 import sql

    column = next(m.target for m in spec.publish.mappings if m.source == "name")
    with closing(psycopg2.connect(**settings.connection_kwargs())) as c, c.cursor() as cur:
        cur.execute(sql.SQL("SELECT {} FROM cdm.mr").format(sql.Identifier(column)))
        return cur.fetchone()[0]


def _epoch(settings):
    import psycopg2

    with closing(psycopg2.connect(**settings.connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT epoch::text FROM sync_delivery.identity")
        return cur.fetchone()[0]


def test_clone_requires_explicit_rebind_and_full_bootstrap(databases):
    from dataclasses import replace

    import psycopg2
    from psycopg2 import sql

    from medqc_ingest.delivery import rebind_destination

    settings, spec = databases
    extract(settings[0], spec, "A")
    publish(databases)
    cloned = replace(settings[1], database="delivery_clone_" + uuid4().hex[:12])
    with closing(
        psycopg2.connect(host="127.0.0.1", port=PORT, user="postgres", dbname="postgres")
    ) as c:
        c.autocommit = True
        with c.cursor() as cur:
            cur.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(cloned.database), sql.Identifier(settings[1].database)
                )
            )
    extract(settings[0], spec, "B")
    publish(databases)
    clone_context = ([settings[0], cloned, settings[2]], spec)
    with pytest.raises(Exception, match="delivery_destination_binding_changed"):
        publish(clone_context)
    assert _target_name(cloned, spec) == "A"
    epoch = _epoch(cloned)
    rebind_destination(PostgresCdmRepository(cloned), epoch)
    assert _epoch(cloned) != epoch
    with pytest.raises(Exception, match="delivery_full_bootstrap_required"):
        publish(clone_context, source_date=date(2026, 11, 1), batch_ids=[1])
    assert publish(clone_context).written == 1
    assert _target_name(cloned, spec) == "B"
    assert publish(clone_context).selected == 0
    assert publish(databases).selected == 0
    with pytest.raises(Exception, match="delivery_rebind_conflict"):
        rebind_destination(PostgresCdmRepository(cloned), epoch)


def test_complete_restore_same_database_requires_rebind(databases, synthetic_pg):
    from medqc_ingest.delivery import rebind_destination

    settings, spec = databases
    binary = Path(os.environ.get("MEDQC_TEST_PG_BIN", r"D:\Program Files\PostgreSQL\18\bin"))
    backup = synthetic_pg / (settings[1].database + ".dump")
    extract(settings[0], spec, "A")
    publish(databases)
    args = ["-h", "127.0.0.1", "-p", str(PORT), "-U", "postgres"]
    subprocess.run(
        [
            str(binary / "pg_dump.exe"),
            *args,
            "-Fc",
            "-f",
            str(backup),
            settings[1].database,
        ],
        check=True,
        capture_output=True,
        timeout=40,
    )
    epoch = _epoch(settings[1])
    extract(settings[0], spec, "B")
    publish(databases)
    # 真实完整恢复，同库名/同OID/同epoch，含临床、回执与序列，不能仅靠地址识别。
    subprocess.run(
        [
            str(binary / "pg_restore.exe"),
            *args,
            "--clean",
            "--if-exists",
            "--exit-on-error",
            "-d",
            settings[1].database,
            str(backup),
        ],
        check=True,
        capture_output=True,
        timeout=40,
    )
    assert _epoch(settings[1]) == epoch
    assert _target_name(settings[1], spec) == "A"
    with pytest.raises(Exception, match="delivery_destination_reconcile_required"):
        publish(databases)
    rebind_destination(PostgresCdmRepository(settings[1]), epoch)
    assert publish(databases).written == 1
    assert _target_name(settings[1], spec) == "B"


def test_bootstrap_refuses_old_operation_then_republishes_new_epoch(databases):
    import psycopg2

    from medqc_ingest.delivery import activate_contract, contract_identity

    settings, spec = databases
    extract(settings[0], spec)
    operation = str(uuid4())

    def crash(stage):
        if stage == "after_cdm_commit":
            raise RuntimeError("synthetic commit gap")

    with pytest.raises(RuntimeError):
        publish(databases, operation_id=operation, fault=crash)
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("DELETE FROM cdm.mr")  # 合成目标故障；按正式显式bootstrap流程核对。
        c.commit()
    activate_contract(
        PostgresIngestRepository(settings[0]),
        PostgresCdmRepository(settings[1]),
        spec,
        "synthetic-v1",
        contract_identity(spec, "synthetic-v1"),
    )
    with pytest.raises(Exception, match="delivery_operation_stale"):
        publish(databases, operation_id=operation)
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM cdm.mr")
        assert cur.fetchone()[0] == 0
        cur.execute(
            "SELECT count(*) FROM sync_delivery.operation WHERE operation_id=%s", (operation,)
        )
        assert cur.fetchone()[0] == 1  # 不删除旧回执来伪造成功。
    assert publish(databases).written == 1
    assert _target_name(settings[1], spec) == "A"


def test_recovery_of_old_operation_does_not_regress_restore_anchor(databases):
    import psycopg2

    settings, spec = databases
    old, new = str(uuid4()), str(uuid4())
    extract(settings[0], spec, "A")
    publish(databases, operation_id=old)
    extract(settings[0], spec, "B")
    publish(databases, operation_id=new)
    assert publish(databases, operation_id=old).confirmed_after_recovery == 1
    with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT operation_id::text FROM sync_delivery.destination_anchor")
        assert cur.fetchone()[0] == new
    assert _target_name(settings[1], spec) == "B"


def _admission_fixture(settings, kind="admission_record"):
    import psycopg2
    from psycopg2 import sql

    from medqc_ingest.control.accepted import AcceptedManualCatalog

    spec = (
        AcceptedManualCatalog(projection_revision="discharge-time-v1")
        .get("accepted_manual")
        .specs["web." + kind]
    )
    types = {"text": "text", "date": "date", "datetime": "timestamp", "timestamptz": "timestamptz"}
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        columns = [
            sql.SQL("{} {}").format(sql.Identifier(m.target), sql.SQL(types[m.target_type]))
            for m in spec.publish.mappings
        ]
        cur.execute(
            sql.SQL("CREATE TABLE cdm.{} ({},PRIMARY KEY({}))").format(
                sql.Identifier(kind),
                sql.SQL(",").join(columns),
                sql.SQL(",").join(sql.Identifier(k) for k in spec.publish.primary_key),
            )
        )
        c.commit()
    return spec


def _admission_raw(settings, spec, document, content, day, patient="P"):
    repository = PostgresIngestRepository(settings)
    try:
        repository.connect_control()
        start = datetime.fromisoformat(day).replace(tzinfo=timezone(timedelta(hours=8)))
        end = start + timedelta(days=1)
        batch = repository.start_batch(spec.name, start, end, "synthetic")
        repository.begin_data()
        schema = schema_signature(spec.source_columns)[0]
        repository.write_schema(spec.name, schema, spec.source_columns)
        payload = dict.fromkeys(spec.source_columns)
        payload.update(
            institute_id="synthetic",
            patient_id=patient,
            visit_id="V",
            documentid=document,
            recordcontent=content,
        )
        counts = repository.upsert_raw(
            spec.name,
            schema,
            build_records(
                spec.source_columns,
                [tuple(payload[k] for k in spec.source_columns)],
                spec.key_fields,
            ),
            batch,
            start,
            end,
        )
        repository.commit_data()
        repository.mark_batch_succeeded(batch, {"fetched": 1, **counts}, "held")
        return batch
    finally:
        repository.close()


@pytest.mark.parametrize("already_versioned", [False, True])
def test_scoped_publish_rejects_collision_with_unselected_old_document(
    databases, already_versioned
):
    import psycopg2

    from medqc_ingest.service import PublishService

    settings, _ = databases
    spec = _admission_fixture(settings)
    _admission_raw(settings[0], spec, "D-old", "OLD admission", "2026-10-28")
    if already_versioned:
        publish((settings, spec))
    else:
        PublishService(
            PostgresIngestRepository(settings[0]), PostgresCdmRepository(settings[1]), 1000
        ).run(spec)
    batch = _admission_raw(settings[0], spec, "D-new", "NEW admission", "2026-11-01")
    with pytest.raises(Exception, match="target_key_not_unique"):
        publish((settings, spec), source_date=date(2026, 11, 1), batch_ids=[batch])
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT record_content FROM cdm.admission_record")
        assert cur.fetchone()[0] == "OLD admission"
    with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM cache_raw.source_record")
        assert cur.fetchone()[0] == 2  # 冲突原始行完整保存。


def test_legacy_ack_without_anchor_fails_closed(databases):
    import psycopg2

    settings, spec = databases
    extract(settings[0], spec)
    publish(databases)
    with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("DELETE FROM sync_delivery.destination_anchor")  # 模拟旧候选只有ack。
        c.commit()
    with pytest.raises(Exception, match="delivery_destination_anchor_required"):
        publish(databases)


def test_new_collision_with_unpublished_old_key_is_rejected_after_bootstrap(databases):
    import psycopg2

    settings, _ = databases
    spec = _admission_fixture(settings)
    _admission_raw(settings[0], spec, "D-old", "OLD admission", "2026-10-28")
    safe = _admission_raw(settings[0], spec, "D-safe", "safe document", "2026-11-01", "Q")
    assert publish((settings, spec), source_date=date(2026, 11, 1), batch_ids=[safe]).written == 1
    # P 的旧文书从未发布，故 CDM 没有它的回执，不能依赖 receipt UNIQUE 兜底。
    new = _admission_raw(settings[0], spec, "D-new", "conflicting document", "2026-11-02")
    with pytest.raises(Exception, match="target_key_not_unique"):
        publish((settings, spec), source_date=date(2026, 11, 2), batch_ids=[new])
    with closing(psycopg2.connect(**settings[1].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("SELECT record_content FROM cdm.admission_record")
        assert cur.fetchall() == [("safe document",)]


def test_missing_key_ownership_stops_before_target_write(databases):
    import psycopg2

    settings, spec = databases
    extract(settings[0], spec, "A")
    publish(databases)
    extract(settings[0], spec, "B")
    with closing(psycopg2.connect(**settings[0].connection_kwargs())) as c, c.cursor() as cur:
        cur.execute("DELETE FROM sync_delivery.key_owner")  # 合成元数据故障。
        c.commit()
    with pytest.raises(Exception, match="delivery_key_ownership_missing"):
        publish(databases)
    assert _target_name(settings[1], spec) == "A"
