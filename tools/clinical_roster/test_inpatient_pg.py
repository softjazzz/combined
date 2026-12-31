"""只允许本机独立 PG16，测试与保留的演示底册也分库。"""

import os
from contextlib import closing
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from psycopg2.extras import Json
import inpatient as w

pytestmark = pytest.mark.skipif(
    os.environ.get("ROSTER_PG_TEST") != "1", reason="仅显式隔离回归"
)
H = timedelta(hours=1)


def sql(db, stmt, args=()):
    with closing(w.connect(db)) as c, c, c.cursor() as q:
        q.execute(stmt, args)
        if q.description:
            return q.fetchall()


@pytest.fixture(scope="module", autouse=True)
def lab():
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(w, "SOURCE", "inpatient_fixture_test_v4")
        mp.setattr(w, "TARGET", "inpatient_cdm_test_v4")
        w.init()
        w.init()
        yield


@pytest.fixture
def case():
    last = sql(w.TARGET, "select cutoff from ward.checkpoint")
    t = last[0][0] + H if last else datetime.now(w.ZONE).replace(microsecond=0)
    k = ["DEMO_CL", "DEMO_" + uuid4().hex, "DEMO_1"]
    return k, t


def put(k, t, table="admission_record", key="DEMO_doc", at=0, deleted=False, **attrs):
    clock = w.TABLES[table][1]
    if w.TABLES[table][0] in w.DOC:
        attrs.setdefault("record_content", "  合成记录\n")
    sql(
        w.SOURCE,
        f"""insert into fixture.{table} values(%s,%s,%s,%s,%s,%s,null,%s,%s,%s)
    on conflict(institute_id,patient_id,visit_id,{"order_id" if table.startswith("inpat") else "test_id" if table == "labtest_master" else "document_id"})
    do update set {clock}=excluded.{clock},last_modified_time=excluded.last_modified_time,is_deleted=excluded.is_deleted,attrs=excluded.attrs""",
        [*k, key, None if at is None else t + at * H, t, t, deleted, Json(attrs)],
    )


def get(k, table="ward.roster", cols="status"):
    return sql(
        w.TARGET,
        "select "
        + cols
        + " from "
        + table
        + " where institute_id=%s and patient_id=%s and visit_id=%s",
        k,
    )


def status(k):
    return get(k)[0][0]


def test_no_binding_late_documents_and_exit(case):
    k, t = case
    put(k, t, "inpat_nondrug_order", order_status="新开")
    w.tick(t)
    assert status(k) == "NEW"
    put(k, t)
    put(k, t, "first_course_record")
    put(k, t, "senior_course_record", at=None)
    put(k, t, "consultation_record", at=None)
    w.tick(t + H)
    assert get(k, cols="status,formal_host,verified_inpatient") == [
        ("HIGH", None, False)
    ]
    assert get(k, "ward.senior_course_record", "record_content") == [("  合成记录\n",)]
    assert w.tick(t + H)["published"] == 0
    w.tick(t + 73 * H)
    assert status(k) == "SILENT"
    put(k, t + 74 * H, "daily_course_record")
    w.tick(t + 74 * H)
    assert status(k) == "HIGH"
    put(k, t + 75 * H, "discharge_record", at=2)
    w.tick(t + 75 * H)
    assert status(k) == "LEAVING"
    w.tick(t + 77 * H)
    assert status(k) == "OUT"
    assert not get(k, "ward.daily_course_record", "document_id")
    assert len(get(k, "cdm.daily_course_record", "document_id")) == 1


@pytest.mark.parametrize("dept", ["血液透析科", "眼科", "内科"])
def test_specialty_is_not_exclusion(case, dept):
    k, t = case
    for i in (0, 10, 20):
        put(
            k,
            t - i * 24 * H,
            "inpat_drug_order",
            key=f"DEMO_{i}",
            dept_name=dept,
            order_status="新开",
        )
    w.tick(t)
    assert status(k) == "C2"
    put(k, t, "surgery_record", at=None)
    w.tick(t)
    assert status(k) == "C1"
    put(k, t, at=-510)
    w.tick(t)
    assert status(k) == "HIGH"


