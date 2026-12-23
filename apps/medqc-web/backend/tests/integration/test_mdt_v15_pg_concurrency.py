"""隔离 PostgreSQL 真实事务与并发屏障回归（PR #237 问题 3 原子并发校验）。

仅在显式提供非默认端口全新空库 MDT_TEST_PG_URL 时运行。
验证：
1. 线程 A 持行锁将基准材料 M1 revision 从 1 推进至 2；
2. 线程 B 在线程 A 持锁期间并发调用 submit_material(..., expected_material_id=M1, expected_revision=1)；
3. 线程 B 在数据库事务锁等待后必须抛出 RevisionConflictError("mdt_revision_conflict")；
4. 失败后 qc.mdt_material 与 qc.qc_async_jobs 不得新增任何行；
5. 使用最新基准 expected_revision=2 再次提交成功生成 V2。
"""

from __future__ import annotations

import threading

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.services.mdt_material.repository import MaterialRepository, RevisionConflictError
from tests.integration.test_mdt_jobs import OWNER, REQUEST, pg, pytestmark  # noqa: F401


def test_submit_material_atomic_for_update_blocks_concurrent_revision_drift(pg):
    repo = MaterialRepository(pg)
    first = repo.submit_material(**OWNER, request={**REQUEST, "confirmed": True})
    m1_id = first["material_id"]

    # 将 M1 置为 draft（revision=1）作为并发修改与重新生成的共同基准
    with Session(pg) as session, session.begin():
        session.execute(
            sa.text(
                "UPDATE qc.mdt_material "
                "SET status='draft', revision=1, "
                "content_json='{\"schema_version\":\"mdt-v3\"}'::jsonb, "
                "evidence_json='{}'::jsonb "
                "WHERE material_id=:id"
            ),
            {"id": m1_id},
        )

    lock_acquired = threading.Event()
    submit_started = threading.Event()
    errors: list[BaseException] = []
    results: list[dict] = []

    def writer_thread():
        with Session(pg) as session, session.begin():
            row = (
                session.execute(
                    sa.text("SELECT revision FROM qc.mdt_material WHERE material_id=:id FOR UPDATE"),
                    {"id": m1_id},
                )
                .mappings()
                .one()
            )
            assert row["revision"] == 1
            lock_acquired.set()
            # 等到重新生成线程已进入 submit_material 尝试获取行锁后再推进 revision 并提交
            submit_started.wait(timeout=5.0)
            threading.Event().wait(0.25)
            session.execute(
                sa.text("UPDATE qc.mdt_material SET revision=2 WHERE material_id=:id"),
                {"id": m1_id},
            )

    def submitter_thread():
        lock_acquired.wait(timeout=5.0)
        submit_started.set()
        try:
            # 修改讨论点以避免命中同一 dedup_key，真实测试基准 revision 并发校验
            req2 = {
                **REQUEST,
                "confirmed": True,
                "discussion_points": [{"text": "并发重新生成新议题？", "origin": "doctor"}],
            }
            res = repo.submit_material(
                **OWNER,
                request=req2,
                expected_material_id=m1_id,
                expected_revision=1,
            )
            results.append(res)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t_writer = threading.Thread(target=writer_thread)
    t_submitter = threading.Thread(target=submitter_thread)
    t_writer.start()
    t_submitter.start()
    t_writer.join(timeout=10.0)
    t_submitter.join(timeout=10.0)

    assert not results, f"旧 revision 并发提交不应成功，实际返回: {results}"
    assert len(errors) == 1 and isinstance(errors[0], RevisionConflictError), f"期望 RevisionConflictError，实际: {errors}"

    with pg.connect() as conn:
        mat_count = conn.scalar(sa.text("SELECT count(*) FROM qc.mdt_material"))
        job_count = conn.scalar(sa.text("SELECT count(*) FROM qc.qc_async_jobs"))
        rev_now = conn.scalar(sa.text("SELECT revision FROM qc.mdt_material WHERE material_id=:id"), {"id": m1_id})
    assert mat_count == 1
    assert job_count == 1
    assert rev_now == 2

    # 携带最新基准 expected_revision=2 提交应正常生成 V2
    req_fresh = {
        **REQUEST,
        "confirmed": True,
        "discussion_points": [{"text": "携带最新修订号重新生成？", "origin": "doctor"}],
    }
    second = repo.submit_material(
        **OWNER,
        request=req_fresh,
        expected_material_id=m1_id,
        expected_revision=2,
    )
    assert second["material_id"] != m1_id
    with pg.connect() as conn:
        mat_count_after = conn.scalar(sa.text("SELECT count(*) FROM qc.mdt_material"))
        job_count_after = conn.scalar(sa.text("SELECT count(*) FROM qc.qc_async_jobs"))
    assert mat_count_after == 2
    assert job_count_after == 2
