"""只在显式提供的、全新本机合成库运行。严禁退回应用数据库。"""

import asyncio
import importlib.util
import json
import os
import re
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import replace
from multiprocessing import get_context
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.services.doctor_notification_service import Notification
from app.services.mdt_material.jobs import JobQueue
from app.services.mdt_material.quota import model_slot
from app.services.mdt_material.repository import MaterialRepository

HERE = Path(__file__).resolve()
URL = os.getenv("MDT_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not URL, reason="需要新建独立的 MDT_TEST_PG_URL 合成库")
REQUEST = json.loads((HERE.parents[5] / "docs/superpowers/mdt-v1/fixtures/workflow.json").read_text("utf-8"))[
    "generate"
]["request"]["body"]
OWNER = dict(actor_id="doctor-1", source_id="independent_cdm", binding="synthetic-binding")
DDL = "20261215_000068_mdt_material"
JOBS = "20260326_000003_async_job_tables"


def migrate(conn, name, action):
    path = HERE.parents[2] / f"alembic/versions/{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    if name == DDL:
        assert revision.down_revision == "20261206_000067"
    with Operations.context(MigrationContext.configure(conn)):
        getattr(revision, action)()


def _isolated_engine():
    url = sa.engine.make_url(URL)
    if (
        url.get_backend_name() != "postgresql"
        or url.query
        or url.host not in {"127.0.0.1", "localhost"}
        or not url.port
        or url.port == 5432
        or not re.fullmatch(r"mdt_[a-z0-9_]+", url.database or "")
    ):
        pytest.fail("MDT 测试必须使用新建的本机非默认端口隔离库")
    return sa.create_engine(url)


@pytest.fixture(scope="module")
def pg():
    engine = _isolated_engine()
    with engine.begin() as c:
        if c.scalar(sa.text("select current_database()")) != engine.url.database or c.scalar(
            sa.text("""
            select count(*) from pg_tables
            where schemaname not in ('pg_catalog','information_schema')""")
        ):
            pytest.fail("需要全新的 MDT 空库")
        migrate(c, JOBS, "upgrade")
        Notification.__table__.create(c)
        assert not sa.inspect(c).has_table("mdt_material", schema="qc")
        migrate(c, DDL, "upgrade")
    try:
        yield engine
    finally:
        with engine.begin() as c:
            migrate(c, DDL, "downgrade")
            assert not sa.inspect(c).has_table("mdt_material_event", schema="qc")
            assert not sa.inspect(c).has_table("mdt_material", schema="qc")
            assert sa.inspect(c).has_table("qc_async_jobs", schema="qc")
            Notification.__table__.drop(c)
            migrate(c, JOBS, "downgrade")
        engine.dispose()


@pytest.fixture
def repo(pg):
    return MaterialRepository(pg)


def inputs(visit, **changes):
    return {**REQUEST, "visit_id": visit, "confirmed": True, **changes}


def view(visit):
    return {
        **OWNER,
        "identity": {key: inputs(visit)[key] for key in ("institute_id", "patient_id", "visit_id")},
    }


def submit(repo, visit, **changes):
    return repo.submit_material(**OWNER, request=inputs(visit, **changes))


def finish(q, lease):
    return q.complete(
        lease,
        content={"sections": [{"id": "summary", "text": "合成草稿"}]},
        evidence={"private": "核对证据"},
        stats={"blocks": 1},
        model_info={"fake": True},
    )


def expire(pg, lease):
    with pg.begin() as c:
        c.execute(
            sa.text("update qc.mdt_material set lease_until=now()-interval '1 second' where job_id=:id"),
            {"id": lease.job_id},
        )


def test_concurrent_submission_terminal_fencing_and_privacy(pg, repo):
    with ThreadPoolExecutor(max_workers=6) as pool:
        submitted = list(pool.map(lambda _: submit(repo, "SYN-1"), range(8)))
    ref = submitted[0]
    assert submitted == [ref] * 8
    scope = view("SYN-1")
    assert repo.get_job(ref["job_id"], **scope)["status"] == "queued"
    q = JobQueue(repo)
    lease = q.claim()
    assert lease.request == inputs("SYN-1")
    assert q.progress(lease, stage="S4", percent=45, completed_batches=1, total_batches=2)
    progress = repo.get_job(lease.job_id, **scope)
    assert progress["stage"] == "S4" and progress["percent"] == 45 and progress["completed_batches"] == 1
    assert q.heartbeat(lease)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(lambda _: finish(q, lease), range(2))) == 1
    assert not q.fail(lease, "privacy_blocked")
    assert repo.get_job(lease.job_id, **scope)["status"] == "succeeded"
    material = repo.get_material(lease.material_id, **scope)
    assert material["status"] == "draft" and material["revision"] == 1
    assert material["stats_json"]["blocks"] == 1 and "evidence_json" not in material
    for key in ("actor_id", "binding", "source_id"):
        bad = {**scope, key: "another"}
        assert not repo.list_materials(**bad)
        assert repo.get_job(lease.job_id, **bad) is None
        assert repo.get_material(lease.material_id, **bad) is None
    for key in scope["identity"]:
        bad = {**scope, "identity": {**scope["identity"], key: "another"}}
        assert not repo.list_materials(**bad)
        assert repo.get_material(lease.material_id, **bad) is None
    with pg.connect() as c:
        row = (
            c.execute(sa.text("select * from qc.qc_async_jobs where id=:id"), {"id": lease.job_id})
            .mappings()
            .one()
        )
        assert row["queue_name"] == "mdt" and row["status"] == "succeeded"
        assert "SYN-" not in str(row) and "合成" not in str(row) and "核对" not in str(row)
        notice = (
            c.execute(sa.select(Notification.__table__).where(Notification.related_id == lease.material_id))
            .mappings()
            .one()
        )
        assert notice["recipient_id"] == OWNER["actor_id"] and "SYN-" not in str(notice)
    submit(repo, "SYN-1")
    assert [m["version"] for m in repo.list_materials(**scope)] == [2, 1]
    assert q.fail(q.claim(), "model_unavailable")