def test_cache_requires_mapping_and_rejects_drift(case):
    k, t = case
    host = ["DEMO_HOST", k[1], "DEMO_other"]
    put(k, t)
    put(host, t, "exam_item_report", record_content="报告", order_id="DEMO_X")
    w.tick(t)
    assert not get(k, "cdm.exam_item_report", "order_id")
    sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, host))
    w.tick(t)
    assert get(k, "cdm.exam_item_report", "order_id") == [("DEMO_X",)]
    other = k[:2] + ["DEMO_new"]
    sql(w.SOURCE, "update fixture.binding set native=%s where host=%s", (other, host))
    w.tick(t)
    assert status(k) == "CONFLICT"
    assert not get(other, "cdm.exam_item_report", "order_id")


@pytest.mark.parametrize(
    "offset,deleted,body",
    [
        (0, False, "相同时间"),
        (-1, False, "旧版"),
        (1, True, "删除"),
        (1, False, "\u2002"),
    ],
)
def test_protect_and_recover(case, offset, deleted, body):
    k, t = case
    put(k, t)
    put(k, t, "daily_course_record")
    w.tick(t)
    put(
        k,
        t + offset * H,
        "daily_course_record",
        at=-offset,
        deleted=deleted,
        record_content=body,
    )
    put(k, t + H, "nursing_record")
    w.tick(t + H)
    assert status(k) == "NEW"
    assert not get(k, "ward.daily_course_record", "document_id")
    assert get(k, "ward.roster", "coverage")[0][0]["daily_course_record"]["held"]
    assert get(k, "cdm.daily_course_record", "record_content") == [("  合成记录\n",)]
    assert len(get(k, "cdm.nursing_record", "record_content")) == 1
    put(k, t + 2 * H, "daily_course_record", at=-2, record_content="修订")
    w.tick(t + 2 * H)
    assert get(k, "ward.daily_course_record", "record_content") == [("修订",)]


def test_all_contracts(case):
    k, t = case
    sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, k))
    for table in w.TABLES:
        put(k, t, table, at=None if table == "discharge_record" else 0)
    w.tick(t)
    for table in w.TABLES:
        assert len(get(k, "cdm." + table, "patient_id")) == 1
    assert status(k) == "LEAVING"


def test_fail_atomic_restart(case, monkeypatch):
    k, t = case
    put(k, t)
    with monkeypatch.context() as mp:

        def crash(*args):
            raise RuntimeError("interrupt")

        mp.setattr(w, "decide", crash)
        with pytest.raises(RuntimeError, match="interrupt"):
            w.tick(t)
    assert not get(k, "cdm.admission_record", "document_id")
    w.tick(t)
    assert status(k) == "NEW"
    with pytest.raises(ValueError, match="cutoff_regression"):
        w.tick(t - H)


def test_guard_and_competition(case):
    with pytest.raises(ValueError, match="isolated_database_only"):
        w.connect("medqc_sync_cdm")
    with closing(w.connect(w.TARGET)) as c, c.cursor() as q:
        q.execute("select pg_advisory_xact_lock(6348303)")
        with pytest.raises(ValueError, match="busy"):
            w.tick(case[1])


def test_native_document_increment(case):
    k, t = case
    for tab, clock in (
        ("admission_record", "admission_time"),
        ("daily_course_record", "record_time"),
        ("consultation_record", "consultation_time"),
        ("senior_course_record", "round_time"),
    ):
        sql(
            w.SOURCE,
            f"insert into public.{tab}(institute_id,patient_id,visit_id,document_id,record_content,{clock},last_modified_time) values (%s,%s,%s,'DEMO_X','初稿',%s,%s)",
            [*k, t if clock.startswith(("admission", "record")) else None, t],
        )
    w.tick(t)
    assert status(k) == "HIGH"
    sql(
        w.SOURCE,
        "update public.consultation_record set record_content='  补记  ', last_modified_time=%s where patient_id=%s",
        [t + 80 * H, k[1]],
    )
    w.tick(t + 80 * H)
    assert status(k) == "SILENT"
    assert get(k, "cdm.consultation_record", "record_content") == [("  补记  ",)]
    sql(
        w.SOURCE,
        "update public.consultation_record set is_deleted=B'1' where patient_id=%s",
        [k[1]],
    )
    w.tick(t + 81 * H)
    assert status(k) == "SILENT"
    assert get(k, "ward.roster", "coverage")[0][0]["consultation_record"]["held"] == [
        "deletion_review"
    ]
    assert get(k, "cdm.consultation_record", "record_content") == [("  补记  ",)]


