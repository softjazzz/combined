from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Dict, List

import pytest

from app.core.execution_timing import current_timing_snapshot, timed, timing_scope
from app.services import custom_qc_workspace_service as workspace_module
from app.services.sichuan_workspace_batch_worker import (
    _OrderedAsyncProgressWriter,
    _workspace_supports_off_loop_writes,
)


@pytest.mark.asyncio
async def test_ordered_async_progress_writer_runs_off_event_loop_and_coalesces_bursts() -> None:
    main_thread = threading.get_ident()
    first_entered = threading.Event()
    first_release = threading.Event()
    write_threads: List[int] = []
    recorded: List[Dict[str, Any]] = []
    active_lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    def _write(**kwargs: Any) -> Dict[str, Any]:
        nonlocal in_flight, max_in_flight
        write_threads.append(threading.get_ident())
        with active_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            if kwargs.get("processed_records") == 0:
                first_entered.set()
                assert first_release.wait(2.0), "主事件循环被异步进度写库阻塞"
            recorded.append(dict(kwargs))
            return {"status": "running"}
        finally:
            with active_lock:
                in_flight -= 1

    writer = _OrderedAsyncProgressWriter(job_id="job-opt-write-1", write_fn=_write)

    # 第 1 条开始在后台线程执行并阻塞在 first_release
    writer.submit({"processed_records": 0, "summary_patch": {"a": 1}}, coalesce=True)
    for _ in range(400):
        if first_entered.is_set():
            break
        await asyncio.sleep(0.002)
    assert first_entered.is_set(), "后台写库线程未启动"

    # 在第 1 条写库阻塞期间，主事件循环依然畅通，同时到达多条中间进度：
    # 带 items 的写入被后续纯进度更新合并时，items 与 failed_records 必须保留不丢。
    writer.submit(
        {
            "processed_records": 1,
            "summary_patch": {"step": "family"},
            "items": [{"rule_id": "LX0609-01-01-01"}],
            "failed_records": [{"rule_id": "LX0609-03-01-05"}],
        },
        coalesce=True,
    )
    writer.submit(
        {
            "processed_records": 2,
            "summary_patch": {"phase": "running"},
            "progress_patch": {"active_record_count": 14},
        },
        coalesce=True,
    )
    writer.submit(
        {
            "processed_records": 3,
            "summary_patch": {"phase": "next"},
        },
        coalesce=True,
    )

    first_release.set()
    await writer.drain()
    await writer.close_and_drain(drop_pending=True)

    assert all(tid != main_thread for tid in write_threads)
    assert max_in_flight == 1
    assert len(recorded) == 2
    assert recorded[0]["processed_records"] == 0
    assert recorded[1]["processed_records"] == 3
    assert recorded[1]["items"] == [{"rule_id": "LX0609-01-01-01"}]
    assert recorded[1]["failed_records"] == [{"rule_id": "LX0609-03-01-05"}]
    assert recorded[1]["summary_patch"]["step"] == "family"
    assert recorded[1]["summary_patch"]["phase"] == "next"
    assert recorded[1]["progress_patch"] == {"active_record_count": 14}


@pytest.mark.asyncio
async def test_close_and_drain_prevents_stale_writes_after_cancel_or_terminal_save() -> None:
    first_entered = threading.Event()
    first_release = threading.Event()
    events: List[str] = []

    def _write(**kwargs: Any) -> Dict[str, Any]:
        tag = str(kwargs.get("tag") or "")
        if tag == "inflight":
            first_entered.set()
            assert first_release.wait(2.0)
        events.append(tag)
        return {"status": "running"}

    writer = _OrderedAsyncProgressWriter(job_id="job-opt-write-2", write_fn=_write)
    writer.submit({"tag": "inflight"}, coalesce=True)
    for _ in range(400):
        if first_entered.is_set():
            break
        await asyncio.sleep(0.002)
    assert first_entered.is_set()

    # 排队中的旧中间快照
    writer.submit({"tag": "stale-pending"}, coalesce=True)

    async def _release_soon() -> None:
        await asyncio.sleep(0.02)
        first_release.set()

    release_task = asyncio.create_task(_release_soon())
    await writer.close_and_drain(drop_pending=True)
    await release_task

    # 关闭栅栏后的提交必须被拒绝；紧随其后的终态保存永远是最后一条写入。
    assert writer.submit({"tag": "after-close"}, coalesce=True) is False
    events.append("terminal-complete")

    assert events == ["inflight", "terminal-complete"]


