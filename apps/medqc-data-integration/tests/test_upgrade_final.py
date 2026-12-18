"""纯合成升级演练，不接收外部数据库连接。"""

import os
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace
from datetime import date
from pathlib import Path

import psycopg2
import pytest
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401
from test_phase1_postgres import prepare, row, Source, read, write
from test_rx01_service_entry import service_cycle

sys.path.insert(0, str(ROOT / "tools"))
import upgrade_final as u
from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.delivery import VersionedPublishService, contract_identity
from medqc_ingest.domain import RunMode, IngestError
from medqc_ingest.record_lifecycle import record_contracts
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService


def test_scripts():
    import sf02_plan94

    assert {g: sf02_plan94.GROUPS[g][0] for g in sf02_plan94.EXECUTABLE} == {
        "existing43": 43,
        "index45": 45,
        "same_body6": 6,
    }
    tools = (
        "run_sync_control full_cache_schedule stage_discharge_roster stage_discharge_worker "
        "r6_readback check_rx01b_launch check_cdm_reader sf02_plan94 sf02_readonly upgrade_final"
    ).split()
    if (ROOT / "tools/history_recovery.py").exists():
        tools.extend(
            [
                "history_recovery",
                "history_surgery",
                "history_matrix",
                "history_preview",
                "history_documents",
            ]
        )
    if (ROOT / "MANIFEST.json").exists():
        assert set(tools) == {p.stem for p in (ROOT / "tools").glob("*.py")}
    for tool in tools:
        cmd = [sys.executable, str(ROOT / "tools" / (tool + ".py"))]
        subprocess.run(cmd + ["--help"], check=True, capture_output=True)
        assert subprocess.run(cmd + ["--invalid-option"], capture_output=True).returncode
    if (ROOT / "MANIFEST.json").exists():
        import check_cdm_reader

        check_cdm_reader.scope(ROOT)


def daily(settings, spec, rows, day="2025-12-15"):
    ing, cdm, _ = settings
    res = ExtractService(lambda: Source(rows), PostgresIngestRepository(ing), 23).run(
        spec, day, RunMode.REPLAY, *explicit_window(day)
    )
    return VersionedPublishService(
        PostgresIngestRepository(ing), PostgresCdmRepository(cdm), revision=u.DELIVERY
    ).run(spec, source_date=date.fromisoformat(day), batch_ids=[res.batch_id])


def baseline(spec):
    return row(
        spec, **({"order_id": " 001^002+003 "} if spec.name == "web.exam_item_report" else {})
    )


def history(settings):
    i, c, db = settings
    return (
        read(db, "SELECT job_id,status,record_json FROM sync_control.job ORDER BY job_id"),
        read(c, "SELECT * FROM cdm.surgery_record ORDER BY document_id"),
        read(i, "SELECT * FROM sync_ops.sync_checkpoint ORDER BY interface_name"),
        read(db, "SELECT * FROM sync_control.job_unit ORDER BY unit_id"),
        read(c, "SELECT * FROM sync_delivery.receipt ORDER BY interface_name,source_key_hash"),
        read(c, "SELECT * FROM sync_delivery.operation ORDER BY operation_id"),
        read(i, "SELECT * FROM sync_delivery.current_revision ORDER BY generation"),
        read(
            c,
            "SELECT * FROM sync_delivery.contract WHERE interface_name NOT IN %s ORDER BY 1",
            (u.CHANGED,),
        ),
    )