def test_native_cache_after_exit(case):
    k, t = case
    put(k, t, at=-2)
    put(k, t, "discharge_record")
    w.tick(t)
    host = ["DEMO_CACHE", k[1], "DEMO_host"]
    sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, host))
    data = dict(
        zip(w.ID, host),
        document_id="DEMO_report",
        report_time=(t - H).isoformat(),
        result="合成结果",
    )
    sql(
        w.SOURCE,
        "insert into cache_raw.source_record values('web.labtest_item_report',%s,%s,%s)",
        (k[1], Json(data), t + H),
    )
    w.tick(t + H)
    assert status(k) == "OUT"
    assert get(k, "cdm.labtest_item_report", "result") == [("合成结果",)]
    assert not get(k, "ward.labtest_item_report", "result")


def test_same_patient_different_visits(case):
    k, t = case
    other = k[:2] + ["DEMO_2"]
    put(k, t)
    put(other, t, "inpat_drug_order", order_status="新开", at=-80)
    w.tick(t)
    assert status(k) == "NEW" and status(other) == "C2"
    assert not get(other, "cdm.admission_record", "document_id")


def test_target_drift(case):
    k, t = case
    put(k, t, "daily_course_record")
    w.tick(t)
    sql(
        w.TARGET,
        "update cdm.daily_course_record set record_content='保留' where patient_id=%s",
        (k[1],),
    )
    put(k, t + H, "daily_course_record", record_content="修订")
    w.tick(t + H)
    assert status(k) == "C2"
    assert get(k, "ward.roster", "coverage")[0][0]["daily_course_record"]["held"] == [
        "target_drift"
    ]
    assert get(k, "cdm.daily_course_record", "record_content") == [("保留",)]


def test_future_event(case):
    k, t = case
    put(k, t, at=1)
    w.tick(t)
    assert not get(k, "cdm.admission_record", "patient_id")
    w.tick(t + H)
    assert status(k) == "NEW"


def test_native_order_stop(case):
    k, t = case
    put(k, t, "inpat_drug_order", order_status="新开")
    w.tick(t)
    put(k, t + H, "inpat_drug_order", at=-1, order_status="核实")
    w.tick(t + H)
    assert get(k, "cdm.inpat_drug_order", "order_status") == [("核实",)]


def test_cache_owner_and_revision(case):
    a, t = case
    b = [a[0], a[1] + "B", a[2]]
    for k in (a, b):
        put(k, t)
        put(k, t, "daily_course_record")
        sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, k))

    def report(k, when, text, order="DEMO_ORDER"):
        payload = dict(
            zip(w.ID, k),
            document_id="DEMO_EX",
            exam_id="DEMO_E",
            item_id="DEMO_I",
            order_id=order,
            report_time=t.isoformat(),
            last_modified_datetime=when.isoformat(),
            record_content=text,
        )
        sql(
            w.SOURCE,
            """insert into cache_raw.source_record values('web.exam_item_report',%s,%s,%s)
             on conflict(interface_name,source_key) do update set payload=excluded.payload""",
            (a[1], Json(payload), t),
        )

    report(a, t, "初始")
    w.tick(t)
    report(a, t + H, "修订")
    w.tick(t + H)
    assert get(a, "ward.exam_item_report", "record_content") == [("修订",)]
    report(a, t + 2 * H, "异常", "DEMO_WRONG")
    w.tick(t + 2 * H)
    assert status(a) == "HIGH" and get(a, "ward.daily_course_record", "document_id")
    assert not get(a, "ward.exam_item_report", "record_content")
    report(b, t + 3 * H, "修订")
    w.tick(t + 3 * H)
    w.tick(t + 4 * H)
    assert get(a, "cdm.exam_item_report", "record_content") == [("修订",)]
    assert not get(b, "cdm.exam_item_report", "record_content")
    assert status(b) == "HIGH" and status(a) == "HIGH"
    assert sql(
        w.TARGET,
        "select outcome from ward.history where source_table='exam_item_report' and source_key[2]=%s",
        (b[1],),
    ) == [("source_owner_drift",)]


