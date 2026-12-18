"""通过合成集群和真实抽取、投递验证离线恢复，不读取客户配置。"""

import json
import subprocess
import sys
from contextlib import closing
import psycopg2
import pytest
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401
from test_phase1_postgres import DAY, prepare, row, read, write, Source
from test_upgrade_final import daily
from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.domain import RunMode, advisory_lock_key
from medqc_ingest.service import ExtractService
from medqc_ingest.repositories.postgres import PostgresIngestRepository
import upgrade_final as up
import history_recovery as h


def auth(plan):
    return dict(
        ref="TEST-ONLY",
        sha256=h.digest(plan),
        count=len(h.selected(plan)),
        category=plan["scope"]["category"],
    )


def extract(s, spec, rows):
    return ExtractService(lambda: Source(rows), PostgresIngestRepository(s[0]), 23).run(
        spec, DAY, RunMode.REPLAY, *explicit_window(DAY)
    )


def material(spec, num, **other):
    status, valid = h.STATUS[spec.name]
    values = {spec.key_fields[-1]: str(num).zfill(4), status: valid}
    for k in h.FIELDS[spec.name]:
        values[k] = {
            "sample_datetime": "2025-12-15 11:01:02",
            "received_datetime": "2025-12-15 12:01:02",
            "order_id": " 001^002+003 ",
            "anesthesia_method": " 合成原值 ",
        }[k]
    return row(spec, **(values | other))


def scope(settings, spec, kind="field", keys=None):
    return h.plan_for(settings[:2], spec.name, kind, DAY, DAY, keys, 100, 1)


def key(spec, data):
    return h.digest({k: data[k] for k in spec.key_fields})


@pytest.fixture
def fixture(databases):
    s, _ = databases
    i, c, _ = s
    old = up.specs(up.DISCHARGE_TIME_REVISION)
    new = up.specs(up.UNIFIED_REVISION)
    write(c, (ROOT / "candidate_setup/history-audit.sql").read_text())
    dst = read(c, "SELECT epoch FROM sync_delivery.identity")[0][0]
    # 严格复刻 #217 空待办切换。全 44 合同的实际切换另由 test_upgrade_final 验证。
    for name in up.CHANGED:
        spec = old[name]
        prepare(s, spec.publish.table)
        observed = {
            "web.labtest_master": {"labtest_result_status": None},
            "web.anesthesia_record": {"document_status": "保存"},
            "web.exam_item_report": {"report_status": "已出报告"},
        }[name]
        rows = [material(spec, n, **observed) for n in range(1, 4)]
        if name == "web.labtest_master":
            rows.extend(
                [
                    material(spec, 4, **observed, sample_datetime=None, received_datetime=" "),
                    material(spec, 5, **observed, sample_datetime="not-a-time"),
                    material(spec, 6, **observed, sample_datetime=None),
                ]
            )
        rows.extend(
            material(spec, n, **{h.STATUS[name][0]: v})
            for n, v in enumerate(("删除", "撤销", "作废"), 7)
        )
        status = h.STATUS[name][0]
        rows.append(material(spec, 10, **{status: "取消"}))
        rows.append(material(spec, 11, **{status: None}))
        if name == "web.labtest_master":
            rows.extend(material(spec, x, labtest_result_status=None) for x in [12, 13])
            rows.append(material(spec, 14, labtest_result_status=None, sample_datetime=None))
        assert daily(s, spec, rows).written == len(rows)
        prev = up.queue(h.contract_identity(spec, up.DELIVERY), 1)
        mapping = h.contract_identity(new[name], up.DELIVERY)
        nxt = up.queue(mapping, 2)
        write(
            c,
            "UPDATE sync_delivery.contract SET mapping_hash=%s,activation=2 WHERE interface_name=%s",
            (mapping, name),
        )
        write(i, "UPDATE sync_delivery.route SET active=false WHERE interface_name=%s", (name,))
        write(i, "INSERT INTO sync_delivery.route VALUES(%s,%s,%s,true)", (dst, name, nxt))
        for table, cols in (
            ("key_contract", "source_fields"),
            ("key_owner", "source_key_hash,key_hash"),
        ):
            write(
                i,
                f"INSERT INTO sync_delivery.{table} SELECT interface_name,%s,{cols} FROM sync_delivery.{table} WHERE interface_name=%s AND mapping_hash=%s",
                (nxt, name, prev),
            )
    for file in up.DDL[2:]:
        write(c, (ROOT / file).read_text())
    return s, new


