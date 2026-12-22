"""真实 PG16 合成闭合源。仅针对 068。"""

import json
import os
from contextlib import closing
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import psycopg2
import pytest
import test_delivery_postgres as pg
from test_phase1_postgres import prepare

from medqc_ingest.coverage_068 import CLIN, ID, WEB, collect, connect, digest, issue
from medqc_ingest.delivery import VersionedPublishService

synthetic_pg = pg.synthetic_pg
databases = pg.databases
DAY = "2026-12-20"
D = Path(__file__).resolve().parents[1] / "candidate_setup" / "coverage-068.sql"


def sql(setting, stmt, params=()):
    with closing(connect(setting)) as db, db.cursor() as q:
        q.execute(stmt, params)
        rows = q.fetchall() if q.description else []
        db.commit()
        return rows


def setup(settings, *, full39=False):
    specs = {name: prepare(settings, name.split(".")[1]) for name in WEB}
    if full39:
        sql(settings[1], Path(__file__).with_name("coverage_068_39.sql").read_text(encoding="utf8"))
    sql(settings[1], D.read_text(encoding="utf8"))
    sql(
        settings[1],
        (
            "create schema proof_input;create table "
            "proof_input.closed_source(source text primary key,snapshot "
            "jsonb not null)"
        ),
    )
    ident = dict(zip(ID, ["I", "P", "V"], strict=True))
    anchor = DAY + "T11:30:00+08:00"
    snapshots = {}
    for n in (*WEB, CLIN):
        snap = {
            "identity": ident,
            "anchor": anchor,
            "bindings": [ident],
            "seal": "closed-case-v1",
            "semantic": "case-business-window-v1",
            "start": "2026-12-19T00:00:00+08:00",
            "end": "2026-12-21T00:00:00+08:00",
            "records": [],
            "total": 0,
            "next": None,
            "filtered": 0,
            "outcomes": [],
            "events": {},
        }
        snapshots[n] = snap
        if n == CLIN:
            continue
        spec = specs[n]
        raw = dict.fromkeys(spec.source_columns)
        raw.update(ident)
        raw[spec.key_fields[-1]] = "NOTE"
        raw["discharge_date"] = "2026-12-20 11:30:00"
        raw["documentstatus" if n == WEB[2] else "document_status"] = "SIGNED"
        raw["recordcontent" if n == WEB[2] else "record_content"] = "上级医师查房，同意出院。"
        if n == WEB[1]:
            raw["record_datetime"] = "2026-12-19 00:00:00"
        if n == WEB[2]:
            raw["submitdatetime"] = "2026-12-19 10:00:00"
        snap.update(total=1, records=[raw], events={"NOTE": "2026-12-19T00:00:00+08:00"})
    return snapshots


def source(settings, snaps):
    for n, snap in snaps.items():
        sql(
            settings[1],
            (
                "insert into proof_input.closed_source values(%s,%s) on "
                "conflict(source) do update set snapshot=excluded.snapshot"
            ),
            (n, json.dumps(snap)),
        )


VIEW = "select proof_id::text,proof_sha256,payload from sync_delivery.coverage_068_current"