def test_pk_override(case):
    k, t = case
    sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, k))
    put(k, t, "labtest_master", test_id="DEMO_WRONG")
    w.tick(t)
    assert not get(k, "cdm.labtest_master", "test_id")
    assert get(k, "ward.roster", "coverage")[0][0]["labtest_master"]["held"] == [
        "field_contract"
    ]


@pytest.mark.parametrize(
    "field,value",
    [("visit_type", "门诊"), ("drug_type", "出院带药"), ("visit_type", "未知")],
)
def test_real_order_markers(case, field, value):
    k, t = case
    sql(
        w.SOURCE,
        f"insert into public.inpat_drug_order(institute_id,patient_id,visit_id,order_id,prescribed_time,order_status,{field}) values(%s,%s,%s,'DEMO_O',%s,'新开',%s)",
        [*k, t, value],
    )
    w.tick(t)
    assert status(k) == "C2"
    put(k, t, at=-120)
    w.tick(t + H)
    assert status(k) == "SILENT"


def test_discharge_completion(case):
    k, t = case
    put(k, t, at=-72)
    put(k, t, "discharge_record", at=None)
    w.tick(t)
    assert status(k) == "LEAVING"
    put(k, t + H, "discharge_record", at=-1)
    w.tick(t + H)
    assert status(k) == "OUT"
    put(k, t + 2 * H, "discharge_record", at=-1)
    w.tick(t + 2 * H)
    assert status(k) == "CONFLICT"
    assert get(k, "cdm.discharge_record", "discharge_time")[0][0] == t.replace(
        tzinfo=None
    )


def test_midnight(case):
    k, t = case
    day = (t + timedelta(days=1)).replace(hour=0, minute=0, second=0)
    before = day - timedelta(minutes=5)
    other = [k[0], k[1] + "L", k[2]]
    put(k, before, at=-12)
    put(k, before, "first_course_record", dept_name="内科")
    put(k, before, "daily_course_record", record_content="午夜前")
    sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, k))
    put(
        k,
        before,
        "exam_item_report",
        record_content="原报告",
        exam_id="DEMO_E",
        item_id="DEMO_I",
        order_id="DEMO_O",
    )
    w.tick(before)
    put(other, day + H / 2)
    put(k, day + H / 2, "discharge_record")
    put(
        k, day + H, "daily_course_record", key="DEMO_late", at=-3, record_content="迟写"
    )
    put(k, day + H, "first_course_record", at=-1 - 5 / 60, dept_name="外科")
    put(
        k,
        day + H * 1.5,
        "exam_item_report",
        at=-1.5 - 5 / 60,
        record_content="新报告",
        exam_id="DEMO_E",
        item_id="DEMO_I",
        order_id="DEMO_O",
    )
    w.tick(day + H * 2)
    assert status(k) == "OUT" and status(other) == "NEW"
    assert get(k, "cdm.exam_item_report", "record_content") == [("新报告",)]
    snap = sql(w.TARGET, "select snapshot from ward.daily where cutoff=%s", (day,))[0][
        0
    ]
    rows = [r for r in snap["rows"] if r["native"] in (k, other)]
    assert len(rows) == 1 and rows[0]["native"] == k and rows[0]["department"] == "内科"
    assert {m["data"]["record_content"] for m in rows[0]["materials"]} == {
        "  合成记录\n",
        "午夜前",
        "原报告",
    }
    assert not rows[0]["verified_inpatient"]
    assert rows[0]["coverage"]["clinical"]["completeness"] == "partial"
    w.tick(day + H * 3)
    assert sql(w.TARGET, "select snapshot from ward.daily where cutoff=%s", (day,)) == [
        (snap,)
    ]