def test_fields(fixture, tmp_path):
    s, new = fixture
    i, c, _ = s
    original = read(c, "SELECT * FROM sync_delivery.receipt ORDER BY 2,3")
    audit = read(c, "SELECT * FROM sync_delivery.operation ORDER BY 1")
    for name in up.CHANGED:
        spec = new[name]
        keys = [key(spec, material(spec, n)) for n in range(1, 4)]
        p = scope(s, spec, keys=keys)
        assert len(h.selected(p)) == 3, p
        assert h.run(s[:2], p, "dry-run")["status"] == "ok"
        assert h.run(s[:2], p, "apply", auth(p))["status"] == "ok"
        assert h.run(s[:2], p, "verify")["status"] == "ok"
        assert all(x["status"] == "verified" for x in h.run(s[:2], p, "apply", auth(p))["results"])
        assert not h.selected(scope(s, spec, keys=keys))
        assert h.run(s[:2], p, "rollback-plan")["status"] == "ok"
        for col in h.FIELDS[name]:
            assert (
                read(c, f"SELECT {col}::text FROM {spec.publish_target} WHERE {col} IS NOT NULL")
                == [(material(spec, 1)[col],)] * 3
            )
        reviews = scope(s, spec, keys=[key(spec, material(spec, n)) for n in range(7, 10)])
        assert all(e["reason"] == "lifecycle_unconfirmed_or_revoked" for e in reviews["entries"])
    assert read(c, "SELECT * FROM sync_delivery.receipt ORDER BY 2,3") == original
    assert read(c, "SELECT * FROM sync_delivery.operation ORDER BY 1") == audit
    spec = new["web.labtest_master"]
    d = {x["key"]: x for x in scope(s, spec)["entries"]}
    assert d[key(spec, material(spec, 4))]["reasons"] == {
        "sample_datetime": "null",
        "received_datetime": "blank",
    }
    assert d[key(spec, material(spec, 5))]["reason"] == "invalid_projection"
    assert d[key(spec, material(spec, 6))]["columns"] == ["received_datetime"]
    assert h.run(s[:2], scope(s, spec), "dry-run")["status"] == "partial"
    spec = new["web.exam_item_report"]
    later = material(
        spec,
        1,
        report_status="已出报告",
        update_time="2025-12-15 16:00:00",
        last_modified_datetime="2025-12-15 16:00:00",
    )
    assert daily(s, spec, [later]).written == 1
    assert daily(s, spec, [later]).selected == 0


def test_insert_and_resume(fixture):
    s, new = fixture
    i, c, _ = s
    for name in up.CHANGED:
        spec = new[name]
        rows = [material(spec, n) for n in (101, 102)]
        extract(s, spec, rows)
        p = scope(s, spec, "row", [key(spec, r) for r in rows])
        assert len(h.selected(p)) == 2, p

        def abort(step):
            if step == "after_cdm":
                raise InterruptedError()

        with pytest.raises(InterruptedError):
            h.run(s[:2], p, "apply", auth(p), abort)
        assert h.run(s[:2], p, "verify")["status"] == "blocked"
        result = h.run(s[:2], p, "resume", auth(p))
        assert [x["status"] for x in result["results"]] == ["ack_only", "insert"], result
        assert h.run(s[:2], p, "verify")["status"] == "ok"
        assert h.run(s[:2], p, "apply", auth(p))["status"] == "ok"
        assert daily(s, spec, rows).selected == 0
        assert read(
            c, "SELECT count(*) FROM sync_delivery.history_action_v1 WHERE run_id=%s", (p["id"],)
        ) == [(2,)]