def test_upgrade(databases, tmp_path):
    settings, _ = databases
    i, c, db = settings
    root = Path(os.environ.get("RX01B_ROOT", str(ROOT)))
    assert read(
        db,
        "SELECT current_setting('cluster_name'),current_setting('server_version_num')::int/10000",
    ) == [("delivery_synthetic", 16)]
    write(
        db,
        "CREATE ROLE medqc_owner NOLOGIN; CREATE ROLE medqc_cdm_ro LOGIN; "
        "ALTER ROLE medqc_cdm_ro SET default_transaction_read_only=on",
    )
    for file in ("001_job_control.sql", "002_retry_lookup.sql"):
        write(db, (root / "control_migrations" / file).read_text())
    write(
        db,
        """INSERT INTO sync_control.job(job_id,idempotency_key,request_hash,status,created_at,updated_at,record_json)
        SELECT id,id::text,repeat('a',64),st,now(),now(),
        jsonb_build_object('job_id',id,'created_at',now(),'updated_at',now(),'request',jsonb_build_object('profile','accepted_manual','plan_version',2),'idempotency_key',id::text,'request_hash',repeat('a',64),'status',st)
        FROM (SELECT gen_random_uuid() id,CASE WHEN n<=702 THEN 'succeeded'
        WHEN n<=709 THEN 'failed' ELSE 'completed_with_source_limitations' END st
        FROM generate_series(1,713)n) s""",
    )
    write(
        db,
        """INSERT INTO sync_control.job_unit(unit_id,job_id,sequence,status,record_json)
        SELECT uid,job_id,0,'failed',jsonb_build_object('unit_id',uid,'job_id',job_id,'status','failed',
        'execution_attempts',1,'retry_at','2000-01-01T00:00:00+00:00','result',jsonb_build_object('retry_policy','bounded'))
        FROM (SELECT gen_random_uuid() uid,job_id FROM sync_control.job WHERE status='failed' LIMIT 1) f""",
    )
    old, new = u.specs(u.DISCHARGE_TIME_REVISION), u.specs(u.UNIFIED_REVISION)
    epoch = read(i, "SELECT epoch FROM sync_delivery.identity")[0][0]
    for name, spec in old.items():
        if name != "web.mr":
            prepare(settings, spec.publish.table)
        if name in u.CHANGED:
            assert daily(settings, spec, [baseline(spec)]).written == 1
        else:
            write(
                c,
                "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash) "
                "VALUES(%s,%s,%s)",
                (name, epoch, contract_identity(spec, u.DELIVERY)),
            )
    write(
        i,
        """INSERT INTO sync_ops.sync_checkpoint
        (interface_name,last_window_start,last_window_end,last_batch_id,records_total)
        SELECT interface_name,window_start,window_end,batch_id,rows_fetched
        FROM sync_ops.sync_batch WHERE interface_name IN %s""",
        (u.CHANGED,),
    )
    for meta in record_contracts().values():
        s = meta.spec
        write(
            c,
            "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash) "
            "VALUES(%s,%s,%s)",
            (s.name, epoch, contract_identity(s, s.evidence_version)),
        )
    write(
        c,
        """CREATE TABLE cdm.surgery_record AS SELECT 'synthetic' institute_id,'P'||n patient_id,
          'V'||n visit_id,'D'||n document_id,'body'||n surgery_process FROM generate_series(1,644)n;
          GRANT USAGE ON SCHEMA cdm TO medqc_cdm_ro;
          GRANT SELECT ON ALL TABLES IN SCHEMA cdm TO medqc_cdm_ro""",
    )
    for cfg, schemas in (
        (db, ["sync_control"]),
        (i, ["sync_delivery", "cache_raw"]),
        (c, ["cdm", "sync_delivery"]),
    ):
        for schema in schemas:
            write(
                cfg,
                f"ALTER SCHEMA {schema} OWNER TO medqc_owner;GRANT USAGE ON SCHEMA {schema} TO medqc_owner",
            )
            for (table,) in read(
                cfg, "SELECT tablename FROM pg_tables WHERE schemaname=%s", (schema,)
            ):
                write(cfg, f"ALTER TABLE {schema}.{table} OWNER TO medqc_owner")
    before = history(settings)
    assert list(map(len, before)) == [713, 644, 3, 1, 3, 3, 3, 41]
    if root != ROOT:
        service_cycle(db, tmp_path / "old", root, revision=u.DISCHARGE_TIME_REVISION)
    else:
        for role in ("medqc_job_worker", "medqc_job_api"):
            write(
                db,
                f"CREATE ROLE {role} LOGIN; GRANT USAGE ON SCHEMA sync_control TO {role};"
                f"GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA sync_control TO {role}",
            )
    print("old snapshots", list(map(len, before)))
    pg = Path(os.environ["MEDQC_TEST_PG_BIN"])
    for cfg in settings:
        subprocess.run(
            [
                str(pg / "pg_dump"),
                "-h",
                "127.0.0.1",
                "-p",
                str(cfg.port),
                "-U",
                "postgres",
                "-Fc",
                "-f",
                str(tmp_path / cfg.database),
                cfg.database,
            ],
            check=True,
        )
    with ExitStack() as stack:
        conns = [
            stack.enter_context(psycopg2.connect(**cfg.connection_kwargs())) for cfg in settings
        ]
        iq, cq, q = [stack.enter_context(x.cursor()) for x in conns]
        for cur in (iq, cq, q):
            cur.execute("SET ROLE medqc_owner; SET search_path=pg_catalog")
        assert u.schema_state(q, cq) == "absent"
        for kind, result in (("text", "partial"), ("integer", "conflict")):
            cq.execute("SAVEPOINT inject")
            cq.execute("ALTER TABLE cdm.exam_item_report ADD COLUMN order_id " + kind)
            assert u.schema_state(q, cq) == result
            with pytest.raises(ValueError, match=result):
                u.migrate(q, cq)
            cq.execute("ROLLBACK TO inject")
        for cur in (q, cq):
            cur.execute("SAVEPOINT interruption")
        assert u.migrate(q, cq)
        for cur in (q, cq):
            cur.execute("ROLLBACK TO interruption")
        assert u.schema_state(q, cq) == "absent"
        assert u.migrate(q, cq) and not u.migrate(q, cq)
        cq.execute("SAVEPOINT drift")
        cq.execute(
            "UPDATE sync_delivery.contract SET mapping_hash=repeat('b',64) WHERE interface_name='web.mr'"
        )
        with pytest.raises(ValueError, match="unchanged_mapping"):
            u.transition(iq, cq, apply=True)
        cq.execute("ROLLBACK TO drift")
        assert len(u.transition(iq, cq, apply=True)) == 3
        assert all(r[-1] for r in u.transition(iq, cq, apply=True))
    assert history(settings) == before
    service_cycle(db, tmp_path / "new", provision=False, retries=2, revision=u.UNIFIED_REVISION)
    assert history(settings) == before
    assert read(db, "SELECT count(*) FROM sync_control.job WHERE next_retry_at IS NOT NULL") == [
        (0,)
    ]
    for name, vals in zip(
        u.CHANGED,
        (
            {"anesthesia_method": "synthetic"},
            {"order_id": " 001^002+003 "},
            {"sample_datetime": "2025-12-15 11:00:00", "received_datetime": "2025-12-15 11:04:00"},
        ),
    ):
        spec = new[name]
        assert daily(settings, spec, [baseline(spec)]).selected == 0
        with pytest.raises(IngestError, match="delivery_activation_required"):
            daily(settings, old[name], [baseline(old[name])])

        def fresh(key, fields):
            return row(spec, **{spec.key_fields[-1]: key}, **fields)

        rows = [fresh("002", vals), fresh("003", {})]
        assert daily(settings, spec, rows).written == 2
        assert daily(settings, spec, rows).selected == 0
        with psycopg2.connect(
            host="127.0.0.1", port=c.port, user="medqc_cdm_ro", dbname=c.database
        ) as ro:
            with ro.cursor() as r:
                r.execute(
                    "SELECT "
                    + ",".join(k + "::text" for k in vals)
                    + " FROM "
                    + spec.publish_target
                    + " ORDER BY "
                    + next(
                        m.target for m in spec.publish.mappings if m.source == spec.key_fields[-1]
                    )
                )
                assert r.fetchall() == [
                    tuple(None for k in vals),
                    tuple(vals.values()),
                    tuple(None for k in vals),
                ]
        # 同一完整键出现更高代际时，旧回执转入当前映射。
        changed = row(spec, **vals)
        for field in ("last_modified_datetime", "update_time"):
            if field in changed:
                changed[field] = "2025-12-15 12:00:00"
        assert daily(settings, spec, [changed]).written == 1
        assert daily(settings, spec, [changed]).selected == 0
        assert read(
            c,
            "SELECT count(*) FROM sync_delivery.receipt r JOIN sync_delivery.contract m "
            "USING(interface_name,mapping_hash,activation) WHERE interface_name=%s",
            (name,),
        ) == [(3,)]
    assert history(settings)[:4] == before[:4]
    restored = []
    for cfg in settings:
        target = replace(
            cfg,
            database=(
                cfg.database[:-14] + "20991030121212" if cfg == db else cfg.database + "_restore"
            ),
        )
        admin = psycopg2.connect(**cfg.connection_kwargs())
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute("CREATE DATABASE " + target.database)
        admin.close()
        subprocess.run(
            [
                str(pg / "pg_restore"),
                "-e",
                "-h",
                "127.0.0.1",
                "-p",
                str(cfg.port),
                "-U",
                "postgres",
                "-d",
                target.database,
                str(tmp_path / cfg.database),
            ],
            check=True,
        )
        restored.append(target)
    assert history(restored) == before
    assert read(
        restored[2],
        "SELECT count(*) FROM information_schema.columns WHERE table_schema='sync_control' "
        "AND table_name='job' AND column_name='binding_identity'",
    ) == [(0,)]
    if root != ROOT:
        service_cycle(
            restored[2],
            tmp_path / "rollback",
            root,
            provision=False,
            revision=u.DISCHARGE_TIME_REVISION,
        )
        assert history(restored) == before
    print("restored snapshots", list(map(len, history(restored))))
