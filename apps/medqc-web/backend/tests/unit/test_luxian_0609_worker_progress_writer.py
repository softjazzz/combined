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


@pytest.mark.asyncio
async def test_cancel_after_second_record_within_throttle_window_preserves_both_results_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """三病例验收：A 已保存、B 在 3 秒节流窗口内完成（含有效项与失败项）、C 运行中取消。

    一旦对外可见的 processed_records 推进到 2，取消任务后重开必须同时读回 A 与 B 的有效结果
    以及 B 的失败原因，不能出现计数超前于结果/失败列表。
    """
    from copy import deepcopy
    from types import SimpleNamespace
    from app.core.settings import Settings
    from app.services import sichuan_workspace_batch_worker as worker
    from app.services.luxian_0609.rule_decision_settings import (
        capture_luxian_0609_task_runtime,
        capture_luxian_0609_task_settings,
        resolve_mainline_rule_decision_settings,
    )
    from tests.unit.test_qc_sichuan_batch_throughput import (
        _ServiceStub,
        _WorkspaceStub,
        _luxian_native_settings,
    )

    rule_ids = ["LX0609-01-01-01", "LX0609-01-02-01"]
    service = _ServiceStub()
    service.client.max_parallel_records = 3
    settings = Settings(
        _env_file=None,
        JWT_SECRET="synthetic-atomic-cancel-test",
        **vars(_luxian_native_settings()),
    )
    workspace = _WorkspaceStub()
    workspace.job["record_ids"] = ["visit-A", "visit-B", "visit-C"]
    workspace.job["total_records"] = 3
    workspace.job["filters"] = {
        "rule_set_key": "luxian_0609_qc_v1",
        "rule_ids": rule_ids,
        "selected_rule_ids": rule_ids,
        "scoped_customer_rule_ids": rule_ids,
        "sample_pool_id": "SYNTHETIC-POOL-ATOMIC",
        "validation_mode": "programmatic",
        "run_mode": "parallel",
        "record_refs": [
            {"institute_id": "I", "patient_id": "P-A", "visit_id": "visit-A"},
            {"institute_id": "I", "patient_id": "P-B", "visit_id": "visit-B"},
            {"institute_id": "I", "patient_id": "P-C", "visit_id": "visit-C"},
        ],
        "lx0609_task_settings": capture_luxian_0609_task_settings(
            resolve_mainline_rule_decision_settings(settings)
        ),
        "lx0609_task_runtime": capture_luxian_0609_task_runtime(service),
    }

    persisted_state: Dict[str, Any] = {
        "processed_records": 0,
        "items": [],
        "failed_records": [],
    }
    persisted_lock = threading.Lock()
    second_record_persisted = threading.Event()
    record_a_persisted = threading.Event()
    canceled = False
    orig_update = workspace.update_batch_job_progress

    def _update_progress(**kwargs: Any) -> Dict[str, Any]:
        items = kwargs.pop("items", None)
        failed_records = kwargs.pop("failed_records", None)
        orig_update(**kwargs)
        with persisted_lock:
            persisted_state["processed_records"] = int(kwargs.get("processed_records") or 0)
            if items is not None:
                persisted_state["items"] = deepcopy(items)
            if failed_records is not None:
                persisted_state["failed_records"] = deepcopy(failed_records)
            if persisted_state["processed_records"] >= 1:
                record_a_persisted.set()
            if persisted_state["processed_records"] >= 2:
                second_record_persisted.set()
        return {"status": "canceled" if canceled else "running"}

    workspace.update_batch_job_progress = _update_progress

    release_b = asyncio.Event()
    release_c = asyncio.Event()
    c_started = asyncio.Event()

    def _valid_item(rule_id: str, findings: str) -> Dict[str, Any]:
        return {
            "rule_id": rule_id,
            "rule_code": rule_id,
            "schema_version": "lx0609-customer-result-v2",
            "status": "compliant",
            "result_status": "compliant",
            "display_status": "compliant",
            "is_compliant": True,
            "reason_code": "requirement_within_threshold",
            "findings": findings,
        }

    async def _evaluate_bundle(**kwargs: Any) -> Dict[str, Any]:
        visit_id = str(
            (kwargs.get("bundle") or {}).get("visit_id")
            or kwargs.get("visit_id")
            or ""
        )
        if visit_id == "visit-A":
            return {
                "evaluation_results": [
                    _valid_item(rule_ids[0], "病例 A 规则 1 合规"),
                    _valid_item(rule_ids[1], "病例 A 规则 2 合规"),
                ],
                "token_usage": {"total_tokens": 10},
            }
        if visit_id == "visit-B":
            await release_b.wait()
            return {
                "evaluation_results": [
                    _valid_item(rule_ids[0], "病例 B 规则 1 有效结果"),
                    {
                        "rule_id": rule_ids[1],
                        "rule_code": rule_ids[1],
                        "schema_version": "lx0609-customer-result-v2",
                        "status": "technical_error",
                        "result_status": "technical_error",
                        "is_compliant": None,
                        "reason_code": "model_invalid_output",
                        "error": "model_invalid_output",
                    },
                ],
                "token_usage": {"total_tokens": 10},
            }
        c_started.set()
        await release_c.wait()
        return {"evaluation_results": [], "token_usage": {"total_tokens": 0}}

    service.evaluate_running_final_bundle_input = _evaluate_bundle
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        worker,
        "get_product_activation_service",
        lambda: SimpleNamespace(enforce=lambda: None),
    )

    async def _provider():
        return service

    worker_task = asyncio.create_task(
        worker.run_sichuan_workspace_batch_job(
            workspace.job["id"],
            workspace=workspace,
            qc_service_provider=_provider,
            record_concurrency_limit=3,
            external_cancellation_check=lambda: canceled,
        )
    )

    # 先等 A 持久化（开启 3 秒节流窗口）且 C 已进入运行，再立即放行 B（落在 3 秒窗口内）。
    await asyncio.wait_for(c_started.wait(), timeout=5.0)
    for _ in range(250):
        if record_a_persisted.is_set():
            break
        await asyncio.sleep(0.01)
    assert record_a_persisted.is_set()

    release_b.set()
    for _ in range(250):
        if second_record_persisted.is_set():
            break
        await asyncio.sleep(0.01)
    assert second_record_persisted.is_set(), "B 完成后 processed_records 应推进到 2"

    # 看到已完成 2 份后取消任务，释放 C 并等待 worker 安全退出。
    canceled = True
    workspace.job["status"] = "canceled"
    release_c.set()
    await asyncio.wait_for(worker_task, timeout=5.0)

    with persisted_lock:
        final_processed = persisted_state["processed_records"]
        final_items = list(persisted_state["items"])
        final_failures = list(persisted_state["failed_records"])

    assert final_processed == 2
    saved_item_pairs = {(row.get("visit_id"), row.get("rule_id")) for row in final_items}
    assert ("visit-A", rule_ids[0]) in saved_item_pairs
    assert ("visit-A", rule_ids[1]) in saved_item_pairs
    assert ("visit-B", rule_ids[0]) in saved_item_pairs
    assert any(
        row.get("visit_id") == "visit-B"
        and row.get("rule_id") == rule_ids[1]
        and row.get("reason_code") == "model_invalid_output"
        for row in final_failures
    )