def test_guards(fixture, tmp_path):
    s, new = fixture
    i, c, _ = s
    spec = new["web.labtest_master"]
    k = key(spec, material(spec, 1))

    def freeze():
        return scope(s, spec, keys=[k])

    p = freeze()

    def blocked():
        assert h.run(s[:2], p, "apply", auth(p))["status"] == "blocked"

    with pytest.raises(h.Block):
        h.run(s[:2], p, "apply", dict(auth(p), sha256="bad"))
    with pytest.raises(h.Block):
        scope(s, spec, keys=[k, k])
    with pytest.raises(h.Block):
        h.plan_for(s[:2], spec.name, "field", DAY, DAY, limit=1, batch=1)
    with pytest.raises(h.Block):
        scope(s, new["web.inpat_drug_order"])
    with closing(psycopg2.connect(**c.connection_kwargs())) as conn, conn.cursor() as q:
        q.execute("SELECT pg_advisory_xact_lock(%s)", (advisory_lock_key("target:" + spec.name),))
        blocked()
    with closing(psycopg2.connect(**c.connection_kwargs())) as conn, conn.cursor() as q:
        q.execute("LOCK TABLE sync_delivery.history_action_v1 IN SHARE UPDATE EXCLUSIVE MODE")
        result = h.run(s[:2], p, "apply", auth(p))
        assert result["status"] == "blocked"
        assert result["results"][0]["reason"] == "lock_busy"

    def stop(stage):
        if stage == "before_cdm":
            raise InterruptedError()

    with pytest.raises(InterruptedError):
        h.run(s[:2], p, "apply", auth(p), stop)
    assert read(c, "SELECT count(*) FROM sync_delivery.history_action_v1") == [(0,)]
    assert freeze()["entries"] == p["entries"]
    write(
        c,
        "UPDATE cdm.labtest_master SET sample_datetime=timestamp '2022-01-01' WHERE test_id='0001'",
    )
    blocked()
    assert freeze()["entries"][0]["reason"] == "value_conflict"
    write(
        c,
        "UPDATE cdm.labtest_master SET sample_datetime=NULL,update_time=timestamp '2020-01-01' WHERE test_id='0001'",
    )
    assert freeze()["entries"][0]["reason"] == "clinical_drift"
    write(c, "DELETE FROM cdm.labtest_master WHERE test_id='0001'")
    assert scope(s, spec, "row", [k])["entries"][0]["reason"] == "receipt_without_target"
    blocked()
    spec = new["web.anesthesia_record"]
    k = key(spec, material(spec, 1))
    p = freeze()
    write(
        i,
        "UPDATE cache_raw.source_record SET payload=payload-'anesthesia_method' WHERE source_key_hash=%s AND interface_name=%s",
        (k, spec.name),
    )
    blocked()
    assert freeze()["entries"][0]["reason"] in ("raw_field_absent", "raw_revision")
    k = key(spec, material(spec, 2))
    p = freeze()
    write(
        i,
        "UPDATE cache_raw.source_record SET source_key=jsonb_set(source_key,'{visit_id}',to_jsonb('other'::text)) WHERE source_key_hash=%s AND interface_name=%s",
        (k, spec.name),
    )
    blocked()
    assert freeze()["entries"][0]["reason"] == "identity"
    k = key(spec, material(spec, 3))
    p = freeze()
    extract(
        s,
        spec,
        [
            material(
                spec,
                3,
                document_status="保存",
                anesthesia_method="changed",
                update_time="2025-12-15 15:00:00",
            )
        ],
    )
    blocked()
    assert freeze()["entries"][0]["reason"] == "receipt_drift"
    spec = new["web.exam_item_report"]
    k = key(spec, material(spec, 1))
    p = freeze()
    write(
        i,
        "DELETE FROM sync_delivery.key_owner WHERE source_key_hash=%s AND interface_name=%s",
        (k, spec.name),
    )
    assert freeze()["entries"][0]["reason"] == "key_owner"
    blocked()
    write(
        c,
        "UPDATE sync_delivery.contract SET activation=activation+1 WHERE interface_name=%s",
        (spec.name,),
    )
    blocked()


def test_cli(fixture, tmp_path):
    s, new = fixture
    i, c, _ = s
    spec = new["web.exam_item_report"]
    path = tmp_path / "plan"
    keys = tmp_path / "keys"
    h.save(keys, json.dumps([key(spec, material(spec, 1))]).encode())
    pw = tmp_path / "passfile"
    h.save(pw, b"127.0.0.1:62996:*:postgres:synthetic\n")
    cmd = [
        sys.executable,
        str(ROOT / "tools/history_recovery.py"),
        "--user",
        "postgres",
        "--passfile",
        str(pw),
        "--ingest",
        i.database,
        "--cdm",
        c.database,
    ]

    def invoke(args, fail=False):
        report = tmp_path / str(h.uuid4())
        proc = subprocess.run(cmd + list(args) + ["--report", str(report)], capture_output=True)
        if fail:
            assert proc.returncode != 0
            return
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        return json.loads(report.read_bytes())

    limits = [
        "--interface",
        spec.name,
        "--keys",
        str(keys),
        "--category",
        "field",
        "--start",
        DAY,
        "--end",
        DAY,
    ]
    assert invoke(limits)["candidates"] == 1
    meta = invoke(["plan", "--plan", str(path)] + limits)
    scope_args = ["--plan", str(path), "--sha256", meta["sha256"]]
    invoke(["apply"] + scope_args, True)
    assert invoke(["dry-run"] + scope_args)["status"] == "ok"
    ref = tmp_path / "approval"
    h.save(ref, json.dumps(auth(json.loads(path.read_bytes()))).encode())
    for phase in ("apply", "resume", "verify", "rollback-plan"):
        args = ["--approval", str(ref)] if phase in ("apply", "resume") else []
        assert invoke([phase] + scope_args + args)["status"] == "ok"
    path.write_bytes(path.read_bytes() + b" ")
    invoke(["apply"] + scope_args + ["--approval", str(ref)], True)