def test_plan_never_implies_discharge(case):
    k, t = case
    put(k, t)
    sql(w.SOURCE, "insert into fixture.exit_plan values(%s,%s)", (k, t))
    w.tick(t)
    assert status(k) == "LEAVING"
    w.tick(t + 96 * H)
    assert status(k) == "LEAVING"
    put(k, t + 97 * H, "daily_course_record")
    w.tick(t + 97 * H)
    assert status(k) == "HIGH"


def test_missing_midnight_cannot_reconstruct(case):
    _, t = case
    day = (t + timedelta(days=2)).replace(hour=0, minute=0, second=0)
    with closing(w.connect(w.TARGET)) as c, c.cursor() as q:
        with pytest.raises(ValueError, match="missing_recent_snapshot"):
            w.midnight.freeze(q, day, day + 2 * H, w.decide, w.CACHE)
        with pytest.raises(ValueError, match="hospital_midnight_only"):
            w.midnight.freeze(q, day, day - H, w.decide, w.CACHE)


def test_exit_and_reverse_activity(case):
    k, t = case
    put(k, t, at=-48)
    put(k, t, "discharge_record", at=None)
    put(k, t, "inpat_drug_order", order_status="新开")
    w.tick(t)
    put(k, t + H, "discharge_record", at=-3)
    w.tick(t + H)
    assert status(k) == "CONFLICT"
    assert not get(k, "ward.active", "patient_id")


@pytest.mark.parametrize(
    "mode", ["clash", "replace", "binding", "simultaneous", "legacy"]
)
def test_v5_origin(case, mode):
    a, t = case
    b = [a[0], a[1] + "B", a[2]]
    c = [a[0], a[1] + "C", a[2]]
    for k in (a, b):
        put(k, t)
        sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, k))

    def report(origin, k):
        name = a[1] + origin
        sql(
            w.SOURCE, "delete from cache_raw.source_record where source_key=%s", (name,)
        )
        if k:
            payload = dict(
                zip(w.ID, k),
                document_id="DEMO_R",
                exam_id="DEMO_E",
                item_id="DEMO_I",
                record_content=origin,
                report_time=t.isoformat(),
                last_modified_datetime=t.isoformat(),
            )
            sql(
                w.SOURCE,
                "insert into cache_raw.source_record values('web.exam_item_report',%s,%s,%s)",
                (name, Json(payload), t),
            )

    report("X", a)
    w.tick(t)
    if mode == "binding":
        sql(w.SOURCE, "update fixture.binding set native=%s where host=%s", (c, a))
        w.tick(t + H)
        assert status(a) == "CONFLICT"
        report("X", None)
        w.tick(t + 2 * H)
        assert status(a) == "CONFLICT"
        sql(w.SOURCE, "update fixture.binding set native=%s where host=%s", (a, a))
        report("X", a)
    elif mode == "legacy":
        sql(
            w.TARGET,
            "delete from ward.cache_owner where interface_name='exam_item_report' and host_key=%s",
            (a + ["DEMO_R"],),
        )
        w.tick(t + H)
        assert not get(a, "ward.exam_item_report", "record_content")
        assert sql(
            w.TARGET,
            "select problem from ward.current_item where source_table='exam_item_report' and source_key=%s",
            (a + ["DEMO_R"],),
        ) == [("legacy_cache_owner_unverified",)]
    elif mode == "replace":
        report("X", b)
        w.tick(t + H)
        report("X", None)
        w.tick(t + 2 * H)
        report("Y", b)
    else:
        if mode == "clash":
            report("X", None)
        report("Y", a)
        w.tick(t + H)
        report("Y", b)
    put(c, t + 3 * H)
    w.tick(t + 3 * H)
    w.tick(t + 4 * H)
    assert status(c) == "NEW"
    assert get(b, "cdm.exam_item_report", "record_content") == (
        [("Y",)] if mode == "replace" else []
    )
    assert get(a, "cdm.exam_item_report", "record_content") == [("X",)]
    if mode == "binding":
        assert status(a) == "NEW" and get(a, "ward.exam_item_report", "record_content")


