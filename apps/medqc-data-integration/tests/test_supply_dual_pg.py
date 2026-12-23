"""合成双源钟、真实增量及日批、目标条件写与跨库提交边界。"""

from datetime import date
from uuid import uuid4

import pytest
from test_delivery_postgres import ROOT, databases, synthetic_pg  # noqa: F401
from test_phase1_postgres import DAY, Source, prepare, read, row, write

from medqc_ingest.control.accepted import UNIFIED_REVISION, AcceptedManualCatalog
from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.control.runner import _has_order_review, safe_result
from medqc_ingest.delivery import VersionedPublishService, contract_identity
from medqc_ingest.domain import IngestError, RunMode, canonical_json, sha256_hex
from medqc_ingest.repositories.postgres import PostgresCdmRepository, PostgresIngestRepository
from medqc_ingest.service import ExtractService

REV = "discharge-time-v1:delivery-1"
T0, T1, T2, T3 = [DAY + f" {h:02}:00:00" for h in (1, 11, 12, 13)]


@pytest.fixture(params=["labtest_master", "anesthesia_record"])
def case(databases, request):  # noqa: F811
    settings, _ = databases
    i, c, _ = settings
    table = request.param
    lab = table == "labtest_master"
    prepare(settings, table)
    ddl = "sf03-lab.sql" if lab else "anesthesia-method.sql"
    write(c, (ROOT / "candidate_setup" / ddl).read_text())
    spec = AcceptedManualCatalog(projection_revision=UNIFIED_REVISION).approved.specs[
        "web." + table
    ]
    destination = read(c, "SELECT epoch FROM sync_delivery.identity")[0][0]
    queue = sha256_hex(canonical_json([contract_identity(spec, REV), 1]))
    write(
        i, "INSERT INTO sync_delivery.route VALUES(%s,%s,%s,true)", (destination, spec.name, queue)
    )
    return i, c, spec


def item(case, a=T1, b=T1, value=T1, key="001"):
    spec = case[2]
    fields = (
        {"sample_datetime": value, "received_datetime": value}
        if spec.name == "web.labtest_master"
        else {"anesthesia_method": value, "document_status": "保存"}
    )
    return row(
        spec, **{spec.key_fields[-1]: key}, **fields, last_modified_datetime=a, update_time=b
    )


def extract(case, rows, day=DAY, mode=RunMode.INCREMENTAL):
    repo = PostgresIngestRepository(case[0])
    repo.review_enabled = mode is RunMode.REPLAY and case[2].name == "web.labtest_master"
    return ExtractService(lambda: Source(rows), repo, 23).run(
        case[2], day, mode, *explicit_window(day)
    )


def publish(case, result, day=DAY, op=None, **kw):
    i, c, spec = case
    return VersionedPublishService(
        PostgresIngestRepository(i), PostgresCdmRepository(c), revision=REV, **kw
    ).run(spec, source_date=date.fromisoformat(day), batch_ids=[result.batch_id], operation_id=op)


def state(case):
    i, c, spec = case
    return (
        read(i, "SELECT payload,row_hash FROM cache_raw.source_record"),
        read(i, "SELECT * FROM sync_delivery.current_revision"),
        read(i, "SELECT * FROM sync_delivery.key_owner"),
        read(c, "SELECT * FROM " + spec.publish_target),
        read(c, "SELECT * FROM sync_delivery.receipt"),
        read(c, "SELECT * FROM sync_delivery.operation_item"),
        read(i, "SELECT * FROM sync_ops.sync_checkpoint"),
    )