def test_matrix_and_authority():
    from history_matrix import matrix, audit
    from history_surgery import approve
    import sf02_plan94 as sf

    rows = matrix()
    assert len(rows) == 44 and len({r[0] for r in rows}) == 44
    assert sum(r[3] != "否" for r in rows) == 3
    assert sum(r[4] != "否" for r in rows) == 4
    assert len({r[10] for r in rows}) == 41 and all(r[11] for r in rows)
    example = dict(
        interface="web.exam_item_report", day=DAY, reason="receipt_without_target", count=1
    )
    assert audit([example]) == 1
    with pytest.raises(h.Block):
        audit([dict(example, visit_id="synthetic")])
    assert {k: sf.GROUPS[k][0] for k in sf.EXECUTABLE} == {
        "existing43": 43,
        "index45": 45,
        "same_body6": 6,
    }
    for group, extra in (("existing43", None), ("index45", "binding"), ("same_body6", "same_body")):
        d = dict(group=group, sha256="a" * 64, recovery="TEST-ONE")
        if extra:
            with pytest.raises(h.Block):
                approve(group, d, d["sha256"])
            with pytest.raises(h.Block):
                approve(group, dict(d, **{extra: "TEST-ONE"}), d["sha256"])
            d[extra] = "TEST-TWO"
        assert approve(group, d, d["sha256"]).startswith("HR1/" + group + "/")
        with pytest.raises(h.Block):
            approve("existing49", d, d["sha256"])
        with pytest.raises(h.Block):
            approve(group, d, "b" * 64)


def test_drift_and_batch(fixture):
    s, new = fixture
    i, c, _ = s
    spec = new["web.exam_item_report"]
    keys = [key(spec, material(spec, k)) for k in (1, 2, 3)]
    p = scope(s, spec, keys=keys)

    def fail_second(stage):
        if stage == "before_cdm" and read(
            c, "SELECT count(*) FROM sync_delivery.history_action_v1"
        ) == [(1,)]:
            raise InterruptedError()

    with pytest.raises(InterruptedError):
        h.run(s[:2], p, "apply", auth(p), fail_second)
    assert read(c, "SELECT count(*) FROM sync_delivery.history_action_v1") == [(1,)]
    assert h.run(s[:2], p, "resume", auth(p))["status"] == "ok"
    assert h.run(s[:2], p, "resume", dict(auth(p), ref="ALTERED"))["status"] == "blocked"
    write(
        c,
        "UPDATE sync_delivery.receipt SET generation=generation+1 WHERE source_key_hash=%s AND interface_name=%s",
        (keys[0], spec.name),
    )
    assert h.run(s[:2], p, "verify")["status"] == "blocked"
    spec = new["web.anesthesia_record"]
    p = scope(s, spec, keys=[key(spec, material(spec, 1))])
    write(c, "UPDATE cdm.anesthesia_record SET anesthesia_method='drift' WHERE document_id='0002'")
    assert h.run(s[:2], p, "apply", auth(p))["results"][0]["reason"] == "protected_drift"
    write(i, "UPDATE sync_delivery.destination_binding SET binding_hash='changed'")
    assert h.run(s[:2], p, "dry-run")["results"][0]["reason"] == "destination_binding"