def test_distinct_inputs_are_versioned_and_quota_is_shared(pg, repo):
    with ThreadPoolExecutor(max_workers=3) as pool:
        refs = list(
            pool.map(
                lambda changes: submit(repo, "SYN-2", **changes),
                [
                    {},
                    {"scene": "external"},
                    {"anchor": {"anchor_type": "manual", "anchor_record_id": None}},
                ],
            )
        )
    assert len({r["material_id"] for r in refs}) == 3
    submit(repo, "SYN-3")
    submit(repo, "SYN-4")

    def take(_):
        return JobQueue(MaterialRepository(pg), max_active=2).claim()

    with ThreadPoolExecutor(max_workers=5) as pool:
        leases = [lease for lease in pool.map(take, range(5)) if lease]
    assert len(leases) == 2
    assert {lease.request["visit_id"] for lease in leases} == {"SYN-2", "SYN-3"}
    q = JobQueue(repo)
    assert q.claim() is None
    for lease in leases:
        assert q.fail(lease, "invalid_draft")
    for _ in range(3):
        assert q.fail(q.claim(), "access_revoked")


def test_recovery_late_worker_and_bounded_attempts(pg, repo):
    ref = submit(repo, "SYN-5")
    with pg.begin() as c:
        c.execute(sa.text("delete from qc.qc_async_jobs where id=:id"), {"id": ref["job_id"]})
    q = JobQueue(repo, max_attempts=2)
    first = q.claim()
    expire(pg, first)
    assert not q.heartbeat(first)
    second = JobQueue(MaterialRepository(pg), max_attempts=2).claim()
    assert first.job_id == second.job_id == ref["job_id"]
    assert not finish(q, first) and not q.progress(first, stage="S6", percent=90)
    expire(pg, second)
    assert q.claim() is None and not finish(q, second)
    assert repo.get_job(first.job_id, **view("SYN-5"))["status"] == "failed"
    material = repo.get_material(first.material_id, **view("SYN-5"))
    assert material["status"] == "failed" and material["content_json"] is None


def test_queue_registration_and_material_creation_are_atomic(pg, repo):
    def interrupted(*args):
        statement = args[2]
        if "INSERT INTO qc.qc_async_jobs" in statement:
            raise RuntimeError("模拟登记中断")

    sa.event.listen(pg, "before_cursor_execute", interrupted)
    try:
        with pytest.raises(RuntimeError, match="模拟登记中断"):
            submit(repo, "SYN-6")
    finally:
        sa.event.remove(pg, "before_cursor_execute", interrupted)
    assert not repo.list_materials(**view("SYN-6"))
    ref = submit(repo, "SYN-6")
    q = JobQueue(repo)
    lease = q.claim()
    with pytest.raises(ValueError):
        q.complete(lease, content={}, evidence={}, stats={}, model_info={})
    assert q.fail(lease, "private SYN-PATIENT")
    result = repo.get_job(ref["job_id"], **view("SYN-6"))
    assert result["error_code"] == "generation_failed"
    assert "private" not in str(result)


def _independent_worker(_):
    # spawn 不继承数据库连接。即使两进程顺序启动，第二个也必须看到第一个的有效租约。
    engine = _isolated_engine()
    try:
        return JobQueue(MaterialRepository(engine), max_active=1).claim()
    finally:
        engine.dispose()


def test_process_quota_excludes_existing_qc_tasks(pg, repo):
    with pg.begin() as c:
        c.execute(
            sa.text("""
            INSERT INTO qc.qc_async_jobs (id,job_number,job_type,queue_name,status)
            VALUES ('qc-synthetic','qc-synthetic','quality_check','default','running')
        """)
        )
    submit(repo, "SYN-7")
    submit(repo, "SYN-8")
    with ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn")) as pool:
        results = list(pool.map(_independent_worker, range(2)))
    assert results.count(None) == 1
    q = JobQueue(repo, max_active=1)
    lease = next(item for item in results if item)
    assert lease.request["visit_id"] == "SYN-7" and q.fail(lease, "model_unavailable")
    assert q.fail(q.claim(), "access_revoked")
    with pg.connect() as c:
        assert c.scalar(sa.text("SELECT status FROM qc.qc_async_jobs WHERE id='qc-synthetic'")) == "running"


