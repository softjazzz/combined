"""只对一次性三库执行手术安全核查的增量与回退验证。"""

import hashlib
import json
from contextlib import ExitStack
from datetime import date

import check_cdm_reader as gate
import psycopg2
import pytest
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401
from test_phase1_postgres import Source, prepare, read, row, write
from test_upgrade_final import u

from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.delivery import VersionedPublishService, contract_identity
from medqc_ingest.domain import IngestError, RunMode
from medqc_ingest.record_lifecycle import record_contracts
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService

NAME = "web.surgery_safecheck_record"
TABLE = "surgery_safecheck_record"
COLS = (
    "surgery_method",
    "surgeon",
    "surgery_nurse",
    "anesthesiologist",
    "surgeon_statement",
    "anesthesiologist_statement",
    "surg_nurse_statement",
)
DDL = (ROOT / "candidate_setup/safecheck.sql").read_text(encoding="utf8")
DAY = "2025-12-15"


def deliver(settings, spec, rows):
    i, c, _ = settings
    result = ExtractService(lambda: Source(rows), PostgresIngestRepository(i), 23).run(
        spec, DAY, RunMode.INCREMENTAL, *explicit_window(DAY)
    )
    return VersionedPublishService(
        PostgresIngestRepository(i), PostgresCdmRepository(c), revision=u.DELIVERY
    ).run(spec, source_date=date.fromisoformat(DAY), batch_ids=[result.batch_id])


def state(settings):
    i, c, _ = settings
    return (
        *[
            read(x, "SELECT oid FROM pg_database WHERE datname=current_database()")
            for x in settings
        ],
        *[read(x, "SELECT * FROM sync_delivery.identity") for x in (i, c)],
        read(i, "SELECT * FROM sync_delivery.destination_binding"),
        read(i, "SELECT * FROM sync_ops.sync_checkpoint"),
        read(i, "SELECT * FROM sync_delivery.current_revision"),
        read(c, "SELECT * FROM sync_delivery.receipt"),
        read(c, "SELECT * FROM sync_delivery.operation"),
        read(
            c, "SELECT * FROM sync_delivery.contract WHERE interface_name<>%s ORDER BY 1", (NAME,)
        ),
    )


def access(c, phase, tmp_path):
    policy = (ROOT / gate.POLICY).read_bytes()
    (tmp_path / "tools").mkdir(exist_ok=True)
    (tmp_path / gate.POLICY).write_bytes(policy)
    (tmp_path / "MANIFEST.json").write_text(
        json.dumps(
            {
                "projection_revision": u.SAFECHECK_REVISION,
                "cdm_reader_gate": {"policy_sha256": hashlib.sha256(policy).hexdigest()},
            }
        )
    )
    with (
        psycopg2.connect(
            host="127.0.0.1", port=c.port, user="medqc_cdm_ro", dbname=c.database
        ) as ro,
        ro.cursor() as q,
    ):
        return gate.check_access(q, [TABLE], gate.policy_for(tmp_path), phase)[TABLE]


def test_ddl(databases):  # noqa: F811
    settings, _ = databases
    prepare(settings, TABLE)
    c = settings[1]
    with psycopg2.connect(**c.connection_kwargs()) as con, con.cursor() as q:
        for statement in (
            "ALTER TABLE cdm.surgery_safecheck_record ADD COLUMN surgeon text",
            DDL + "ALTER TABLE cdm.surgery_safecheck_record ALTER surgeon TYPE varchar(10)",
            DDL + "ALTER TABLE cdm.surgery_safecheck_record ALTER surgeon SET DEFAULT 'x'",
        ):
            q.execute("SAVEPOINT probe")
            q.execute(statement)
            with pytest.raises(psycopg2.Error, match="safecheck_partial"):
                q.execute(DDL)
            q.execute("ROLLBACK TO probe")
        q.execute(DDL)
        q.execute(DDL)