def test_updates(case):
    i, c, spec = case
    for n, (a, b, v) in enumerate(
        [
            (T0, T0, None),
            (T1, T1, T1),
            (T2, T1, T2),
            (T2, T2, T3),
            (T3, T3, T3),
        ]
    ):
        day = f"2025-12-{15 + n}"
        current = item(case, a, b, v)
        result = extract(case, [current], day)
        assert result.checkpoint_state == "advanced"
        assert publish(case, result, day).written == 1
        assert state(case)[0][0][0] == current
        cols = (
            "sample_datetime::text,received_datetime::text"
            if spec.name == "web.labtest_master"
            else "anesthesia_method"
        )
        assert read(c, f"SELECT {cols} FROM {spec.publish_target}") == [
            (v,) * (cols.count(",") + 1)
        ]
        same = extract(case, [current, current], day, RunMode.REPLAY)
        assert same.counts["unchanged"] == 1
        assert publish(case, same, day).written == 0
    assert read(i, "SELECT count(*) FROM cache_raw.source_record_version") == [(5,)]
    assert read(i, "SELECT count(*) FROM sync_delivery.revision") == [(5,)]


@pytest.mark.parametrize(
    "a,b,value,reason",
    [
        (T0, T0, T0, "older"),
        (T0, T1, T0, "older"),
        (T1, T0, T0, "older"),
        (T0, T2, T2, "clock_conflict"),
        (T2, T0, T2, "clock_conflict"),
        (T1, T1, T2, "same_clock"),
        (None, T2, T2, "clock_missing"),
        (T2, None, T2, "clock_missing"),
        ("invalid", T2, T2, "invalid_time"),
        (T2 + "+14:30", T2, T2, "invalid_time"),
        (T2 + ".0000001", T2, T2, "invalid_time"),
        (DAY + "T03:00:00+00:00", T1, T0, "same_clock"),
        (T2, T2, None, "clear"),
        (T2, T2, " ", "clear"),
    ],
)
def test_conflict(case, a, b, value, reason):
    assert publish(case, extract(case, [item(case)])).written == 1
    before = state(case)
    day = "2025-12-16"
    r = extract(case, [item(case, a, b, value)], day)
    assert r.checkpoint_state == "held" and r.counts["review_rows"] == 1
    assert _has_order_review(safe_result({"counts": r.counts}))
    assert read(case[0], "SELECT reason FROM cache_raw.replay_review") == [("dual_" + reason,)]
    assert publish(case, r, day).selected == 0
    assert state(case) == before
    assert publish(case, extract(case, [item(case, T3, T3, T3)], day), day).written == 1


def test_mixed(case):
    assert publish(case, extract(case, [item(case)])).written == 1
    for reverse in (False, True):
        rows = [item(case, T0, T0, T0)] + [item(case, key=str(x)) for x in range(100)]
        if reverse:
            rows.reverse()
        r = extract(case, rows, mode=RunMode.REPLAY)
        assert r.counts["review_rows"] == 1
        assert publish(case, r).written == (0 if reverse else 100)
        rows = [item(case), item(case, T2, T2, T2)]
        r = extract(case, rows[::-1] if reverse else rows, mode=RunMode.REPLAY)
        assert r.counts["review_rows"] == 2 and publish(case, r).selected == 0
    assert read(case[1], "SELECT count(*) FROM sync_delivery.receipt") == [(101,)]
    r = extract(case, [item(case, T2, T2, T2)], mode=RunMode.REPLAY)
    assert publish(case, r).written == 1


def test_unknown_order_and_status(case):
    spec = case[2]
    status = "labtest_result_status" if spec.name == "web.labtest_master" else "document_status"
    assert publish(case, extract(case, [item(case, None, None)])).written == 1
    for time in (None, T3):
        r = extract(case, [item(case, time, time, T2)])
        assert r.counts["review_rows"] == 1
    assert publish(case, extract(case, [item(case, key="v")])).written == 1
    for value in ("撤销", "作废", "删除", "取消", "unknown"):
        r = extract(case, [dict(item(case, T3, T3, T3, "v"), **{status: value})])
        assert r.counts["review_rows"] == 1 and publish(case, r).selected == 0


