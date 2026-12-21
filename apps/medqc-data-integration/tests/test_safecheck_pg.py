"""只对一次性三库执行手术安全核查的增量与回退验证。"""

import hashlib
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from datetime import date
from pathlib import Path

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


@pytest.fixture
def prepared(databases, tmp_path):  # noqa: F811
    settings, _ = databases
    i, c, _ = settings
    old = u.specs(u.UNIFIED_REVISION)
    new = u.specs(u.SAFECHECK_REVISION)
    assert len(old) == len(new) == 40
    assert [k for k in old if old[k] != new[k]] == [NAME]
    spec = new[NAME]
    assert old[NAME].source_columns == spec.source_columns
    assert spec.publish.target_columns == (*old[NAME].publish.target_columns, *COLS)
    if not read(c, "SELECT 1 FROM pg_roles WHERE rolname='medqc_owner'"):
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

    def switch(cancel, cut=None):
        with ExitStack() as stack:
            cursors = []
            for cfg in (i, c):
                conn = stack.enter_context(psycopg2.connect(**cfg.connection_kwargs()))
                q = stack.enter_context(conn.cursor())
                q.execute("SET ROLE medqc_owner; SET search_path=pg_catalog")
                cursors.append(q)
            assert len(u.transition(*cursors, apply=True, safecheck=True)) == 1
            plan = u.transition(*cursors, apply=True, safecheck=True)
            assert plan[0][-1]
            if cut is not None:
                cursors[cut].connection.commit()
                cursors[1 - cut].connection.rollback()
            if cancel:
                for q in cursors:
                    q.connection.rollback()

        return plan

    return settings, old, spec, original, switch


def test_incremental(prepared):
    settings, old, spec, original, switch = prepared
    i, c, _ = settings
    before = state(settings)
    owner = read(i, "SELECT * FROM sync_delivery.key_owner")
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
        result, pub = publish_batch(settings, spec, [bad], DAY, RunMode.INCREMENTAL)
        assert result.counts["review_keys"] == 1 and pub.written == pub.selected == 0
        assert result.checkpoint_state == "held"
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


def publish_batch(settings, spec, rows, day, mode):
    i, c, _ = settings
    result = ExtractService(lambda: Source(rows), PostgresIngestRepository(i), 23).run(
        spec, day, mode, *explicit_window(day)
    )
    pub = VersionedPublishService(
        PostgresIngestRepository(i), PostgresCdmRepository(c), revision=u.DELIVERY
    ).run(spec, source_date=date.fromisoformat(day), batch_ids=[result.batch_id])
    return result, pub


