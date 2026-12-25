"""真实队列、住院索引、标准化与只新增恢复的联合反例。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
import test_discharge_roster_schedule_postgres as dr
from test_discharge_roster_schedule_postgres import (
    DAY,
    EXTRA,
    baseline_environment,  # noqa: F401
    databases,  # noqa: F401
    dual_environment,  # noqa: F401
    read,
    synthetic_pg,  # noqa: F401
    write,
)

from medqc_ingest import (
    clinical_roster as roster,
)
from medqc_ingest import (
    daily_dual as dual,
)
from medqc_ingest import (
    document_gap as gaps,
)


def test_document_evidence():
    note = dual.dedup.Note
    a = note("X||20", "first", datetime(2026, 12, 2))
    b = note("X||01", "second", datetime(2026, 12, 3))
    assert dual.decide(a, [a, b], [b]).reason == "ambiguous_revision"
    assert (
        dual.decide(a, [a, b], [b], independent=dual.independent_days(a, [a, b], [b])).action
        == "insert"
    )
    for peer in (
        b._replace(body=a.body),
        b._replace(record_time=a.record_time),
        b._replace(record_time=None),
    ):
        assert not dual.independent_days(a, [a, peer], [peer])
    # 无 Cache 同前缀文书时，Clinical 多日异文独立病程可放行
    assert dual.independent_days(a, [a, b], []) == {"X||01"}
    assert (
        dual.decide(a, [a, b], [], independent=dual.independent_days(a, [a, b], [])).action
        == "insert"
    )
    # 单日两篇冲突仅拦截当日两篇，不毒化其余唯一日期独立病程
    a_same_day = note("X||21", "first-afternoon", datetime(2026, 12, 2, 16, 0))
    assert not dual.independent_days(a, [a, a_same_day, b], [])
    assert not dual.independent_days(a_same_day, [a, a_same_day, b], [])
    assert dual.independent_days(b, [a, a_same_day, b], []) == {"X||20", "X||21"}
    assert dual.decide(a, [a], [a._replace(body="different")]).action == "conflict"


def test_documents_postgres(dual_environment, tmp_path, monkeypatch):  # noqa: F811
    import history_documents as docs

    old = dr.add_clinical_cases
    config = dr.DailyFiles.load
    state = {}

    def settings(value):
        if value.get("discharge_roster") and value["visit_index"]["target"] == "isolated":
            value = dict(value, isolated_document_policy=True)
            state["policy"] = config(value).visit_index
        return config(value)

    def seed(b):
        old(b)
        state["b"] = b
        write(b.source, "DELETE FROM public.surgery_record WHERE visit_id=%s", (EXTRA[2],))
        write(
            b.source,
            "UPDATE public.daily_course_record SET "
            "document_id='P||10',record_time='2026-11-01 09:00:00+00' WHERE visit_id=%s",
            (EXTRA[2],),
        )

    monkeypatch.setattr(dr, "add_clinical_cases", seed)
    monkeypatch.setattr(dr.DailyFiles, "load", staticmethod(settings))
    follow = dr.DailyFollowups

    def followups(scheduler, queue, files):
        state.update(scheduler=scheduler, files=files)
        return follow(scheduler, queue, files)

    monkeypatch.setattr(dr, "DailyFollowups", followups)
    original = dr.run_next

    class Done(Exception):
        pass

    def capture(queue, runner):
        job, units = original(queue, runner)
        if "daily_dual_evidence" in job["request"]:
            state.update(job=job, queue=queue, runner=runner)
            raise Done()
        return job, units

    monkeypatch.setattr(dr, "run_next", capture)
    with pytest.raises(Done):
        dr.test_scheduled_discharge_roster_admits_only_receipted_bound_visits(
            dual_environment, tmp_path, False, monkeypatch
        )
    b = state["b"]
    policy = state["policy"]

    def rows(kind):
        return read(
            b.cdm,
            f"SELECT document_id,record_content FROM cdm.{kind} WHERE "
            "visit_id=%s ORDER BY document_id",
            (EXTRA[2],),
        )

    assert read(
        b.cdm, "SELECT count(*) FROM cdm.surgery_record WHERE visit_id=%s", (EXTRA[2],)
    ) == [(0,)]
    assert len(rows("presurg_summary")) == 1
    assert rows(dual.KIND)[0][0] == "P||10"
    print("presurg without surgery confirmed")
    scope = [{"day": DAY, "native": list(EXTRA)}]

    def invoke(entries, mode="documents", plan=None):
        return docs.run_scope(
            b,
            policy,
            entries,
            mode=mode,
            index_source=b.source,
            expected=plan,
            approval=mode + "-unit-test" if plan else None,
        )

    kind = "presurg_summary"
    entry = [dict(scope[0], kind=kind, document_id="DOC-" + EXTRA[2])]
    before = rows(kind)
    owner = gaps.std._owner_table(kind)
    write(b.cdm, f"DELETE FROM cdm.{kind} WHERE visit_id=%s", (EXTRA[2],))
    write(b.cdm, f"UPDATE {owner} SET row_stamp=NULL WHERE visit_id=%s", (EXTRA[2],))
    assert invoke(entry)["rows"][0]["reason"] == "target_or_owner"
    write(b.cdm, f"DELETE FROM {owner} WHERE visit_id=%s", (EXTRA[2],))
    write(
        b.cdm,
        "DELETE FROM sync_material.daily_dual_binding WHERE visit_id=%s",
        (EXTRA[2],),
    )
    assert invoke(entry)["rows"][0]["reason"] == "binding"
    bp = invoke(scope, "bindings")
    assert bp["rows"][0]["status"] == "candidate", bp
    assert invoke(scope, "bindings", bp)["rows"][0]["status"] == "inserted"
    assert invoke(scope, "bindings", bp)["rows"][0]["reason"] == "already_bound"
    plan = invoke(entry)
    assert plan["rows"][0]["status"] == "candidate", plan
    assert (
        invoke(entry, plan=dict(plan, rows=[{"status": "candidate", "seal": "bad"}]))["rows"][0][
            "reason"
        ]
        == "plan_drift"
    )
    assert not rows(kind)
    assert invoke(entry, plan=plan)["rows"][0]["status"] == "inserted"
    assert rows(kind) == before
    assert invoke(entry, plan=plan)["rows"][0]["reason"] == "target_or_owner"
    print("approved binding and insert-only verified")
    # 第二天加入异日异文同前缀，保留原正文。
    write(
        b.source,
        """INSERT INTO public.daily_course_record SELECT (jsonb_populate_record(
        NULL::public.daily_course_record,to_jsonb(s)||%s::jsonb)).* FROM
        public.daily_course_record s
        WHERE document_id='P||10'""",
        (
            json.dumps(
                {
                    "document_id": "P||01",
                    "record_content": "second day",
                    "record_time": "2026-11-02 10:00:00+00",
                }
            ),
        ),
    )
    scheduler = state["scheduler"]
    first = rows(dual.KIND)
    dr.DailyFollowups(scheduler, state["queue"], state["files"]).tick(dr.NOW + timedelta(days=1))
    original(state["queue"], state["runner"])
    assert rows(dual.KIND) == [("P||01", "second day"), *first]
    print("independent daily siblings preserved")
    # 第三日同日异号证据不足，后续依赖双端 pin 的正式独立关系。
    write(
        b.source,
        """INSERT INTO public.daily_course_record SELECT (jsonb_populate_record(
        NULL::public.daily_course_record,to_jsonb(s)||%s::jsonb)).* FROM
        public.daily_course_record s
        WHERE document_id='P||01'""",
        (json.dumps({"document_id": "P||02", "record_content": "third note"}),),
    )
    dr.DailyFollowups(scheduler, state["queue"], state["files"]).tick(dr.NOW + timedelta(days=2))
    original(state["queue"], state["runner"])
    assert len(rows(dual.KIND)) == 2
    with closing(sqlite3.connect(tmp_path / "document-pending.sqlite3")) as ledger:
        entries = ledger.execute(
            "SELECT task,pin,status FROM pending WHERE kind=?", (dual.KIND,)
        ).fetchall()
        pins = {json.loads(t)[2]: pin for t, pin, _ in entries}
        assert (
            len(
                [
                    1
                    for t, _, status in entries
                    if json.loads(t)[2] == "P||02" and status == "review"
                ]
            )
            == 1
        )
    for peer in ("P||01", "P||10"):
        write(
            b.cdm,
            "INSERT INTO sync_material.daily_dual_identity VALUES "
            "(%s,%s,%s,%s,%s,%s,%s,'independent','synthetic')",
            (*EXTRA, "P||02", pins["P||02"], peer, pins[peer]),
        )
    # 超过14天，不重新触发原始采集。用空日账本驱动正常积压检查。
    with closing(roster.open_run(tmp_path / "empty.sqlite3")) as db:
        db.execute("CREATE TABLE document_outcome(kind,source_key_hash,action,reason)")
        day = dr.NOW.date() + timedelta(days=22)
        for offset in (0, 1):
            gaps.track(db, tmp_path, b, {}, {}, day + timedelta(days=offset), policy)
            with closing(sqlite3.connect(tmp_path / "document-pending.sqlite3")) as ledger:
                assert gaps.counts(ledger, day + timedelta(days=offset))[dual.KIND]["backlog"] == 0
            assert rows(dual.KIND) == [
                ("P||01", "second day"),
                ("P||02", "third note"),
                *first,
            ]
    print("pending re-evaluated after D+22 without recapture")


def test_formal_scope_cannot_write():
    from types import SimpleNamespace

    import history_documents as docs

    for mode in ("bindings", "documents"):
        with pytest.raises(docs.h.Block, match="readonly"):
            docs.run_scope(
                None, SimpleNamespace(target="formal"), [{}], mode=mode, approval=mode + "-example"
            )


def test_diagnostic_does_not_expose_text(tmp_path):
    def work(key, payload):
        if key == "one":
            raise ValueError("sensitive-example")
        return "succeeded", {}

    with closing(roster.open_run(tmp_path / "fault.sqlite3")) as db:
        db.executemany(
            "INSERT INTO units VALUES('daily_standard',?,'{}','pending',NULL)",
            [("one",), ("two",)],
        )
        roster.run_units(db, "daily_standard", retry=False, worker=work)
        first, second = db.execute("SELECT state,result FROM units ORDER BY unit_key")
        assert first[0] == "failed" and second[0] == "succeeded"
        assert "sensitive-example" not in first[1]
        assert json.loads(first[1]) == {
            "reason": "roster_unit_unexpected",
            "diagnostic": {"phase": "daily_standard", "class": "ValueError", "sqlstate": None},
        }
        roster.run_units(
            db, "daily_standard", retry=True, worker=lambda key, payload: ("succeeded", {})
        )
        assert db.execute("SELECT count(*) FROM units WHERE state='succeeded'").fetchone()[0] == 2


@pytest.mark.parametrize(
    "before,after,repeat_on_due",
    [
        ("ambiguous_revision", "same_id_body_conflict", False),
        ("same_id_body_conflict", "ambiguous_revision", False),
        ("same_id_body_conflict", "ambiguous_revision", True),
    ],
)
def test_pending_eligibility_changes(tmp_path, monkeypatch, before, after, repeat_on_due):
    calls = []
    monkeypatch.setattr(gaps, "retry_one", lambda *args: calls.append(args[1]))
    case = ("C", "P", "V")
    start = datetime(2026, 12, 1).date()
    payload = json.dumps(
        {"kind": dual.KIND, "source_key": "key", "pin": "pin", "keys": [*case, "D"]}
    )
    with closing(roster.open_run(tmp_path / "day.sqlite3")) as db:
        db.execute("CREATE TABLE document_outcome(kind,source_key_hash,action,reason)")

        def observe(offset, reason):
            db.execute("DELETE FROM units")
            db.execute("DELETE FROM document_outcome")
            if reason:
                db.execute(
                    "INSERT INTO units VALUES('publish','k',?,'succeeded',NULL)", (payload,)
                )
                db.execute(
                    "INSERT INTO document_outcome VALUES (?,'key','review',?)", (dual.KIND, reason)
                )
            today = start + timedelta(days=offset)
            gaps.track(db, tmp_path, None, {case: case}, {case: {"ok": True}}, today, None)
            with closing(sqlite3.connect(tmp_path / "document-pending.sqlite3")) as ledger:
                return ledger.execute("SELECT status,due FROM pending").fetchone()

        observe(0, before)
        eligible = after == "ambiguous_revision"
        due = (start + timedelta(days=8)).isoformat() if eligible else None
        assert observe(1, after) == ("review", due)
        assert observe(6, after) == ("review", due)
        assert not calls
        if repeat_on_due:
            assert observe(8, after) == ("success", None)
        observe(22, None)
        observe(23, None)
        assert calls == ([dual.KIND] if eligible else [])


def test_pending_failure_budget_survives_repeat(tmp_path, monkeypatch):
    calls = []

    def fail(*args):
        calls.append(args[1])
        raise RuntimeError

    monkeypatch.setattr(gaps, "retry_one", fail)
    case = ("C", "P", "V")
    payload = json.dumps(
        {"kind": dual.KIND, "source_key": "key", "pin": "pin", "keys": [*case, "D"]}
    )
    with closing(roster.open_run(tmp_path / "day.sqlite3")) as db:
        db.execute("CREATE TABLE document_outcome(kind,source_key_hash,action,reason)")
        db.execute("INSERT INTO units VALUES('publish','k',?,'succeeded',NULL)", (payload,))
        for offset in (0, 1, 1, 2, 3, 22):
            today = datetime(2026, 12, 1).date() + timedelta(days=offset)
            gaps.track(db, tmp_path, None, {case: case}, {case: {"ok": True}}, today, None)
    assert calls == [dual.KIND, dual.KIND]
    with closing(sqlite3.connect(tmp_path / "document-pending.sqlite3")) as ledger:
        row = ledger.execute("SELECT status,attempts,due FROM pending").fetchone()
        assert row == ("failed", 2, None)