def test_null_field_only(fixture):
    from history_preview import scan

    s, new = fixture
    i, c, _ = s
    spec = new["web.labtest_master"]
    keys = [key(spec, material(spec, n)) for n in range(11, 15)]
    with h.session((i, c), spec.name) as (iq, cq):
        result = scan(iq, cq, spec.name, DAY, DAY, 10, keys, ("127.0.0.1", 62996))
        assert result["columns"] == {"sample_datetime": 3, "received_datetime": 4}
    p = scope(s, spec, keys=keys)
    assert len(h.selected(p)) == 4
    assert h.run(s[:2], p, "apply", auth(p))["status"] == "ok"
    assert h.run(s[:2], p, "verify")["status"] == "ok"
    assert read(
        c,
        "SELECT count(*),count(labtest_result_status),count(sample_datetime),count(received_datetime) FROM cdm.labtest_master WHERE test_id BETWEEN '0011' AND '0014'",
    ) == [(4, 0, 3, 4)]
    assert not h.selected(scope(s, spec, keys=keys))
    write(
        c,
        "UPDATE cdm.labtest_master SET received_datetime=timestamp '2000-01-01' WHERE test_id='0012'",
    )
    assert scope(s, spec, keys=[keys[1]])["entries"][0]["reason"] == "value_conflict"
    write(c, "DELETE FROM cdm.labtest_master WHERE test_id='0011'")
    assert scope(s, spec, keys=keys[:1])["entries"][0]["reason"] == "receipt_without_target"
    write(c, "DELETE FROM sync_delivery.receipt WHERE source_key_hash=%s", (keys[2],))
    assert (
        scope(s, spec, keys=[keys[2]])["entries"][0]["reason"]
        == "null_lab_requires_published_field"
    )
    fresh = material(spec, 99, labtest_result_status=None)
    extract(s, spec, [fresh])
    for mode in ("field", "row"):
        assert not h.selected(scope(s, spec, mode, [key(spec, fresh)]))
    for name in up.CHANGED:
        other = new[name]
        assert not h.selected(scope(s, other, keys=[key(other, material(other, 10))]))
        if name != spec.name:
            assert not h.selected(scope(s, other, keys=[key(other, material(other, 11))]))


def test_recovered_operation(fixture):
    s, new = fixture
    i, c, _ = s
    spec = new["web.labtest_master"]
    row = material(spec, 200, labtest_result_status=None)
    assert daily(s, spec, [row]).written == 1
    k = key(spec, row)
    # 模拟普通投递 CDM 已提交、ingest 未持久确认。下一步执行真正 #217 的 recovered 分支。
    write(i, "UPDATE sync_delivery.pending SET acknowledged=0 WHERE source_key_hash=%s", (k,))
    assert daily(s, spec, [row]).written == 0
    assert read(
        c, "SELECT count(*) FROM sync_delivery.operation_item WHERE source_key_hash=%s", (k,)
    ) == [(2,)]
    write(c, "UPDATE cdm.labtest_master SET sample_datetime=NULL WHERE test_id='0200'")
    p = scope(s, spec, keys=[k])
    assert len(h.selected(p)) == 1, p
    assert h.run(s[:2], p, "apply", auth(p))["status"] == "ok"
    assert h.run(s[:2], p, "verify")["status"] == "ok"
    write(
        c,
        "UPDATE sync_delivery.operation SET written=1 WHERE written=0 AND operation_id IN (SELECT operation_id FROM sync_delivery.operation_item WHERE source_key_hash=%s)",
        (k,),
    )
    assert scope(s, spec, keys=[k])["entries"][0]["reason"] == "operation"
    assert h.run(s[:2], p, "verify")["status"] == "blocked"