def test_v5_gate(case):
    base, t = case
    day = (t + 24 * H).replace(hour=0, minute=0, second=0)
    before = day - H / 12

    def key(label):
        return [base[0], base[1], base[2] + label]

    def reg(label, at, ok=True, status="有效", deleted=False):
        sql(
            w.SOURCE,
            "insert into fixture.registration values(%s,%s,%s,%s,%s)",
            (key(label), at, ok, status, deleted),
        )

    reg("B", before)
    reg("AB", before)
    reg("planned", before)
    put(key("planned"), before, "discharge_record", at=3)
    reg("wrong", before - H)
    reg("null", None)
    reg("bad", before, False)
    reg("future", before + 2 * H)
    reg("void", before, status="已撤销")
    reg("del", before, deleted=True)
    for label in ("AB", "wrong", "A", "four"):
        put(key(label), before, document_status="有效")
    put(key("futureA"), before, at=2)
    put(key("deleted"), before, deleted=True)
    put(key("unknown"), before, document_status="待核")
    put(key("content"), before, at=None)
    put(key("frac"), before - timedelta(microseconds=123))
    put(key("lost"), before, at=-120)
    put(
        key("lost"),
        before - timedelta(microseconds=1),
        "daily_course_record",
        at=-1 + 1 / 3600000000,
    )
    for label in (
        "none",
        "null",
        "bad",
        "future",
        "void",
        "del",
        "deleted",
        "futureA",
        "unknown",
        "content",
    ):
        put(key(label), before, "inpat_drug_order", order_status="新开")
    sql(
        w.SOURCE,
        "insert into fixture.binding values(%s,%s)",
        (key("four"), key("four")),
    )
    for table in ("nursing_record", *w.CACHE):
        put(key("four"), before, table)
    for i, value in enumerate((0, "0")):
        put(
            key("Z" + str(i)),
            before,
            "inpat_drug_order",
            visit_type=value,
            order_status="新开",
        )
    for i, code in enumerate(sorted(w.midnight.INVALID)):
        k = key("invalid" + str(i))
        put(k, before, at=-120)
        put(k, before, "daily_course_record", document_status=code)
    put(key("A"), before, "daily_course_record", document_status="已撤销")
    put(key("A"), before, "first_course_record", document_status="有效")
    w.tick(before)
    sql(w.SOURCE, "delete from fixture.registration where native=%s", (key("B"),))
    put(key("none"), day + H, at=-2)
    w.tick(day + 2 * H)

    def frozen():
        return sql(w.TARGET, "select snapshot from ward.daily where cutoff=%s", (day,))[
            0
        ][0]

    snap = frozen()
    rows = {
        r["visit_id"][len(base[2]) :]: r
        for r in snap["rows"]
        if r["patient_id"] == base[1]
    }
    assert set(rows) == {"A", "B", "AB", "content", "frac", "four"}
    assert all(
        not r["verified_inpatient"]
        and r["coverage"]["clinical"]["completeness"] == "partial"
        and r["admission_basis"]["eligible"]
        for r in rows.values()
    )
    for label in ("A", "B", "AB"):
        assert rows[label]["admission_basis"]["type"] == label
    assert rows["B"]["time_eligible"] and not rows["B"]["materials"]
    assert (
        not rows["content"]["time_eligible"]
        and rows["content"]["content_only_materials"]
    )
    assert (
        rows["frac"]["admission_precision"] == "microsecond"
        and not rows["frac"]["time_eligible"]
    )
    assert {m["kind"] for m in rows["A"]["materials"]} == {
        "admission_record",
        "first_course_record",
    }
    assert {m["kind"] for m in rows["four"]["materials"]} == {
        "admission_record",
        "nursing_record",
        *w.CACHE,
    }
    assert status(key("none")) == "HIGH"
    assert status(key("B")) not in {"NEW", "HIGH"}
    assert all(
        not get(key("Z" + str(i)), "cdm.inpat_drug_order", "order_id") for i in (0, 1)
    )
    assert all(
        status(key("invalid" + str(i))) != "HIGH"
        for i in range(len(w.midnight.INVALID))
    )
    assert any(
        r["native"] == key("lost") and r["excluded"] for r in snap["observation_only"]
    )
    w.tick(day + 3 * H)
    assert frozen() == snap