def test_incremental(databases, tmp_path):  # noqa: F811
    settings, _ = databases
    i, c, _ = settings
    old = u.specs(u.UNIFIED_REVISION)
    new = u.specs(u.SAFECHECK_REVISION)
    assert len(old) == len(new) == 40
    assert [k for k in old if old[k] != new[k]] == [NAME]
    spec = new[NAME]
    assert old[NAME].source_columns == spec.source_columns
    assert spec.publish.target_columns == (*old[NAME].publish.target_columns, *COLS)
    write(c, "CREATE ROLE medqc_owner NOLOGIN; CREATE ROLE medqc_cdm_ro LOGIN")
    epoch = read(i, "SELECT epoch FROM sync_delivery.identity")[0][0]
    for name, item in old.items():
        if name != "web.mr":
            prepare(settings, item.publish.table)
        if name != NAME:
            write(
                c,
                "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash) "
                "VALUES (%s,%s,%s)",
                (name, epoch, contract_identity(item, u.DELIVERY)),
            )
    for meta in record_contracts().values():
        s = meta.spec
        write(
            c,
            "INSERT INTO sync_delivery.contract(interface_name,source_epoch,mapping_hash) "
            "VALUES (%s,%s,%s)",
            (s.name, epoch, contract_identity(s, s.evidence_version)),
        )
    for file in u.DDL[2:]:
        write(c, (ROOT / file).read_text())
    original = row(spec, surgeon="原值", record_content="原正文")
    assert deliver(settings, old[NAME], [original]).written == 1
    before = state(settings)
    owner = read(i, "SELECT * FROM sync_delivery.key_owner")
    assert len(before[-1]) == 43 and len(owner) == 1
    write(
        c,
        "GRANT USAGE ON SCHEMA cdm TO medqc_cdm_ro; GRANT SELECT ("
        + ",".join(old[NAME].publish.target_columns)
        + ") ON cdm.surgery_safecheck_record TO medqc_cdm_ro",
    )
    assert access(c, "preflight", tmp_path)["deferred"] == sorted(COLS)
    write(c, DDL)
    assert access(c, "before", tmp_path)["denied"] == sorted(COLS)
    write(
        c, "GRANT SELECT (" + ",".join(COLS) + ") ON cdm.surgery_safecheck_record TO medqc_cdm_ro"
    )
    acl = access(c, "before", tmp_path)
    assert (acl["status"], acl["access"]) == ("readable", "column")
    for cfg, schemas in ((i, ["sync_delivery", "cache_raw"]), (c, ["cdm", "sync_delivery"])):
        for schema in schemas:
            write(cfg, f"GRANT USAGE ON SCHEMA {schema} TO medqc_owner")
            for (table,) in read(
                cfg, "SELECT tablename FROM pg_tables WHERE schemaname=%s", (schema,)
            ):
                write(cfg, f"ALTER TABLE {schema}.{table} OWNER TO medqc_owner")

    def switch(cancel):
        with ExitStack() as stack:
            cursors = []
            for cfg in (i, c):
                conn = stack.enter_context(psycopg2.connect(**cfg.connection_kwargs()))
                q = stack.enter_context(conn.cursor())
                q.execute("SET ROLE medqc_owner; SET search_path=pg_catalog")
                cursors.append(q)
            assert len(u.transition(*cursors, apply=True, safecheck=True)) == 1
            assert u.transition(*cursors, apply=True, safecheck=True)[0][-1]
            if cancel:
                for q in cursors:
                    q.connection.rollback()

    switch(True)
    assert before == state(settings)
    assert deliver(settings, old[NAME], [original]).written == 0
    before = state(settings)
    switch(False)
    assert before == state(settings)
    assert owner[0] in read(i, "SELECT * FROM sync_delivery.key_owner")
    query = "SELECT " + ",".join(COLS) + " FROM cdm.surgery_safecheck_record"
    assert deliver(settings, spec, [original]).selected == 0
    assert read(c, query) == [(None,) * 7]
    with pytest.raises(IngestError, match="delivery_activation_required"):
        deliver(settings, old[NAME], [original])

    rows = [
        row(
            spec,
            document_id=f"D{j}",
            patient_id="P" + str(j // 2),
            visit_id="V" + str(j // 2),
            anesthesia_method="不发布",
            **{
                k: f" 核查{j}【{k}】'|+^\n" + "长" * (10000 if k.endswith("statement") else 1)
                for k in COLS
            },
        )
        for j in range(3)
    ]
    assert deliver(settings, spec, rows).written == 3
    assert deliver(settings, spec, rows).selected == 0
    with (
        psycopg2.connect(
            host="127.0.0.1", port=c.port, user="medqc_cdm_ro", dbname=c.database
        ) as ro,
        ro.cursor() as q,
    ):
        q.execute(query + " WHERE document_id LIKE 'D%' ORDER BY document_id")
        actual = q.fetchall()
    assert actual == [tuple(r[k] for k in COLS) for r in rows]
    for j, values in enumerate(actual):
        for k, value in zip(COLS, values, strict=True):
            print("READBACK", j, k, len(value), hashlib.sha256(value.encode()).hexdigest())
    empty = row(spec, document_id="E")
    part = row(spec, document_id="F", surgeon="", surgery_nurse="护士")
    assert deliver(settings, spec, [*rows, empty, part]).written == 2
    assert read(c, query + " WHERE document_id IN ('E','F') ORDER BY document_id") == [
        (None,) * 7,
        (None, "", "护士", None, None, None, None),
    ]
    for second in (2, 3):
        changed = dict(
            original, surgeon=f"新值{second}", last_modified_datetime=f"{DAY} 00:00:0{second}"
        )
        assert deliver(settings, spec, [changed]).written == 1
    for bad in (
        original,
        dict(changed, surgeon="同钟"),
        dict(changed, surgeon=" ", last_modified_datetime=DAY + " 00:00:04"),
        *[dict(changed, document_status=x) for x in ("撤销", "删除", "作废", "取消", "无效")],
    ):
        with pytest.raises(IngestError):
            deliver(settings, spec, [bad])
    assert read(
        c, "SELECT surgeon,record_content FROM cdm.surgery_safecheck_record WHERE document_id='001'"
    ) == [("新值3", "原正文")]
    assert read(c, "SELECT count(*) FROM cdm.surgery_safecheck_record") == [(6,)]

    # 跨库提交中断，沿同一 operation 恢复，不产生第二次写入。
    from uuid import uuid4

    def interrupted(stage):
        if stage == "after_cdm_commit":
            raise RuntimeError("cut")

    extra = row(spec, document_id="G", surgeon="中断")
    result = ExtractService(lambda: Source([extra]), PostgresIngestRepository(i), 23).run(
        spec, DAY, RunMode.INCREMENTAL, *explicit_window(DAY)
    )
    args = {
        "source_date": date.fromisoformat(DAY),
        "batch_ids": [result.batch_id],
        "operation_id": str(uuid4()),
    }

    def publish(fault):
        return VersionedPublishService(
            PostgresIngestRepository(i), PostgresCdmRepository(c), revision=u.DELIVERY, fault=fault
        ).run(spec, **args)

    with pytest.raises(RuntimeError, match="cut"):
        publish(interrupted)
    after = read(c, "SELECT * FROM sync_delivery.receipt ORDER BY source_key_hash")
    publish(lambda _: None)
    assert read(c, "SELECT * FROM sync_delivery.receipt ORDER BY source_key_hash") == after
    assert deliver(settings, spec, [extra]).selected == 0
    # 同键无回执的目标不得被新记录接管。
    write(
        c,
        "INSERT INTO cdm.surgery_safecheck_record(institute_id,patient_id,visit_id,"
        "document_id,surgeon) VALUES('001','001','001','H','保留')",
    )
    with pytest.raises(IngestError, match="field_history_conflict"):
        deliver(settings, spec, [row(spec, document_id="H", surgeon="不接管")])
    assert read(c, "SELECT surgeon FROM cdm.surgery_safecheck_record WHERE document_id='H'") == [
        ("保留",)
    ]