def test_mixed(prepared):
    settings, _, spec, original, switch = prepared
    i, c, _ = settings
    switch(False)
    original = dict(original, document_id="prior")
    assert deliver(settings, spec, [original]).written == 1
    checkpoint = "SELECT * FROM sync_ops.sync_checkpoint"
    original_cp = read(i, checkpoint)
    day = "2025-12-16"

    def run(tag, rows, expected, reason="", day=day, mode=RunMode.INCREMENTAL):
        before = read(i, checkpoint)
        result, pub = publish_batch(settings, spec, rows, day, mode)
        counts = result.counts
        reviews = read(
            i, "SELECT reason FROM cache_raw.replay_review WHERE batch_id=%s", (result.batch_id,)
        )
        assert reviews == ([(reason,)] if reason else [])
        versions = read(
            i, "SELECT count(*) FROM sync_delivery.revision WHERE batch_id=%s", (result.batch_id,)
        )[0][0]
        actual = (
            counts["inserted"],
            counts["updated"],
            counts["unchanged"],
            pub.selected,
            pub.written,
        )
        assert actual == expected
        assert counts["fetched"] == len(rows) == sum(actual[:3]) + len(reviews)
        assert counts.get("review_rows", 0) == counts.get("review_keys", 0) == len(reviews)
        assert versions == sum(actual[:2])
        assert read(
            i,
            "SELECT count(*) FROM sync_ops.sync_batch WHERE batch_id=%s AND status='failed'",
            (result.batch_id,),
        ) == [(0,)]
        if reason or mode == RunMode.REPLAY:
            assert result.checkpoint_state == "held" and before == read(i, checkpoint)
        print(
            "MIX",
            tag,
            mode.value,
            counts["fetched"],
            *actual[:3],
            versions,
            *actual[3:],
            len(reviews),
            0,
            result.checkpoint_state,
            reason or "-",
        )
        return result

    prior = read(c, "SELECT * FROM sync_delivery.receipt WHERE activation=2")
    assert len(prior) == 1
    for n, (bad, reason) in enumerate(
        [
            (dict(original, document_status="作废"), "safecheck_status"),
            (
                dict(original, surgeon="旧", last_modified_datetime=DAY + " 00:00:00"),
                "safecheck_older",
            ),
            (dict(original, surgeon="同钟"), "safecheck_same_clock"),
            (
                dict(original, surgeon="", last_modified_datetime=day + " 00:00:02"),
                "safecheck_empty",
            ),
        ],
        1,
    ):
        group = [row(spec, document_id=f"G{n}-{j}", surgeon="正常") for j in range(99)]
        run(str(n), [*group, bad], (99, 0, 0, 99, 99), reason)
        assert read(
            c, "SELECT count(*) FROM cdm.surgery_safecheck_record WHERE surgeon='正常'"
        ) == [(99 * n,)]
        assert prior[0] in read(c, "SELECT * FROM sync_delivery.receipt")
        assert read(
            c, "SELECT surgeon FROM cdm.surgery_safecheck_record WHERE document_id='prior'"
        ) == [("原值",)]
        assert read(
            i,
            "SELECT payload->>'surgeon' FROM cache_raw.source_record "
            "WHERE payload->>'document_id'='prior'",
        ) == [("原值",)]
    fresh = row(spec, document_id="new")
    update = dict(group[0], surgeon="新", last_modified_datetime=day + " 01:00:00")
    mixed = [fresh, group[1], bad, update, group[2]]
    run("5", mixed, (1, 1, 2, 2, 2), reason)
    run("6-repeat", mixed, (0, 0, 4, 0, 0), reason)
    assert original_cp == read(i, checkpoint)
    # 日调度按日期回放，不依赖连续增量水位。
    tomorrow = [row(spec, document_id="tomorrow")]
    run("6-day", tomorrow, (1, 0, 0, 1, 1), day="2025-12-17", mode=RunMode.REPLAY)
    fixed = dict(bad, surgeon="补正")
    result = run("6-fixed", [fresh, group[1], fixed, update, group[2]], (0, 1, 4, 1, 1))
    assert result.checkpoint_state == "advanced"
    assert run("6-next", tomorrow, (0, 0, 1, 0, 0), day="2025-12-17").checkpoint_state == "advanced"
    assert read(
        c, "SELECT surgeon FROM cdm.surgery_safecheck_record WHERE document_id='prior'"
    ) == [("补正",)]
    assert read(i, "SELECT count(*) FROM cache_raw.replay_review") == [(6,)]
    statuses = [
        row(spec, document_id=f"S{n}", document_status=s) for n, s in enumerate([None, " ", "1", 1])
    ]
    run("status", statuses, (3, 0, 0, 3, 3), "safecheck_status", day="2025-12-18")
    assert read(
        c,
        "SELECT document_status FROM cdm.surgery_safecheck_record "
        "WHERE document_id LIKE 'S%%' ORDER BY 1 NULLS FIRST",
    ) == [(None,), (" ",), ("1",)]
    # 不能将合同异常或审计表故障降级为待核。
    clean = [row(spec, document_id=f"fail{n}") for n in range(24)]
    for invalid, location in [
        (dict(bad, surgeon=123), "safecheck_text"),
        (clean[0], "duplicate_key"),
    ]:
        with pytest.raises(IngestError, match=location):
            publish_batch(settings, spec, [*clean, invalid], "2025-12-18", RunMode.INCREMENTAL)
    write(i, "ALTER TABLE cache_raw.replay_review RENAME TO unavailable_review")
    with pytest.raises(IngestError, match="extract_run"):
        publish_batch(
            settings,
            spec,
            [*clean, dict(original, document_status="撤销")],
            "2025-12-18",
            RunMode.INCREMENTAL,
        )
    assert read(
        i,
        "SELECT count(*) FROM cache_raw.source_record WHERE payload->>'document_id' LIKE 'fail%%'",
    ) == [(0,)]