@pytest.mark.asyncio
async def test_canceled_status_stops_further_writes_and_preserves_result_write_timing() -> None:
    calls: List[int] = []

    @timed("result_write")
    def _write(**kwargs: Any) -> Dict[str, Any]:
        seq = int(kwargs["seq"])
        calls.append(seq)
        time.sleep(0.005)
        return {"status": "canceled" if seq == 1 else "running"}

    with timing_scope():
        writer = _OrderedAsyncProgressWriter(job_id="job-opt-write-3", write_fn=_write)
        writer.submit({"seq": 1}, coalesce=False)
        writer.submit({"seq": 2}, coalesce=False)
        await writer.drain()
        snap = current_timing_snapshot()

    assert calls == [1]
    assert writer.canceled_observed is True
    assert writer.closed is True
    assert writer.submit({"seq": 3}, coalesce=False) is False
    assert snap is not None
    assert snap["stages"]["result_write"]["count"] == 1
    assert snap["stages"]["result_write"]["total_seconds"] > 0


@pytest.mark.asyncio
async def test_flush_now_and_write_sync_serialized_preserve_strict_ordering() -> None:
    first_entered = threading.Event()
    first_release = threading.Event()
    order: List[str] = []

    def _write(**kwargs: Any) -> Dict[str, Any]:
        tag = str(kwargs["tag"])
        if tag == "async-1":
            first_entered.set()
            assert first_release.wait(2.0)
        order.append(tag)
        return {"status": "running", "tag": tag}

    writer = _OrderedAsyncProgressWriter(job_id="job-opt-write-4", write_fn=_write)
    writer.submit({"tag": "async-1"}, coalesce=True)
    for _ in range(400):
        if first_entered.is_set():
            break
        await asyncio.sleep(0.002)
    assert first_entered.is_set()

    # 并发排队一条 flush_now 与一条后续 submit，确保严格按提交顺序落库不乱序。
    flush_task = asyncio.create_task(writer.flush_now({"tag": "flush-2"}))
    await asyncio.sleep(0.01)
    writer.submit({"tag": "async-3"}, coalesce=True)
    first_release.set()

    flush_result = await flush_task
    await writer.drain()
    assert flush_result == {"status": "running", "tag": "flush-2"}
    assert order == ["async-1", "flush-2", "async-3"]

    # write_sync_serialized 推进序号后，即使人工注入更小序号的旧写入也会被跳过。
    sync_result = writer.write_sync_serialized({"tag": "sync-first"})
    assert sync_result == {"status": "running", "tag": "sync-first"}
    assert writer._execute_serialized(1, {"tag": "stale-old"}) is None
    await writer.close_and_drain(drop_pending=True)
    assert order == ["async-1", "flush-2", "async-3", "sync-first"]


def test_workspace_off_loop_write_guard_skips_sqlite_static_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    # 非 CustomQCWorkspaceService 替身对象允许离环写库。
    assert _workspace_supports_off_loop_writes(SimpleNamespace()) is True

    workspace = object.__new__(workspace_module.CustomQCWorkspaceService)
    sqlite_engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    try:
        monkeypatch.setattr(workspace_module, "engine", sqlite_engine)
        monkeypatch.setattr(workspace_module, "_session", sessionmaker(bind=sqlite_engine))
        assert _workspace_supports_off_loop_writes(workspace) is False
        # 替身外壳把 update_batch_job_progress 绑定到真实 CustomQCWorkspaceService 时同样识别。
        stub_with_bound_method = SimpleNamespace(
            update_batch_job_progress=workspace.update_batch_job_progress,
        )
        assert _workspace_supports_off_loop_writes(stub_with_bound_method) is False
    finally:
        sqlite_engine.dispose()

    pg_engine = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"),
        pool=object(),
    )
    monkeypatch.setattr(workspace_module, "engine", pg_engine)
    monkeypatch.setattr(workspace_module, "_session", SimpleNamespace(kw={"bind": pg_engine}))
    assert _workspace_supports_off_loop_writes(workspace) is True
