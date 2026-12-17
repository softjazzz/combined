"""真实 CLI 子进程、控制库与投递链路。仅替换源端响应。"""

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401
from test_phase1_jdbc import SQLTimeoutException
from test_phase1_postgres import ORDERS, Source, prepare, read, row, send, write

from medqc_ingest.adapters.cache import JdbcFailure
from medqc_ingest.control.bootstrap import build_control
from medqc_ingest.control.pipeline import PipelineBinding, PipelineExecutor
from medqc_ingest.control.runner import JobRunner
from medqc_ingest.domain import RunMode

DAY = "2026-12-15"


def test_cli_double_replay(databases, tmp_path, monkeypatch):  # noqa: F811
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 17, tzinfo=tz)

    monkeypatch.setattr("medqc_ingest.periop_replay.datetime", Clock)
    settings, _ = databases
    ingest, cdm, control = settings
    for migration in sorted((ROOT / "control_migrations").glob("*.sql")):
        write(control, migration.read_text("utf8"))
    for role in ("medqc_job_api", "medqc_job_worker"):
        write(control, f"CREATE ROLE {role} LOGIN")
        write(control, f"GRANT USAGE ON SCHEMA sync_control TO {role}")
        write(control, f"GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control TO {role}")
    token = tmp_path / "token"
    token.write_text(uuid4().hex, encoding="ascii")
    tokens = tmp_path / "tokens.json"
    tokens.write_text(
        json.dumps(
            {
                "tokens": [
                    {"token": token.read_text(), "actor_id": "synthetic", "permissions": ["run"]}
                ]
            }
        )
    )
    passfile = tmp_path / "test.pgpass"
    passfile.write_text(f"127.0.0.1:{control.port}:*:*:synthetic")
    approval = ROOT / "contracts/accepted-manual-approval.json"
    profile = "accepted_manual"
    for role in ("api", "worker"):
        cfg = {
            "postgres": {
                "host": "127.0.0.1",
                "port": control.port,
                "user": "medqc_job_" + role,
                "database": control.database,
                "passfile": str(passfile),
            },
            "catalog": {profile: {"enabled": True, "ready": True}},
            "profile_approvals": {
                profile: {
                    "file": str(approval),
                    "sha256": hashlib.sha256(approval.read_bytes()).hexdigest(),
                }
            },
            "api": {"tokens_file": str(tokens)},
            "worker": {"bindings_file": str(tmp_path / "unused.json"), "automatic_retries": 0},
        }
        (tmp_path / (role + ".json")).write_text(json.dumps(cfg), encoding="utf8")

    services = build_control(tmp_path / "worker.json")
    names = ["web." + n for n in ORDERS]
    assert len(set(services.catalog.get(profile).specs) - set(names)) == 38
    for name in ORDERS:
        spec = prepare(settings, name)
        send(settings, spec, [row(spec, order_status="停止")], "2026-12-16", RunMode.INCREMENTAL)

    def checkpoints():
        return read(ingest, "SELECT * FROM sync_ops.sync_checkpoint ORDER BY interface_name")

    water = checkpoints()
    assert len(water) == 2
    calls = []
    fail = True
    interfaces = sorted(services.catalog.get(profile).specs)
    for interface in interfaces:
        if interface not in names and interface != "web.mr":
            prepare(settings, interface.split(".")[1])

    replacement = False

    class Reply(Source):
        def query(self, spec, arguments):
            if fail:
                calls.append(spec.name)
                if spec.name in names:
                    raise JdbcFailure("jdbc_call", monotonic(), SQLTimeoutException())
                return super().query(spec, arguments)
            assert tuple(arguments) == (DAY, DAY) and spec.name in names
            calls.append(spec.name)
            field = "brand_name" if spec.name == "web.inpat_drug_order" else "order_name"
            item = row(
                spec,
                order_id="002",
                order_status="新开",
                **{field: "replacement" if replacement else "original"},
            )
            self.rows = [item] if replacement else [row(spec, order_status="新开"), item]
            return super().query(spec, arguments)

    executor = PipelineExecutor(
        services.catalog,
        {
            profile: PipelineBinding(
                SimpleNamespace(adapter="synthetic", host="127.0.0.1", port=1, namespace="test", user="synthetic"),
                ingest,
                cdm,
                delivery_revision="discharge-time-v1",
            ),
        },
        source_factory=lambda _: Reply([]),
    )
    queue = services.repository
    runner = JobRunner(queue, executor)

    def cli(*args):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "medqc_ingest.control.cli",
                "--config",
                str(tmp_path / "api.json"),
                "--token-file",
                str(token),
                "job",
                *args,
            ],
            env=dict(os.environ, PYTHONPATH=os.getenv("MEDQC_REVIEW_SRC", str(ROOT / "src"))),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def submit(mode, suffix="v1"):
        return cli(
            "submit",
            "--profile",
            profile,
            "--plan-version",
            "2",
            "--interface",
            names[0],
            "--interface",
            names[1],
            "--start",
            DAY,
            "--end",
            DAY,
            "--mode",
            mode,
            "--no-publish" if mode == "dry" else "--publish",
            "--idempotency-key",
            f"sf01-orders-20261215-{mode if mode == 'dry' else 'publish'}-{suffix}",
        )["job_id"]

    def consume(job_id, status="succeeded"):
        job = queue.claim("isolated")
        assert job["job_id"] == job_id
        result = runner.run(job)
        state = cli("show", job_id)
        assert result["status"] == state["status"] == status, state["units"]
        assert checkpoints() == water
        return state

    original = cli(
        "submit",
        "--profile",
        profile,
        "--plan-version",
        "2",
        *(a for n in interfaces for a in ("--interface", n)),
        "--start",
        DAY,
        "--end",
        DAY,
        "--mode",
        "replay",
        "--publish",
        "--idempotency-key",
        "synthetic-failed-day",
    )
    failed = runner.run(queue.claim("isolated"))
    assert failed["status"] == "failed"
    old = cli("show", original["job_id"])
    assert sorted(calls) == interfaces
    assert {u["interface_name"] for u in old["units"] if u["status"] != "succeeded"} == set(names)
    assert len(old["units"]) == 80
    assert checkpoints() == water
    fail = False
    calls.clear()
    assert len(consume(submit("dry"))["units"]) == 2
    assert read(ingest, "SELECT count(*) FROM sync_ops.sync_batch") == [(42,)]
    first = submit("replay")
    for i in range(2):
        state = consume(
            first if not i else submit("replay", "v2"), "completed_with_source_limitations"
        )
        assert state["counts"]["order_older_window"] == 2
        assert all(
            u["status"] == "source_limited" for u in state["units"] if u["phase"] == "publish"
        )
        assert len(state["units"]) == 4
        for unit in state["units"]:
            assert unit["interface_name"] in names
            if unit["phase"] == "extract":
                assert unit["result"]["checkpoint_state"] == "held"
                assert unit["result"]["counts"]["order_older_window"] == 1
        assert state["counts"]["written"] == (0 if i else 2)
        assert read(cdm, "SELECT count(*) FROM sync_delivery.receipt") == [(4,)]
        for name in ORDERS:
            assert read(cdm, f"SELECT order_status FROM cdm.{name} ORDER BY order_id") == [
                ("停止",),
                ("新开",),
            ]
        if not i:
            assert submit("replay") == first and queue.claim("isolated") is None
    assert sorted(calls) == sorted(names * 3)
    assert read(ingest, "SELECT count(*) FROM sync_delivery.revision") == [(4,)]
    assert read(ingest, "SELECT count(*) FROM sync_ops.sync_batch") == [(46,)]
    assert old == cli("show", original["job_id"])

    # 不指定版本，验证旧版回放同样透出冲突，且不发布。
    legacy = cli(
        "submit",
        "--profile",
        profile,
        "--interface",
        names[0],
        "--interface",
        names[1],
        "--start",
        DAY,
        "--end",
        DAY,
        "--mode",
        "replay",
        "--no-publish",
        "--idempotency-key",
        "sf01-legacy-replay",
    )
    state = consume(legacy["job_id"], "completed_with_source_limitations")
    assert state["counts"]["order_older_window"] == 2
    assert all(u["status"] == "source_limited" for u in state["units"])
    assert read(cdm, "SELECT count(*) FROM sync_delivery.receipt") == [(4,)]

    # 仅名称替换也须经实际控制面透出部分完成，不能误记为零行成功。
    replacement = True
    state = consume(submit("replay", "name-change"), "completed_with_source_limitations")
    assert state["counts"]["order_name_conflict"] == 2
    assert state["counts"]["written"] == 0
    assert read(cdm, "SELECT count(*) FROM sync_delivery.receipt") == [(4,)]