def fingerprint(settings, stage):
    i, c, _ = settings
    tables = [
        (i, "sync_delivery.route"),
        (i, "sync_delivery.key_contract"),
        (i, "sync_delivery.key_owner"),
        (i, "sync_delivery.pending"),
        (c, "sync_delivery.contract"),
        (c, "cdm.surgery_safecheck_record"),
    ]
    values = list(state(settings)) + [read(cfg, f"SELECT * FROM {t}") for cfg, t in tables]
    labels = [
        "ingest_oid",
        "cdm_oid",
        "control_oid",
        "source_epoch",
        "destination_epoch",
        "binding",
        "checkpoint",
        "current_revision",
        "receipt",
        "operation",
        "other_contracts",
    ] + [t for _, t in tables]
    snapshot = {}
    for label, rows in zip(labels, values, strict=True):
        # psycopg2 bytea 默认返回 memoryview，不能使用其包含内存地址的 repr。
        def encode(x):
            return bytes(x).hex() if isinstance(x, memoryview) else str(x)

        data = sorted(json.dumps(r, default=encode, sort_keys=True) for r in rows)
        snapshot[label] = hashlib.sha256(json.dumps(data).encode()).hexdigest()
        print("SNAP", stage, label, len(rows), snapshot[label])
    print(
        "ROUTE",
        stage,
        read(i, "SELECT * FROM sync_delivery.route ORDER BY mapping_hash"),
        read(c, "SELECT * FROM sync_delivery.contract WHERE interface_name=%s", (NAME,)),
    )
    return snapshot


def cancel_unused(settings, expected):
    """仅供本机合成验证。两个提交都已确认，且升级后未使用过新队列。"""
    i, c, _ = settings
    with ExitStack() as stack:
        cursors = []
        for cfg in (i, c):
            conn = stack.enter_context(psycopg2.connect(**cfg.connection_kwargs()))
            q = stack.enter_context(conn.cursor())
            q.execute("SELECT current_setting('cluster_name')")
            u.require(q.fetchone() == ("delivery_synthetic",), "isolated_only")
            q.execute(
                "SET ROLE medqc_owner; SET search_path=pg_catalog; SET LOCAL lock_timeout='3s'"
            )
            cursors.append(q)
        iq, cq = cursors
        iq.execute(
            "LOCK TABLE cache_raw.source_record,sync_delivery.route,sync_delivery.pending,"
            "sync_delivery.key_owner,sync_delivery.key_contract IN SHARE ROW EXCLUSIVE MODE"
        )
        cq.execute(
            "LOCK TABLE sync_delivery.contract,sync_delivery.receipt,sync_delivery.operation,"
            "cdm.surgery_safecheck_record IN SHARE ROW EXCLUSIVE MODE"
        )
        current = u.transition(iq, cq, safecheck=True)
        u.require(current == expected and current[0][-1], "unconfirmed_switch")
        name, a, b, activation, prev, nxt, _ = current[0]
        cq.execute("SELECT epoch FROM sync_delivery.identity")
        dest = cq.fetchone()[0]
        cq.execute(
            "SELECT 1 FROM sync_delivery.operation WHERE interface_name=%s AND "
            "(mapping_hash=%s OR queue_hash=%s) UNION ALL SELECT 1 FROM sync_delivery.receipt "
            "WHERE interface_name=%s AND activation<>%s LIMIT 1",
            (name, b, nxt, name, activation),
        )
        u.require(not cq.fetchone(), "projection_used")
        iq.execute(
            "SELECT 1 FROM sync_delivery.pending WHERE interface_name=%s AND "
            "(mapping_hash=%s OR (mapping_hash=%s AND desired<>acknowledged)) LIMIT 1",
            (name, nxt, prev),
        )
        u.require(not iq.fetchone(), "pending")
        # 只撤销本次切换产生、从未使用的队列副本。原键、原归属及其回执全程保留。
        for table, cols in (
            ("key_contract", "source_fields"),
            ("key_owner", "source_key_hash,key_hash"),
        ):
            iq.execute(
                f"SELECT mapping_hash,{cols} FROM sync_delivery.{table} "
                "WHERE interface_name=%s AND mapping_hash IN (%s,%s)",
                (name, prev, nxt),
            )
            rows = iq.fetchall()
            original = [r[1:] for r in rows if r[0] == prev]
            clone = [r[1:] for r in rows if r[0] == nxt]
            u.require(bool(original) and sorted(original) == sorted(clone), "shadow_drift")
            iq.execute(
                f"DELETE FROM sync_delivery.{table} WHERE interface_name=%s AND mapping_hash=%s",
                (name, nxt),
            )
            u.require(iq.rowcount == len(clone), "clone_count")
        iq.execute(
            "DELETE FROM sync_delivery.route "
            "WHERE destination=%s AND interface_name=%s AND mapping_hash=%s AND active",
            (dest, name, nxt),
        )
        u.require(iq.rowcount == 1, "new_route")
        iq.execute(
            "UPDATE sync_delivery.route SET active=true "
            "WHERE destination=%s AND interface_name=%s AND mapping_hash=%s AND NOT active",
            (dest, name, prev),
        )
        u.require(iq.rowcount == 1, "old_route")
        cq.execute(
            "UPDATE sync_delivery.contract SET mapping_hash=%s,activation=%s "
            "WHERE interface_name=%s AND mapping_hash=%s AND activation=%s "
            "AND NOT bootstrap_required",
            (a, activation, name, b, activation + 1),
        )
        u.require(cq.rowcount == 1, "contract")
        u.require(not u.transition(iq, cq, safecheck=True)[0][-1], "reverse_check")


