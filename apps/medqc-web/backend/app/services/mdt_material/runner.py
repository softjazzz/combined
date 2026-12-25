"""随业务 API 自动启停的嵌入式 MDT 任务消费器。

设计原则：
1. 默认随 `medqc-business-api` 自动运行，确保现场仅有 API + Web 服务时，提交 MDT 生成任务后立即可被领取执行，无需额外手工启动独立 Worker 或新增 systemd 服务。
2. 复用既有 PostgreSQL `JobQueue`（`pg_advisory_xact_lock` + `FOR UPDATE SKIP LOCKED` + 租约续期），并在独立专用线程池中执行 `worker.run_lease`，不阻塞 API 事件循环，也不与质控执行器竞争资源。
3. 如现场部署希望改用独立进程 `python -m app.services.mdt_material.worker`，可显式配置 `MEDQC_MDT_EMBEDDED_WORKER_ENABLED=0`；即使多进程并发，数据库租约防重机制仍保证同一任务仅被消费一次。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
import logging
import os
from typing import Any

import sqlalchemy as sa

from .access import _is_explicitly_disabled, generation_enabled
from .jobs import JobQueue, Lease
from .repository import MaterialRepository
from .worker import run_lease

logger = logging.getLogger(__name__)


def embedded_worker_enabled() -> bool:
    """是否允许在业务 API 进程内自动运行 MDT 后台消费循环（默认启用）。"""
    return generation_enabled() and not _is_explicitly_disabled("MEDQC_MDT_EMBEDDED_WORKER_ENABLED")


def _max_active_cases() -> int:
    try:
        return max(1, int(os.getenv("MEDQC_MDT_ACTIVE_CASES", "2")))
    except (TypeError, ValueError):
        return 2


def _poll_interval_seconds() -> float:
    try:
        return max(0.2, min(5.0, float(os.getenv("MEDQC_MDT_WORKER_POLL_SECONDS", "0.6"))))
    except (TypeError, ValueError):
        return 0.6


def _get_engine():
    from ...database import connection as database_connection

    return database_connection.engine


def _queue_schema_ready(engine) -> bool:
    if engine is None or getattr(getattr(engine, "dialect", None), "name", None) != "postgresql":
        return False
    try:
        inspector = sa.inspect(engine)
        return bool(inspector.has_table("mdt_material", schema="qc"))
    except Exception:
        return False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _run_lease_in_thread(queue: JobQueue, lease: Lease) -> bool:
    return asyncio.run(run_lease(queue, lease))


def _ensure_state(app) -> dict[str, Any]:
    state = getattr(app.state, "mdt_worker_state", None)
    if not isinstance(state, dict):
        state = {
            "enabled": embedded_worker_enabled(),
            "mode": "embedded" if embedded_worker_enabled() else (
                "external" if generation_enabled() else "disabled"
            ),
            "running": False,
            "active_leases": 0,
            "claimed_total": 0,
            "last_poll_at": None,
            "last_error": None,
            "reason": "not_started",
        }
        app.state.mdt_worker_state = state
    return state


async def _worker_loop(app) -> None:
    state = _ensure_state(app)
    engine = _get_engine()
    if not _queue_schema_ready(engine):
        state.update(running=False, reason="queue_table_unavailable")
        logger.warning("MDT 嵌入式消费器未启动：PostgreSQL 或 qc.mdt_material 表不可用")
        return

    capacity = _max_active_cases()
    queue = JobQueue(MaterialRepository(engine), max_active=capacity)
    executor = ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="medqc-mdt-worker")
    app.state.mdt_worker_executor = executor
    active: set[Future[Any]] = set()
    state.update(
        enabled=True,
        mode="embedded",
        running=True,
        active_leases=0,
        last_error=None,
        reason="ok",
    )
    logger.info("MDT 嵌入式后台消费器已启动 (capacity=%d)", capacity)
    try:
        while embedded_worker_enabled():
            active = {future for future in active if not future.done()}
            state["active_leases"] = len(active)
            state["last_poll_at"] = _utc_now_iso()
            try:
                if len(active) < capacity:
                    lease = await asyncio.to_thread(queue.claim)
                    if lease is not None:
                        future = executor.submit(_run_lease_in_thread, queue, lease)
                        active.add(future)
                        state["active_leases"] = len(active)
                        state["claimed_total"] = int(state.get("claimed_total", 0)) + 1
                        state["last_error"] = None
                        continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state["last_error"] = type(exc).__name__
                logger.warning("MDT 任务领取异常，将稍后重试: error=%s", type(exc).__name__)
                await asyncio.sleep(3.0)
                continue
            await asyncio.sleep(_poll_interval_seconds())
    except asyncio.CancelledError:
        raise
    finally:
        state["running"] = False
        state["active_leases"] = sum(1 for future in active if not future.done())
        if not embedded_worker_enabled():
            state["reason"] = "disabled_by_config"
            state["mode"] = "external" if generation_enabled() else "disabled"
        else:
            state["reason"] = "stopped"
        executor.shutdown(wait=False, cancel_futures=False)
        if getattr(app.state, "mdt_worker_executor", None) is executor:
            app.state.mdt_worker_executor = None
        logger.info("MDT 嵌入式后台消费器已停止")


def start(app) -> bool:
    """在 FastAPI 主事件循环中启动嵌入式 MDT 后台消费器（幂等）。"""
    state = _ensure_state(app)
    if not embedded_worker_enabled():
        state.update(
            enabled=False,
            mode="external" if generation_enabled() else "disabled",
            running=False,
            reason="disabled_by_config",
        )
        return False

    existing = getattr(app.state, "mdt_worker_task", None)
    if existing is not None and not existing.done():
        return True

    engine = _get_engine()
    if not _queue_schema_ready(engine):
        state.update(
            enabled=True,
            mode="embedded",
            running=False,
            reason="queue_table_unavailable",
        )
        return False

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        state.update(running=False, reason="no_running_loop")
        return False

    app.state.mdt_worker_loop = loop
    app.state.mdt_worker_task = loop.create_task(_worker_loop(app))
    state.update(enabled=True, mode="embedded", running=True, reason="ok")
    return True


def ensure_started(app) -> bool:
    """供提交任务入口调用：确保托管 API 进程内的嵌入式消费器处于运行态（线程安全）。"""
    if not getattr(app.state, "mdt_worker_managed", False):
        return False
    if not embedded_worker_enabled():
        return False
    existing = getattr(app.state, "mdt_worker_task", None)
    if existing is not None and not existing.done():
        return True
    loop = getattr(app.state, "mdt_worker_loop", None)
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(start, app)
        return True
    return start(app)


async def stop(app) -> None:
    task = getattr(app.state, "mdt_worker_task", None)
    app.state.mdt_worker_task = None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    executor = getattr(app.state, "mdt_worker_executor", None)
    app.state.mdt_worker_executor = None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=False)


def status_snapshot(app) -> dict[str, Any]:
    """供 /api/v1/health 等只读健康检查返回 MDT 消费器状态。"""
    state = dict(_ensure_state(app))
    task = getattr(app.state, "mdt_worker_task", None)
    running = bool(task is not None and not task.done())
    state["enabled"] = embedded_worker_enabled()
    if not state["enabled"]:
        state["mode"] = "external" if generation_enabled() else "disabled"
        state["running"] = False
    else:
        state["mode"] = "embedded"
        state["running"] = running
    return state