def check(settings, number):
    snaps = setup(settings)
    cd = settings[1]
    daily = snaps[WEB[1]]
    senior = snaps[WEB[2]]
    if number == 2:
        snaps[WEB[0]]["records"][0]["record_content"] = "一般情况稳定，今日出院。"
        daily["records"][0]["record_content"] = "今日一般情况平稳，继续观察。"
        senior["records"][0]["recordcontent"] = "上级医师查房，继续观察。"
    if number in (3, 4):
        senior.update(records=[], events={}, total=0)
        if number == 4:
            daily.update(records=[], events={}, total=0)
    if number == 5:
        del snaps[WEB[2]]
    if number == 6:
        senior["error"] = "query_failed"
    if number == 7:
        daily["start"] = DAY + "T00:00:00+08:00"
    if number == 8:
        daily["next"] = "page-2"
    if 11 <= number <= 14:
        daily["outcomes"] = [KINDS_BY_TEST[number]]
    if number in (10, 16, 20):
        daily["records"].append(
            dict(
                daily["records"][0],
                document_id="NOTE||2",
                record_content="今日复查，病情平稳。",
                record_datetime="2026-12-20 23:59:59",
            )
        )
        daily["events"]["NOTE||2"] = "2026-12-20T23:59:59+08:00"
        daily["total"] = 2
    if number == 19:
        snaps[CLIN]["bindings"] = [dict(daily["identity"], patient_id="Q")]
    if number == 27:
        daily["semantic"] = "parameter_only"
    if number == 28:
        senior.pop("seal")
    source(settings, snaps)
    if number in (9, 10):
        # 先正常发布基线；第二次出现新键时模拟真实事务提交前中断。
        import copy

        baseline = copy.deepcopy(snaps)
        baseline[WEB[1]]["records"].pop()
        baseline[WEB[1]]["total"] -= 1
        source(settings, baseline)
        batch = collect(settings, DAY)
        source(settings, snaps)
        original = VersionedPublishService.run

        def interrupt(self, spec, **kwargs):
            if spec.name == WEB[1]:

                def crash(point):
                    if point == "before_cdm_commit":
                        raise RuntimeError("cut")

                self.fault = crash
            return original(self, spec, **kwargs)

        with (
            patch.object(VersionedPublishService, "run", interrupt),
            pytest.raises(RuntimeError, match="cut"),
        ):
            collect(settings, DAY, batch)
        assert sql(cd, "select count(*) from cdm.daily_course_record") == [(number - 9,)]
        assert sql(
            settings[0],
            "select count(*) from cache_raw.source_record where interface_name=%s",
            (WEB[1],),
        ) == [(number - 8,)]
    else:
        batch = collect(settings, DAY)
    sql(cd, D.read_text(encoding="utf8"))
    if number == 15:
        sql(cd, "update cdm.daily_course_record set record_content='other'")
    if number == 21:
        sql(cd, "update sync_delivery.contract set activation=activation+1")
    if number == 23:
        sql(
            cd,
            (
                "update sync_delivery.receipt set target_key_hash='wrong' where "
                "interface_name='web.daily_course_record'"
            ),
        )
    if number == 26:
        assert not sql(cd, VIEW)
        return "legacy_no_proof"
    if number == 25:
        batch = collect(settings, DAY)
        assert all(r[3] == 0 for r in batch.values())
    run = f"T{number:02d}-" + uuid4().hex
    started = perf_counter()
    statements = []

    class Meter(psycopg2.extensions.cursor):
        def execute(self, *args, **kwargs):
            statements.append(1)
            return super().execute(*args, **kwargs)

    original_connect = psycopg2.connect

    def measured(*args, **kwargs):
        return original_connect(*args, cursor_factory=Meter, **kwargs)

    with patch.object(psycopg2, "connect", measured), issue(settings, DAY, batch, run) as p:
        calls = len(statements)
        elapsed = perf_counter() - started
        assert sql(cd, VIEW) == [(p["proof_id"], digest(p), p)]
        assert p["eligible"] == (number in (1, 2, 3, 4, 16, 17, 18, 20, 22, 24, 25)), p["reasons"]
        if p["eligible"]:
            for info in p["sources"].values():
                assert info["keys_sha256"] == digest(
                    [row["target_key_hash"] for row in info["rows"]]
                )
        if number == 22:
            with closing(connect(cd)) as conn, conn.cursor() as q:
                q.execute(
                    "create role coverage_reader;grant usage on schema sync_delivery "
                    "to coverage_reader;set local role coverage_reader"
                )
                with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                    q.execute(VIEW)
        if number == 24:
            for setting, table in [
                (cd, "cdm.daily_course_record"),
                (settings[0], "cache_raw.source_record"),
            ]:
                with pytest.raises(psycopg2.errors.LockNotAvailable):
                    sql(setting, f"lock {table} in row exclusive mode nowait")
        if number == 1:
            with closing(connect(cd)) as conn, conn.cursor() as q:
                q.execute(
                    "create role coverage_business;grant usage on schema "
                    "sync_delivery to coverage_business;grant select on "
                    "sync_delivery.coverage_068_current to coverage_business;set "
                    "local role coverage_business"
                )
                q.execute(VIEW)
                assert q.fetchone()[2] == p
                q.execute(
                    "select "
                    "has_table_privilege(current_user,'sync_delivery.coverage_068_history','select')"
                )
                assert q.fetchone() == (False,)
        if os.getenv("COV_OUTPUT"):
            path = Path(os.environ["COV_OUTPUT"]) / f"T{number:02d}.json"
            path.write_text(
                json.dumps(
                    {
                        "proof": p,
                        "proof_sha256": digest(p),
                        "seconds": elapsed,
                        "sql": calls,
                        "bytes": sql(
                            cd, "select pg_column_size(h) from sync_delivery.coverage_068_history h"
                        )[0][0],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf8",
            )
    assert not sql(cd, VIEW)
    if number in (17, 18, 20):
        if number == 17:
            daily["records"].append(dict(daily["records"][0], document_id="LATE"))
            daily["events"]["LATE"] = daily["events"]["NOTE"]
            daily["total"] = 2
        elif number == 18:
            daily["records"][0]["record_content"] = "新版本"
        else:
            daily["events"]["NOTE||2"] = daily["end"]
            daily["records"][1]["record_datetime"] = "2026-12-21 00:00:00"
        source(settings, snaps)
        with issue(settings, DAY, batch, run + "-changed") as changed:
            assert not changed["eligible"]
        new = collect(settings, DAY)
        with issue(settings, DAY, new, run + "-new") as updated:
            assert updated["eligible"] == (number != 20), updated["reasons"]
            assert updated["input_sha256"] != p["input_sha256"]
    if number == 25:
        with (
            pytest.raises(ValueError, match="run_already_recorded"),
            issue(settings, DAY, batch, run),
        ):
            pytest.fail("重复签发")
        assert sql(cd, "select count(*) from sync_delivery.coverage_068_history") == [(1,)]
    assert sql(
        cd, "select payload from sync_delivery.coverage_068_history where run_id=%s", (run,)
    ) == [(p,)]
    return p["status"]


KINDS_BY_TEST = {11: "review", 12: "held", 13: "ambiguous_revision", 14: "deleted"}


@pytest.mark.parametrize("number", range(1, 29))
def test_coverage(databases, number):
    check(databases[0], number)


@pytest.mark.parametrize(
    "change", ["epoch", "binding", "owner", "deleted", "clinical", "filtered", "target", "partial"]
)
def test_invalidate(databases, change):
    settings, _ = databases
    cd = settings[1]
    snaps = setup(settings)
    source(settings, snaps)
    batch = collect(settings, DAY)
    with issue(settings, DAY, batch, "first") as old:
        assert old["eligible"]
    assert not sql(cd, VIEW)
    if change == "epoch":
        sql(cd, "update sync_delivery.identity set epoch=gen_random_uuid()")
    elif change == "binding":
        sql(settings[0], "update sync_delivery.destination_binding set binding_hash='different'")
    elif change == "owner":
        sql(settings[0], "delete from sync_delivery.key_owner")
    elif change == "target":
        sql(cd, "delete from cdm.daily_course_record")
    elif change == "partial":
        sql(cd, "delete from sync_delivery.operation_item")
    else:
        if change == "clinical":
            snaps[CLIN].update(records=[{"native": "A"}], total=1)
        elif change == "filtered":
            snaps[WEB[2]]["filtered"] = 1
        else:
            snaps[WEB[2]]["outcomes"] = ["deleted"]
        source(settings, snaps)
    with issue(settings, DAY, batch, "second") as new:
        assert not new["eligible"]
        assert new["reasons"]
        assert sql(cd, VIEW)[0][0] == new["proof_id"]
    assert sql(cd, "select count(*) from sync_delivery.coverage_068_history") == [(2,)]
    # 兼容回退只撤销读入口，历史与已投递数据保留。
    sql(cd, "drop view sync_delivery.coverage_068_current")
    assert sql(cd, "select count(*) from cdm.discharge_record") == [(1,)]
    sql(cd, D.read_text(encoding="utf8"))
    assert not sql(cd, VIEW)
    assert sql(cd, "select count(*) from sync_delivery.coverage_068_history") == [(2,)]


# 与业务侧共用同一次正式发行上下文，消费器仅接收场景号。
CASES = [
    "A",
    "B",
    "C",
    "D",
    "E",
    "F",
    "G",
    "H",
    "G01",
    "G02",
    "G03",
    "G04",
    "G05",
    "G06",
    "G07",
    "G08",
    "G09",
    "G09end",
    "G10",
    "null",
    "string",
    "number",
    "float",
    "filtered",
    "cursor",
]


def run_r2(settings, case, consume=None, *, full39=False):
    from copy import deepcopy

    from medqc_ingest.coverage_068 import verify_digest

    snaps = setup(settings, full39=full39)
    daily, senior, clinical = snaps[WEB[1]], snaps[WEB[2]], snaps[CLIN]
    snaps[WEB[0]]["records"][0]["record_content"] = "病情平稳，今日出院。"
    daily["records"][0]["record_content"] = "今日一般情况平稳，继续观察。"
    row = senior["records"][0]
    row["recordcontent"] = "上级医师查房，继续观察。"
    if case == "C":
        row["recordcontent"] = "上级医师查房，明确同意患者今日出院。"
    row["submitdatetime"] = "2026-12-20 08:30:00"
    clocks = senior["events"]
    clocks["NOTE"] = "2026-12-20T08:30:00+08:00"
    if case == "G02":
        clocks["NOTE"] = "2026-12-19T10:00:00+08:00"
        row["submitdatetime"] = "2026-12-21 00:05:00"
    if case == "G03":
        row["submitdatetime"] = "2026-12-22 15:00:00"
    if case == "G04":
        clocks["NOTE"] = "2026-12-18T23:59:59+08:00"
    if case == "G05":
        del senior["events"]
    if case == "G06":
        clocks["NOTE"] = None
    if case == "G08":
        clocks["NOTE"] = [clocks["NOTE"], "2026-12-19T11:00:00+08:00"]
    if case == "G09":
        clocks["NOTE"] = "2026-12-20T00:00:00+08:00"
    if case == "G09end":
        clocks["NOTE"] = "2026-12-21T00:00:00+08:00"
    if case == "E":
        del clinical["records"]
    if case == "F":
        clinical["records"] = {}
    if case == "G":
        clinical["total"] = False
    if case == "H":
        clinical.update(records=[{}], total=1)
    if case in {"null", "string", "number"}:
        clinical["records"] = {"null": None, "string": "", "number": 0}[case]
    if case == "float":
        clinical["total"] = 0.0
    if case == "filtered":
        clinical["filtered"] = False
    if case == "cursor":
        del clinical["next"]
    source(settings, snaps)
    batches = collect(settings, DAY)
    run = f"R2-{case}-{uuid4().hex}"
    cd = settings[1]
    if case == "A":
        assert not sql(cd, VIEW)
        if consume:
            consume(case)
        return
    if case in ("D", "G07"):
        with issue(settings, DAY, batches, run + "-old") as old:
            assert old["eligible"]
        if case == "D":
            daily["records"].append(dict(daily["records"][0], document_id="LATE"))
            daily["events"]["LATE"] = daily["events"]["NOTE"]
            daily["total"] = 2
        else:
            clocks["NOTE"] = "2026-12-19T09:10:00+08:00"
        source(settings, snaps)
        assert not sql(cd, VIEW)
        if case == "G07":
            with issue(settings, DAY, batches, run + "-stale") as stale:
                assert not stale["eligible"]
            batches = collect(settings, DAY)
    with issue(settings, DAY, batches, run) as p:
        assert p["eligible"] == (case in ("B", "C", "G01", "G02", "G03", "G07", "G09", "G10")), p
        assert sql(cd, VIEW) == [(p["proof_id"], digest(p), p)]
        verify_digest(p, digest(p))
        if p["eligible"]:
            item = p["sources"][WEB[2]]["rows"][0]
            assert item["event_time"] == clocks["NOTE"]
            assert item["submit_datetime"].replace("T", " ") == row["submitdatetime"]
            if case == "G07":
                before = old["sources"][WEB[2]]["rows"][0]
                assert item["event_sha256"] != before["event_sha256"]
                assert item["target_key_hash"] == before["target_key_hash"]
                assert old["input_sha256"] != p["input_sha256"]
            if case == "G10":
                bad = deepcopy(p)
                bad["sources"][WEB[2]]["rows"][0]["event_time"] = "2026-12-20T09:00:00+08:00"
                for checksum, reason in [
                    (digest(p), "proof_digest"),
                    (digest(bad), "event_digest"),
                ]:
                    with pytest.raises(ValueError, match=reason):
                        verify_digest(bad, checksum)
        else:
            assert p["reasons"]
        if os.getenv("COV_OUTPUT"):
            (Path(os.environ["COV_OUTPUT"]) / f"R2-{case}.json").write_text(
                json.dumps({"proof": p, "proof_sha256": digest(p)}), encoding="utf8"
            )
        if consume:
            consume(case)
    assert not sql(cd, VIEW)


@pytest.mark.parametrize("case", CASES)
def test_round_and_clinical(databases, case):
    run_r2(databases[0], case)


@pytest.mark.parametrize("case", range(1, 25), ids=lambda n: f"R3-T{n:02}")
def test_discharge_contract(databases, case):
    settings = databases[0]
    cd = settings[1]
    snaps = setup(settings)
    rec = snaps[WEB[0]]["records"][0]
    if case != 1:
        sql(cd, Path(__file__).with_name("coverage_068_39.sql").read_text(encoding="utf8"))
    if case == 9:
        rec["admission_date"] = "2026-12-10"
        rec["submit_datetime"] = "2026-12-19 18:13:17.123456"
    if case == 19:
        rec["document_status"] = "Save"
    if case == 20:
        snaps[CLIN].update(records=[{"id": "other"}], total=1)
    source(settings, snaps)
    batches = collect(settings, DAY)

    def current():
        return sql(cd, "select to_jsonb(t) from cdm.discharge_record t")[0][0]

    before = current()
    assert len(before) == (26 if case == 1 else 39)
    assert "ward_name" in before and before["ward_name"] is None
    if case == 9:
        assert before["submit_datetime"] == "2026-12-19T18:13:17.123456"
        assert before["admission_date"] == "2026-12-10"
        assert before["discharge_time"] == "2026-12-20T11:30:00"
    if case == 12:
        with issue(settings, DAY, batches, uuid4().hex) as old:
            assert old["eligible"] and old["sources"][WEB[0]]["rows"][0]["row_sha256"] == digest(
                before
            )
        assert not sql(cd, VIEW)
    effects = {
        3: "update cdm.discharge_record set record_content='正文改变'",
        4: "alter table cdm.discharge_record drop column record_content",
        5: "alter table cdm.discharge_record drop column ward_name",
        6: "update cdm.discharge_record set discharge_order='其他来源'",
        7: "alter table cdm.discharge_record add column unexpected text",
        8: "update sync_delivery.contract set activation=activation+1 "
        "where interface_name='web.discharge_record'",
        10: "update cdm.discharge_record set ward_name=''",
        12: "update cdm.discharge_record set age_year=''",
        14: "update sync_delivery.receipt set generation=generation+1 "
        "where interface_name='web.discharge_record'",
        15: "update cdm.discharge_record set document_id='different'",
        16: "delete from cdm.discharge_record",
        21: "alter table cdm.discharge_record alter column "
        "chief_physician_sign_datetime type timestamp",
        22: "alter table cdm.discharge_record alter column submit_datetime type timestamp(0)",
        23: "alter table cdm.discharge_record drop column age_year",
        24: "insert into cdm.discharge_record(institute_id,patient_id,visit_id) "
        "values('I','P','V2')",
    }
    if case in effects:
        sql(cd, effects[case])
    if case == 12:
        assert digest(before) != digest(current())
    if case == 13:
        from medqc_ingest.coverage_068 import (
            REV,
            AcceptedManualCatalog,
            ClosedSource,
            ExtractService,
            PostgresIngestRepository,
        )

        rec["record_content"] = "新版正文"
        source(settings, snaps)
        spec = AcceptedManualCatalog(projection_revision=REV).get("accepted_manual").specs[WEB[0]]
        snap = snaps[WEB[0]]
        adapter = ClosedSource(spec, snap["records"], DAY)
        from medqc_ingest.coverage_068 import RunMode, bounds

        result = ExtractService(lambda: adapter, PostgresIngestRepository(settings[0]), 23).run(
            spec, DAY, RunMode.REPLAY, *bounds(DAY, 0)
        )
        batches[WEB[0]] = (result.batch_id, adapter.ended, digest(snap), 0)
        assert current() == before
    if case in (17, 18):
        role = "read068_" + uuid4().hex[:12]
        cols = ",".join(k for k in before if k != "record_content" or case == 17)
        sql(
            cd,
            f"create role {role} login;grant usage on schema cdm to {role};"
            f"grant select({cols}) on cdm.discharge_record to {role}",
        )
        args = dict(cd.connection_kwargs(), user=role)
        with closing(psycopg2.connect(**args)) as db, db.cursor() as q:
            if case == 17:
                q.execute("select to_jsonb(t) from cdm.discharge_record t")
                assert q.fetchone()[0] == before
            else:
                with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                    q.execute("select to_jsonb(t) from cdm.discharge_record t")
    if case in (16, 24):
        # 出院锚点不唯一时，应在生成任何证明之前立即拒绝。
        with (
            pytest.raises(ValueError, match="^anchor_identity$"),
            issue(settings, DAY, batches, uuid4().hex),
        ):
            pytest.fail("缺失或多余目标不可进入签发窗口")
        assert not sql(cd, VIEW)
        assert sql(cd, "select count(*) from sync_delivery.coverage_068_history") == [(0,)]
        return
    with issue(settings, DAY, batches, uuid4().hex) as proof:
        assert proof["eligible"] == (case in (1, 2, 9, 11, 17, 18)), proof["reasons"]
        if proof["eligible"]:
            assert proof["sources"][WEB[0]]["rows"][0]["row_sha256"] == digest(before)
        else:
            assert any(x.startswith(WEB[0] if case != 20 else CLIN) for x in proof["reasons"])
        if os.getenv("COV_OUTPUT"):
            (Path(os.environ["COV_OUTPUT"]) / f"R3-T{case:02}.json").write_text(
                json.dumps(proof), encoding="utf8"
            )