@pytest.mark.asyncio
async def test_flush_failure_is_visible_to_caller_and_waiters():
    def fail(**_):
        raise RuntimeError("write rejected")

    writer = _OrderedAsyncProgressWriter(job_id="write-error", write_fn=fail)
    results = await asyncio.gather(
        writer.flush_now({"items": [1]}), writer.flush_now({"items": [1, 2]}),
        return_exceptions=True,
    )
    assert all(isinstance(r, RuntimeError) and str(r) == "write rejected" for r in results)
    with pytest.raises(RuntimeError, match="write rejected"):
        await writer.drain()


@pytest.mark.asyncio
async def test_write_sync_serialized_sets_error_and_closes_on_db_failure():
    """F-15: write_sync_serialized 落库抛错时必须记录 _write_error、置 _closed 并唤醒等待者，防止后续静默成功。"""
    def boom(**_):
        raise RuntimeError("sync write failed")

    writer = _OrderedAsyncProgressWriter(job_id="sync-err", write_fn=boom)
    with pytest.raises(RuntimeError, match="sync write failed"):
        await writer.write_sync_serialized({"items": [1]})
    assert writer._closed is True
    assert isinstance(writer._write_error, RuntimeError)
    with pytest.raises(RuntimeError, match="sync write failed"):
        await writer.drain()
    with pytest.raises(RuntimeError, match="sync write failed"):
        await writer.flush_now({"items": [3]})