@pytest.mark.parametrize("size,hit", [(100, 20), (2, 1)])
def test_mixed_receipts(fixture, size, hit):
    s, specs = fixture
    i, c, _ = s
    spec = specs["web.labtest_master"]
    rows = [material(spec, n, labtest_result_status=None) for n in range(300, 300 + size)]
    keys = [key(spec, r) for r in rows]
    assert daily(s, spec, rows[:hit]).written == hit

    def resend(n):
        write(
            i,
            "UPDATE sync_delivery.pending SET acknowledged=0 WHERE source_key_hash=ANY(%s)",
            (keys[:n],),
        )
        result = daily(s, spec, rows)
        print("mixed selected/written", result.selected, result.written)
        return result.selected, result.written

    assert resend(hit) == (size, size - hit)
    assert resend(size) == (size, 0)
    write(c, "UPDATE cdm.labtest_master SET sample_datetime=NULL WHERE test_id>='0300'")

    def freeze():
        return h.plan_for(s[:2], spec.name, "field", DAY, DAY, keys, size, size)

    plan = freeze()
    assert len(h.selected(plan)) == size, plan["entries"][0]
    assert h.run(s[:2], plan, "dry-run")["status"] == "ok"
    if size == 100:
        write(c, "UPDATE sync_delivery.operation SET written=81 WHERE selected=100 AND written=80")
        assert {e["reason"] for e in freeze()["entries"]} == {"mixed_count_unproven"}
        write(c, "UPDATE sync_delivery.operation SET written=80 WHERE selected=100 AND written=81")
        # 当前批次一条已有临床值冲突，其他 99 条仍然分别有证据。
        write(
            c,
            "UPDATE cdm.labtest_master SET sample_datetime=timestamp '2020-01-01' WHERE test_id='0399'",
        )
        assert h.run(s[:2], plan, "apply", auth(plan))["status"] == "blocked"
        plan = freeze()
        assert len(h.selected(plan)) == 99
        assert [e["reason"] for e in plan["entries"] if e["status"] == "review"] == [
            "value_conflict"
        ]
    status = "partial" if size == 100 else "ok"
    for mode in ("dry-run", "apply", "verify", "resume"):
        assert h.run(s[:2], plan, mode, auth(plan))["status"] == status
    assert read(c, "SELECT count(*) FROM sync_delivery.history_action_v1") == [
        (len(h.selected(plan)),)
    ]
    if size == 100:
        assert read(
            c,
            "SELECT sample_datetime=timestamp '2020-01-01' FROM cdm.labtest_master WHERE test_id='0399'",
        ) == [(True,)]
    else:
        write(
            c,
            "UPDATE sync_delivery.receipt SET target_key_hash=repeat('a',64) WHERE source_key_hash=%s",
            (keys[1],),
        )
        assert scope(s, spec, keys=[keys[1]])["entries"][0]["reason"] == "receipt_drift"
        write(
            c,
            "UPDATE sync_delivery.operation_item SET generation=generation+10000 WHERE source_key_hash=%s",
            (keys[0],),
        )
        assert scope(s, spec, keys=[keys[0]])["entries"][0]["reason"] == "operation_epoch"


@pytest.mark.parametrize(
    "name,field,value",
    [
        ("web.exam_item_report", "report_status", "已出报告"),
        ("web.anesthesia_record", "document_status", "保存"),
        ("web.labtest_master", "labtest_result_status", None),
    ],
)
def test_observed_fields_only(fixture, name, field, value):
    from history_preview import scan

    s, specs = fixture
    spec = specs[name]
    k = key(spec, material(spec, 1))
    p = scope(s, spec, keys=[k])
    assert len(h.selected(p)) == 1
    with h.session(s[:2], name) as (i, c):
        result = scan(i, c, name, DAY, DAY, 2, [k], ("127.0.0.1", 62996))
        assert result["counts"] == {"fill": 1}
        assert result["states"] == {("null" if value is None else "observed_match"): 1}
    if name == "web.exam_item_report":
        write(
            s[1], "ALTER TABLE cdm.exam_item_report ADD COLUMN IF NOT EXISTS document_status text"
        )
        write(s[1], "UPDATE cdm.exam_item_report SET document_status='撤销'")
        assert scope(s, spec, keys=[k])["entries"][0]["reason"] == "unverified_target_status"
        write(s[1], "UPDATE cdm.exam_item_report SET document_status=NULL")
    fresh = material(spec, 501, **{field: value})
    extract(s, spec, [fresh])
    for category in ("field", "row"):
        assert not h.selected(scope(s, spec, category, [key(spec, fresh)]))
    write(
        s[1],
        "DELETE FROM sync_delivery.operation_item WHERE source_key_hash=%s AND operation_id IN (SELECT operation_id FROM sync_delivery.operation WHERE interface_name=%s)",
        (k, name),
    )
    assert scope(s, spec, keys=[k])["entries"][0]["reason"] == "operation"
    assert h.run(s[:2], p, "apply", auth(p))["status"] == "blocked"


def test_table_qualified_identity():
    from history_documents import target_identity

    case = ("org", "patient", "visit")
    daily_keys = {target_identity("daily_course_record", case, str(j)) for j in range(715)}
    other = {
        ("cdm", table, *case, str(j))
        for table, start, end in [
            ("senior_course_record", 0, 242),
            ("crisis_value_record", 242, 293),
            ("postsurg_firstcourse_record", 293, 299),
            ("consultation_record", 299, 303),
        ]
        for j in range(start, end)
    }
    assert len(other) == 303 and len(daily_keys - other) == 715
    assert len({k[2:] for k in daily_keys} - {k[2:] for k in other}) == 412  # 旧错误算法反例
    assert len(daily_keys | {("cdm", "daily_course_record", *case, "0")}) == 715
    assert len(daily_keys | {("other", "daily_course_record", *case, "0")}) == 716
    assert 715 + 212 + 2 == 929 and 929 + 187 == 1116