@pytest.mark.parametrize("side", [0, 1])
def test_half_commit(prepared, side):
    settings, _, _, _, switch = prepared
    switch(False, cut=side)
    fingerprint(settings, f"cut{side}")
    with pytest.raises(ValueError, match="route_drift"):
        switch(False)


def test_committed(prepared, tmp_path):
    settings, old, spec, _, switch = prepared
    i, c, db = settings
    before = fingerprint(settings, "baseline")
    plan = switch(False)
    active = fingerprint(settings, "activated")
    assert {k for k in active if active[k] != before[k]} == {
        "sync_delivery.route",
        "sync_delivery.contract",
        "sync_delivery.key_owner",
        "sync_delivery.key_contract",
    }
    with pytest.raises(ValueError, match="unconfirmed_switch"):
        cancel_unused(settings, None)
    cancel_unused(settings, plan)
    assert before == fingerprint(settings, "cancelled")
    assert read(c, "SELECT " + ",".join(COLS) + " FROM cdm.surgery_safecheck_record") == [
        (None,) * 7
    ]
    legacy = row(old[NAME], document_id="legacy", record_content="old")
    if os.environ.get("SF04_BASELINE"):
        # 本机额外使用已核验的原版 FINAL-04 解压目录，独立进程加载旧源码。
        root = Path(os.environ["SF04_BASELINE"])
        from test_rx01_service_entry import service_cycle

        for migration in sorted((root / "control_migrations").glob("*.sql")):
            write(db, migration.read_text("utf8"))
        service_cycle(db, tmp_path / "old", root, revision=u.UNIFIED_REVISION)
        program = """
import sys,json
from pathlib import Path
from medqc_ingest.config import PostgresSettings
import upgrade_final
assert Path(upgrade_final.__file__).resolve().is_relative_to(Path.cwd()/"tools")
from test_phase1_postgres import row,Source
from test_safecheck_pg import deliver,u,NAME
settings=[PostgresSettings(**dict(v,password_file=Path(v["password_file"])))
          for v in json.load(sys.stdin)]
spec=u.specs(u.UNIFIED_REVISION)[NAME]
import medqc_ingest.delivery as d
assert Path(d.__file__).resolve().is_relative_to(Path.cwd()/"src")
assert deliver(settings,spec,[row(spec,document_id="legacy",record_content="old")]).written==1
print("FINAL04 legacy subprocess publish OK")
"""
        env = dict(
            os.environ,
            PYTHONPATH=os.pathsep.join(
                [
                    str(root / "src"),
                    str(root / "tools"),
                    str(ROOT / "tests"),
                    os.environ["PYTHONPATH"],
                ]
            ),
        )
        subprocess.run(
            [sys.executable, "-c", program],
            env=env,
            cwd=root,
            check=True,
            input=json.dumps([vars(v) for v in settings], default=str),
            text=True,
        )
    else:
        assert deliver(settings, old[NAME], [legacy]).written == 1
    assert read(
        c,
        "SELECT record_content,surgeon FROM cdm.surgery_safecheck_record "
        "WHERE document_id='legacy'",
    ) == [("old", None)]
    legacy_state = fingerprint(settings, "legacy")
    next_plan = switch(False)
    upgraded = fingerprint(settings, "reactivated")
    assert {k for k in upgraded if upgraded[k] != legacy_state[k]} == {
        k for k in active if active[k] != before[k]
    }
    values = {k: "核查" + k for k in COLS}
    new = row(spec, document_id="next", **values)
    assert deliver(settings, spec, [new]).written == 1
    with pytest.raises(ValueError, match="projection_used"):
        cancel_unused(settings, next_plan)
    with pytest.raises(IngestError, match="delivery_activation_required"):
        deliver(settings, old[NAME], [new])
    assert read(
        c,
        "SELECT " + ",".join(COLS) + " FROM cdm.surgery_safecheck_record WHERE document_id='next'",
    ) == [tuple(values.values())]
    final = fingerprint(settings, "published")
    for k in (
        "ingest_oid",
        "cdm_oid",
        "control_oid",
        "source_epoch",
        "destination_epoch",
        "binding",
        "other_contracts",
    ):
        assert final[k] == before[k]