def test_registration_conflict_does_not_overwrite_other_queues(pg, repo):
    ref = submit(repo, "SYN-9")
    with pg.begin() as c:
        c.execute(
            sa.text("UPDATE qc.qc_async_jobs SET queue_name='default' WHERE id=:job"), {"job": ref["job_id"]}
        )
    assert JobQueue(repo).claim() is None
    assert repo.get_job(ref["job_id"], **view("SYN-9"))["status"] == "failed"
    with pg.connect() as c:
        assert (
            c.scalar(sa.text("SELECT status FROM qc.qc_async_jobs WHERE id=:job"), {"job": ref["job_id"]})
            == "queued"
        )


@pytest.mark.parametrize(
    "change",
    [
        {"patient_id": "SYN-P-OTHER"},
        {"source_content_hash": "changed"},
        {"scene": "remote"},
    ],
)
def test_damaged_request_never_reaches_worker(pg, repo, change):
    ref = submit(repo, "SYN-10")
    with pg.begin() as c:
        c.execute(
            sa.text("""
            UPDATE qc.mdt_material SET inputs_json=inputs_json || cast(:change as jsonb)
            WHERE material_id=:material_id
        """),
            {"change": json.dumps(change), **ref},
        )
    assert JobQueue(repo).claim() is None
    row = repo.get_job(ref["job_id"], **view("SYN-10"))
    assert row["status"] == "failed" and row["error_code"] == "source_changed"


def _counts(pg):
    with pg.connect() as c:
        return tuple(
            c.execute(sa.text("SELECT sum(model_active),sum(model_waiting) FROM qc.mdt_material")).one()
        )


async def _until_waiting(pg, expected):
    async def poll():
        while _counts(pg)[1] != expected:
            await asyncio.sleep(0.03)

    await asyncio.wait_for(poll(), timeout=15)


@pytest.mark.asyncio
async def test_model_slot_round_robin_cancel_and_per_case_limit(pg, repo):
    submit(repo, "SYN-11")
    submit(repo, "SYN-12")
    q = JobQueue(repo)
    a, b = q.claim(), q.claim()
    order = []

    async def batch(lease, total=1):
        async with model_slot(pg, lease, total=total, per_case=1):
            order.append(lease.material_id)
            assert _counts(pg)[0] == 1

    async with model_slot(pg, a, total=2, per_case=1):
        assert pg.pool.checkedout() == 0
        waiting = asyncio.create_task(batch(a, total=2))
        await _until_waiting(pg, 1)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert _counts(pg) == (1, 0)
        # 同病例的两个批次先排队，另一例后排队，释放时应交替获得空出的名额。
        tasks = [asyncio.create_task(batch(a)) for _ in range(2)]
        await _until_waiting(pg, 2)
        tasks.extend(asyncio.create_task(batch(b)) for _ in range(2))
        await _until_waiting(pg, 4)
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
    assert order == [b.material_id, a.material_id] * 2
    assert _counts(pg) == (0, 0)
    assert q.fail(a, "access_revoked") and q.fail(b, "access_revoked")


@pytest.mark.asyncio
async def test_model_slot_rejects_invalid_identity_and_old_leases(pg, repo):
    submit(repo, "SYN-13")
    q = JobQueue(repo)
    a = q.claim()
    for lease in (replace(a, actor_id="other"), replace(a, token="invalid"), replace(a, binding="other")):
        with pytest.raises(PermissionError):
            async with model_slot(pg, lease):
                pytest.fail("不能在未经授权的租约上取模型额度")
    async with model_slot(pg, a, total=1):
        expire(pg, a)
        with pytest.raises(PermissionError):
            async with model_slot(pg, a):
                pytest.fail("不能重用超时租约")
        b = q.claim()
        assert _counts(pg) == (0, 0)
        async with model_slot(pg, b, total=1):
            assert _counts(pg) == (1, 0)
    assert _counts(pg) == (0, 0)
    assert q.fail(b, "model_unavailable")


def _independent_model(lease):
    engine = _isolated_engine()

    async def run():
        async with model_slot(engine, lease, total=1):
            return _counts(engine)

    try:
        return asyncio.run(asyncio.wait_for(run(), timeout=15))
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_model_quota_is_shared_across_processes(pg, repo):
    submit(repo, "SYN-14")
    submit(repo, "SYN-15")
    q = JobQueue(repo)
    a, b = q.claim(), q.claim()
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        async with model_slot(pg, a, total=1):
            other = pool.submit(_independent_model, b)
            await _until_waiting(pg, 1)
            assert _counts(pg) == (1, 1) and not other.done()
        assert await asyncio.wrap_future(other) == (1, 0)
    assert _counts(pg) == (0, 0)
    assert q.fail(a, "access_revoked") and q.fail(b, "access_revoked")