@pytest.mark.parametrize("cut", ["before_cdm_commit", "after_cdm_commit", "after_ingest_commit"])
def test_cut(case, cut):
    op = str(uuid4())
    r = extract(case, [item(case)])
    assert not state(case)[3]

    def fault(stage):
        if stage == cut:
            with pytest.raises(IngestError, match="lock_busy"):
                extract(case, [item(case, T0, T0)])
            raise RuntimeError("cut")

    with pytest.raises(RuntimeError, match="cut"):
        publish(case, r, op=op, fault=fault)
    assert len(state(case)[4]) == int(cut != "before_cdm_commit")
    publish(case, r, op=op)
    assert publish(case, r, op=op).confirmed_after_recovery == 1
    assert len(state(case)[4]) == len(state(case)[5]) == 1
    assert not read(case[0], "SELECT 1 FROM pg_locks WHERE locktype='advisory'")


def test_target_ahead(case):
    i, c, spec = case
    assert publish(case, extract(case, [item(case)])).written == 1
    receipt = state(case)[4]
    r = extract(case, [item(case, T2, T2, T2), item(case, key="other")])
    write(c, f"UPDATE {spec.publish_target} SET update_time=timestamp '{T3}'")
    op = str(uuid4())
    pub = publish(case, r, op=op)
    assert pub.selected == pub.written == 1 and pub.diagnosis_counts["review_rows"] == 1
    assert publish(case, r, op=op).diagnosis_counts["review_rows"] == 1
    assert receipt[0] in state(case)[4]
    assert read(i, "SELECT reason FROM cache_raw.replay_review") == [("supply_version_target",)]
    assert read(i, "SELECT count(*) FROM sync_delivery.pending WHERE desired>acknowledged") == [
        (1,)
    ]
    assert publish(case, extract(case, [item(case, T3, T3, T3)])).written == 1
    assert not read(i, "SELECT 1 FROM sync_delivery.pending WHERE desired>acknowledged")


def test_review_failure_atomic(case, monkeypatch):
    i, _, _ = case
    assert publish(case, extract(case, [item(case)])).written == 1
    before = state(case)

    def unavailable(*args):
        raise RuntimeError("cut")

    with monkeypatch.context() as patch:
        patch.setattr(PostgresIngestRepository, "record_review", unavailable)
        with pytest.raises(IngestError):
            extract(case, [item(case, T0, T0), item(case, key="other")], "2025-12-16")
    assert state(case) == before
    assert not read(i, "SELECT 1 FROM cache_raw.replay_review")
    r = extract(case, [item(case, T2, T2)], "2025-12-16")
    assert r.checkpoint_state == "advanced" and publish(case, r, "2025-12-16").written == 1


def test_target_tie_and_clear(case):
    i, c, spec = case
    assert publish(case, extract(case, [item(case)])).written == 1
    # 目标额外有值时，即使两个源钟都向前，也不能借 Raw 缺列值将其清空。
    write(c, f"UPDATE {spec.publish_target} SET record_content='synthetic'")
    r = extract(case, [item(case, T2, T2, T2)])
    before = state(case)
    assert publish(case, r).written == 0 and state(case) == before
    write(
        c,
        f"UPDATE {spec.publish_target} SET record_content=NULL,"
        f"last_modified_datetime=timestamp '{T2}', update_time=timestamp '{T2}'",
    )
    before = state(case)
    assert publish(case, r).written == 0 and state(case) == before
    assert read(i, "SELECT count(*) FROM cache_raw.replay_review") == [(1,)]


def test_single_clock_and_late_replay(case):
    for n, stamp in enumerate((T0, T1, T2)):
        r = extract(case, [item(case, stamp, None, stamp)], mode=RunMode.REPLAY)
        assert publish(case, r).written == 1
        assert len(read(case[0], "SELECT 1 FROM sync_delivery.revision")) == n + 1
    before = state(case)
    r = extract(case, [item(case, T0, None, T0)], mode=RunMode.REPLAY)
    assert r.counts["review_keys"] == 1
    assert publish(case, r).written == 0 and state(case) == before