def test_v6_history_origin(case):
    k, t = case
    name = k[1]
    # 冲突摘要与完整来源行使用不同编码，即使来源值本身以 raw: 开头也不能合并。
    with closing(w.connect(w.TARGET)) as db, db.cursor() as q:
        for payload, label in (
            ({"origin": "raw:" + name}, "binding_drift"),
            ({"origin": "raw:" + name, "attrs": {}}, "published"),
        ):
            q.execute(
                """INSERT INTO ward.history(observed,source_table,source_key,fingerprint,outcome,payload)
              VALUES(%s,'exam_item_report',%s,'test',%s,%s)""",
                (t, k + [label], label, Json(payload)),
            )
        w.restore_origin_history(q)
        w.restore_origin_history(q)
        q.execute(
            "SELECT origin,host_key FROM ward.origin_seen WHERE origin=ANY(%s)",
            (["raw:" + name, "raw:raw:" + name],),
        )
        assert dict(q.fetchall()) == {
            "raw:" + name: k + ["binding_drift"],
            "raw:raw:" + name: k + ["published"],
        }
        db.rollback()


def test_v6_midnight_upgrade(case):
    k, t = case
    day = (t + 24 * H).replace(hour=0, minute=0, second=0)
    at = day - H / 12

    def person(tag):
        return [k[0], k[1] + tag, k[2]]

    zero, frac, content, other = map(person, ("ZERO", "FRAC", "CONTENT", "OTHER"))
    sql(
        w.TARGET,
        "insert into ward.observation(observed,items,bindings) values(%s,'[]','[]')",
        (at - H / 60,),
    )
    with closing(w.connect(w.TARGET)) as db, db, db.cursor() as q:
        with pytest.raises(ValueError, match="missing_recent_snapshot"):
            w.midnight.freeze(q, day, day + 2 * H, w.decide, w.CACHE)
    put(zero, t, document_status=0)
    put(content, t, at=None)
    put(k, t)
    sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, k))
    put(k, t, "exam_item_report", record_content="甲")
    w.tick(t)
    # 模拟旧版仅存摘要及 unknown_admission，保留未变的来源。
    sql(
        w.TARGET,
        "update ward.current_item set event=null,problem='unknown_admission' where native=%s and source_table='admission_record'",
        (content,),
    )
    sql(w.TARGET, "delete from cdm.admission_record where patient_id=%s", (content[1],))
    payload = dict(
        zip(w.ID, k),
        document_id="DEMO_doc",
        record_content="乙",
        report_time=t.isoformat(),
    )
    sql(
        w.SOURCE,
        "insert into cache_raw.source_record values('web.exam_item_report',%s,%s,%s)",
        (k[1], Json(payload), t),
    )
    w.tick(t)
    assert status(k) == "NEW"
    sql(w.SOURCE, "update fixture.binding set native=%s where host=%s", (other, k))
    put(content, at, "daily_course_record")
    put(frac, at)
    put(frac, at - timedelta(microseconds=1), "inpat_drug_order", order_status="新开")
    w.tick(at)
    assert status(k) == status(frac) == "CONFLICT"
    assert status(zero) not in {"HIGH", "NEW"}
    w.tick(day + 2 * H)
    snap = sql(w.TARGET, "select snapshot from ward.daily where cutoff=%s", (day,))[0][
        0
    ]
    rows = {tuple(r["native"]): r for r in snap["rows"]}
    for who in (k, zero, frac, other):
        assert tuple(who) not in rows
    held = {tuple(r["native"]): r for r in snap["observation_only"]}
    assert "activity_before_admission" in held[tuple(frac)]["reasons"]
    assert "binding_drift" in held[tuple(k)]["reasons"]
    r = rows[tuple(content)]
    assert (
        r["content_eligible"] and not r["time_eligible"] and r["content_only_materials"]
    )
    assert (
        not r["verified_inpatient"]
        and r["coverage"]["clinical"]["completeness"] == "partial"
    )