def test_padded_status_guards(databases):  # noqa: F811
    from medqc_ingest.control.pipeline import explicit_window
    from medqc_ingest.domain import IngestError, project_record
    from medqc_ingest.repositories.postgres import PostgresCdmRepository

    settings, _ = databases
    statuses = ["撤销 ", "\t停止\u3000", "\u00a0作废\r", "执行"]
    for name in ORDERS:
        spec = prepare(settings, name)
        originals = [
            row(spec, order_id=str(i), order_status=status) for i, status in enumerate(statuses)
        ]
        assert send(settings, spec, originals)[1].written == 4
        bad = [
            dict(
                old,
                order_status="执行" if i < 3 else " 新开 ",
                last_modified_datetime="2025-12-15 00:00:03",
                update_time="2025-12-15 00:00:03",
            )
            for i, old in enumerate(originals)
        ]
        result, pub = send(settings, spec, bad)
        assert result.counts["order_terminal_change"] == 4
        assert pub.written == 0
        expected = [(s,) for s in statuses]
        assert (
            read(
                settings[0],
                "SELECT payload->>'order_status' FROM cache_raw.source_record "
                "WHERE interface_name=%s ORDER BY payload->>'order_id'",
                (spec.name,),
            )
            == expected
        )
        # 独立测试目标端，避免抽取已拦截而 SQL 保护从未执行。
        for item in bad:
            repo = PostgresCdmRepository(settings[1])
            repo.begin()
            try:
                projected = project_record(spec, item, explicit_window("2025-12-15")[0])
                with pytest.raises(IngestError, match="supply_version_target"):
                    repo.upsert_target(spec.publish, [projected])
            finally:
                repo.rollback()
                repo.close()
        assert (
            read(settings[1], f"SELECT order_status FROM cdm.{name} ORDER BY order_id") == expected
        )
        same = dict(bad[0], order_status=" 撤销")
        assert send(settings, spec, [same])[1].written == 1
        assert read(settings[1], f"SELECT order_status FROM cdm.{name} WHERE order_id='0'") == [
            (" 撤销",)
        ]


