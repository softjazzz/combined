"""068 双库隔离：实际 PG16 核验写入前边界与会话释放。"""

from contextlib import closing
from dataclasses import replace
from time import monotonic, sleep
from unittest.mock import patch

import psycopg2
import pytest
import test_coverage_068_pg as u

from medqc_ingest import coverage_068 as cov

synthetic_pg = u.synthetic_pg
databases = u.databases


def _state(pair):
    # 包含 xmin，连值相同的原位重写也会被检出。
    tables = (
        "sync_ops.sync_batch sync_ops.publish_batch cache_raw.source_record "
        "sync_delivery.pending sync_delivery.key_owner sync_delivery.current_revision",
        "sync_delivery.receipt sync_delivery.operation sync_delivery.operation_item "
        "sync_delivery.coverage_068_history cdm.daily_course_record cdm.senior_course_record "
        "cdm.discharge_record",
    )
    rows = {}
    for setting, names in zip(pair[:2], tables, strict=True):
        with closing(u.connect(setting)) as db, db.cursor() as q:
            for table in names.split():
                q.execute(f"select t.xmin::text,to_jsonb(t)::text from {table} t order by 1,2")
                rows[table] = q.fetchall()
    return rows


def _released(pair):
    # 独立管理连接只查看本测试的两个随机库。等待已关闭会话退出。
    with closing(u.connect(pair[0])) as db, db.cursor() as q:
        deadline = monotonic() + 3
        while True:
            q.execute(
                "select count(*) from pg_stat_activity a left join pg_locks l on l.pid=a.pid "
                "where a.datname in (%s,%s) and a.pid<>pg_backend_pid()",
                (pair[0].database, pair[1].database),
            )
            n = q.fetchone()[0]
            if not n or monotonic() >= deadline:
                assert n == 0
                return
            db.rollback()
            sleep(0.03)


def _reject(pair, case):
    original = psycopg2.connect
    bad = list(pair[:2])
    before = _state(pair)
    opened = []
    error, reason, count = ValueError, "^isolated_only$", 0
    side = 0 if case in (2, 3, 4, 5, 12) else 1
    if case in (2, 6, 11, 16):
        bad[side] = replace(bad[side], host="192.0.2.1")
        if case == 11:
            bad[0] = replace(bad[0], port=5432)
    elif case in (3, 7):
        bad[side] = replace(bad[side], port=5432)
    elif case in (4, 8):
        bad[side] = replace(bad[side], database="negative")
    elif case == 10:
        bad.reverse()
    elif case in (5, 9, 15):
        reason, count = "^wrong_cluster$", side + 1
    elif case in (12, 13):
        bad[side] = replace(bad[side], database=bad[side].database + "_absent")
        error, reason, count = psycopg2.OperationalError, "_absent", side + 1
    else:
        assert case == 14
        error, reason, count = KeyboardInterrupt, "^validation_interrupted$", 2

    class Probe(psycopg2.extensions.cursor):
        def fetchone(self):
            row = super().fetchone()
            if case == 14:
                raise KeyboardInterrupt("validation_interrupted")
            return ("different_cluster", *row[1:])

    def guarded(**kwargs):
        # 非法静态参数绝不转发给驱动。
        assert count and (kwargs["host"], kwargs["port"]) == ("127.0.0.1", 62996)
        if len(opened) == side and case not in (12, 13):
            kwargs["cursor_factory"] = Probe
        db = original(**kwargs)
        opened.append(db)
        return db

    for direct in (False, True):
        opened.clear()
        observations = {}
        with (
            patch.object(psycopg2, "connect", side_effect=guarded) as driver,
            patch.object(cov.PostgresIngestRepository, "connect_control") as control,
            patch.object(cov.PostgresIngestRepository, "start_batch") as start,
            patch.object(cov.VersionedPublishService, "run") as publish,
        ):
            with pytest.raises(error, match=reason):
                if direct:
                    with cov.issue(bad, u.DAY, {}, "invalid"):
                        pytest.fail("误签发")
                else:
                    cov.collect(bad, u.DAY, observations)
            assert driver.call_count == count
            for call in (control, start, publish):
                call.assert_not_called()
            assert all(db.closed for db in opened)
            assert not observations
        assert before == _state(pair)
        _released(pair)


@pytest.mark.parametrize("case", range(2, 17), ids=lambda n: f"T{n:02}")
def test_reject(databases, case):
    pair = databases[0]
    u.source(pair, u.setup(pair, full39=True))
    if case == 15:
        cov.collect(pair, u.DAY)
    _reject(pair, case)


def test_success_and_repeat_T01_T17_T18(databases):
    pair = databases[0]
    u.source(pair, u.setup(pair, full39=True))
    for n in range(11):
        if n:
            _reject(pair, 5 if n % 2 else 9)
        batches = cov.collect(pair, u.DAY)
        assert len(batches) == 3
        assert sum(v[3] for v in batches.values()) == (0 if n else 3)
        with cov.issue(pair, u.DAY, batches, f"valid-{n}") as proof:
            assert proof["eligible"]
        assert not u.sql(pair[1], u.VIEW)
        _released(pair)
    rows = _state(pair)
    assert len(rows["sync_delivery.coverage_068_history"]) == 11
    assert len(rows["sync_delivery.receipt"]) == 3
    assert len(rows["cache_raw.source_record"]) == 3