def test_v7_duplicate_disappears_with_rebinding(case):
    k, t = case
    other = k[:2] + ["DEMO_OTHER"]
    day = (t + 24 * H).replace(hour=0, minute=0, second=0)
    at = day - timedelta(minutes=10)
    put(k, at)
    put(k, at, "daily_course_record")
    sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, k))
    origins = [k[1] + "X", k[1] + "Y"]
    for i, origin in enumerate(origins):
        payload = dict(
            zip(w.ID, k),
            document_id="DEMO_X",
            exam_id="DEMO_E",
            item_id="DEMO_I",
            report_time=at.isoformat(),
            last_modified_datetime=at.isoformat(),
            record_content="合成检查",
        )
        sql(
            w.SOURCE,
            "insert into cache_raw.source_record values('web.exam_item_report',%s,%s,%s)",
            (origin, Json(payload), at),
        )
        w.tick(at + timedelta(minutes=i))
    assert sql(
        w.TARGET,
        "select problem from ward.current_item where native=%s and source_table='exam_item_report'",
        (k,),
    ) == [("duplicate_source_key",)]
    sql(
        w.SOURCE,
        "delete from cache_raw.source_record where source_key=any(%s)",
        (origins,),
    )
    sql(w.SOURCE, "update fixture.binding set native=%s where host=%s", (other, k))
    w.tick(day - timedelta(minutes=1))
    assert status(k) == "CONFLICT"
    assert not get(other, "cdm.exam_item_report", "record_content")

    def freeze():
        with closing(w.connect(w.TARGET)) as db, db, db.cursor() as q:
            return w.midnight.freeze(q, day, day + 2 * H, w.decide, w.CACHE)

    snap = freeze()
    assert not any(r["native"] == k for r in snap["rows"])
    assert any(
        r["native"] == k and "binding_drift" in r["reasons"]
        for r in snap["observation_only"]
    )
    w.tick(day + timedelta(minutes=1))
    assert freeze() == snap and status(k) == "CONFLICT"


def test_v7_states_and_upgrade(case):
    k, t = case
    put(k, t)
    sql(w.SOURCE, "insert into fixture.binding values(%s,%s)", (k, k))
    for table, field in (
        ("labtest_item_report", "report_status"),
        ("labtest_master", "labtest_result_status"),
    ):
        for i, value in enumerate((0, False, "已删除", "已撤销", "有效", None)):
            put(k, t, table, key=f"DEMO_{i}", record_content="合成", **{field: value})
    w.tick(t)
    for table in ("labtest_item_report", "labtest_master"):
        assert len(get(k, "ward." + table, "record_content")) == 2
        assert len(get(k, "cdm." + table, "record_content")) == 2
    # 独立模拟旧版原始事件和投影状态。冻结不能只依靠上游标签。
    event = sql(
        w.TARGET,
        "select event from ward.current_item where native=%s and source_key[4]='DEMO_4' and source_table='labtest_item_report'",
        (k,),
    )[0][0]
    for part in ("data", "projection"):
        for value in (0, False, "已删除"):
            changed = {**event, part: {**event[part], "report_status": value}}
            events, errors, facts = w.midnight.group(
                [(k, None, changed, "labtest_item_report")]
            )[tuple(k)]
            assert (
                not events
                and not errors
                and facts["labtest_item_report"]["held"] == ["report_state_review"]
            )
    with closing(w.connect(w.TARGET)) as db, db.cursor() as q:
        q.execute(
            """UPDATE ward.current_item SET event=jsonb_set(event,'{data,report_status}',to_jsonb('已删除'::text))
            WHERE native=%s AND source_table='labtest_item_report' AND source_key[4]='DEMO_4'""",
            (k,),
        )
        w.recheck_status(q)
        w.recheck_status(q)
        q.execute(
            "select outcome from ward.history where source_key[2]=%s and source_table='labtest_item_report' and source_key[4]='DEMO_4' order by seq",
            (k[1],),
        )
        assert q.fetchall() == [("published",), ("report_state_review",)]
        db.rollback()
    assert status(k) == "NEW"