def test_status_review_and_optional_clock(databases):  # noqa: F811
    settings, _ = databases
    for name, status in zip(ORDERS, ("撤销", "停止"), strict=True):
        spec = prepare(settings, name)
        old = row(spec, order_status=status)
        null = row(spec, order_status="新开", order_id="002", update_time=None)
        tied = row(spec, order_status="新开", order_id="003")
        assert send(settings, spec, [old, null, tied])[1].written == 3
        result, pub = send(
            settings,
            spec,
            [
                dict(old, order_status="新开", update_time="2025-12-15 00:00:02"),
                dict(null, order_status="核实", last_modified_datetime="2025-12-15 00:00:03"),
                dict(tied, order_status="执行", update_time="2025-12-15 00:00:04"),
                dict(tied, order_id="004"),
            ],
        )
        assert result.counts["order_terminal_change"] == result.counts["order_clock_conflict"] == 1
        assert pub.selected == pub.written == 2
        assert read(settings[1], f"SELECT order_status FROM cdm.{name} ORDER BY order_id") == [
            (status,),
            ("核实",),
            ("新开",),
            ("新开",),
        ]
        assert read(
            settings[0],
            "SELECT count(*) FROM sync_delivery.membership WHERE batch_id=%s",
            (result.batch_id,),
        ) == [(2,)]
        assert read(
            settings[0],
            "SELECT count(*) FROM sync_delivery.revision WHERE interface_name=%s",
            (spec.name,),
        ) == [(5,)]


def test_guarded_batches(databases):  # noqa: F811
    from medqc_ingest.control.pipeline import explicit_window
    from medqc_ingest.domain import project_record
    from medqc_ingest.repositories.postgres import PostgresCdmRepository

    settings, _ = databases
    spec = prepare(settings, ORDERS[0])
    rows = [
        project_record(spec, row(spec, order_id=str(i)), explicit_window(DAY)[0])
        for i in range(1001)
    ]
    repo = PostgresCdmRepository(settings[1])
    repo.begin()
    actual = repo._connection
    statements = []

    class Trace:
        def cursor(self):
            cursor = actual.cursor()

            def execute(sql, args):
                statements.append(sql.split()[0])
                return cursor.execute(sql, args)

            from contextlib import nullcontext

            return nullcontext(SimpleNamespace(execute=execute, fetchall=cursor.fetchall))

    try:
        repo._connection = Trace()
        assert repo.upsert_target(spec.publish, rows) == 1001
        assert statements == ["INSERT"] * 3
        statements.clear()
        assert repo.upsert_target(spec.publish, rows) == 0
        assert statements == ["INSERT", "SELECT"] * 3
    finally:
        repo._connection = actual
        repo.rollback()
        repo.close()


def test_unchanged_order_older_membership(databases):  # noqa: F811
    from datetime import date

    from medqc_ingest.control.cache_day_proof import verify_cache_day

    settings, _ = databases
    ingest, cdm, _ = settings
    for name in ORDERS:
        spec = prepare(settings, name)
        first = row(spec, order_status="核实")
        latest, _ = send(settings, spec, [first], "2026-12-15")
        for rows in ([first], [first, dict(first, order_id="002")]):
            result, _ = send(settings, spec, rows, "2026-12-14")
            assert result.counts["unchanged"] == 1
            assert result.counts["inserted"] == len(rows) - 1
            assert read(
                ingest,
                "SELECT m.source_date,a.last_batch_id,m.generation=old.generation "
                "FROM sync_delivery.membership m JOIN cache_raw.source_record a "
                "USING(interface_name,source_key_hash) JOIN sync_delivery.membership old "
                "USING(interface_name,source_key_hash) WHERE m.batch_id=%s AND old.batch_id=%s",
                (result.batch_id, latest.batch_id),
            ) == [(date(2026, 12, 14), latest.batch_id, True)]
            operation, selected, written = read(
                cdm,
                "SELECT operation_id::text,selected,written FROM sync_delivery.operation "
                "ORDER BY commit_order DESC LIMIT 1",
            )[0]
            verify_cache_day(
                PipelineBinding(None, ingest, cdm),
                date(2026, 12, 14),
                {
                    spec.name: {
                        "batch": result.batch_id,
                        "operation": operation,
                        "selected": selected,
                        "written": written,
                    }
                },
            )
        held, _ = send(settings, spec, [dict(first, order_status="执行")], "2026-12-14")
        assert held.counts["order_older_window"] == 1


def test_order_clock_preflight(databases):  # noqa: F811
    from contextlib import closing

    import psycopg2

    settings, _ = databases
    for name in ORDERS:
        spec = prepare(settings, name)
        old = row(spec, order_status="核实")
        missing = dict(old, order_id="002", last_modified_datetime=None)
        send(settings, spec, [old, missing], "2026-12-14")
        result, pub = send(
            settings,
            spec,
            [
                dict(old, order_status="停止", last_modified_datetime="2025-12-15 00:00:02"),
                dict(missing, order_status="停止", update_time="2025-12-15 00:00:02"),
            ],
            "2026-12-15",
        )
        assert result.counts["order_clock_conflict"] == 1 and pub.written == 1

    def check(db, layer):
        sql = (ROOT / "tools" / f"order_clock_{layer}.sql").read_text("utf8")
        with closing(psycopg2.connect(**db.connection_kwargs())) as conn, conn.cursor() as cur:
            conn.autocommit = True
            for statement in sql.split(";"):
                if statement.strip():
                    cur.execute(statement)
                    if cur.description:
                        rows = cur.fetchall()
            return rows

    assert [r[1:3] for r in check(settings[1], "cdm")] == [(2, 1), (2, 1)]
    history = check(settings[0], "ingest")
    assert sum(r[5] for r in history) == 2
    assert sum(r[4] for r in history if r[1:4] == ("forward", "to_terminal", "advanced")) == 2
