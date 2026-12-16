"""独立 Worker 的持久恢复 owner：负责 queued 漏投补发与租约过期围栏终结，不派生业务补跑任务。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from enum import Enum
import logging
from typing import Any


logger = logging.getLogger(__name__)


class RecoveryOutcome(str, Enum):
    DELIVERY_ENSURED = "delivery_ensured"
    TERMINAL_FAILURE = "terminal_failure"
    SKIPPED = "skipped"


class WorkerRecovery:
    """恢复 queued 漏投与租约过期 attempt，绝不清空已有成功结果，也不派生业务补跑任务。"""

    def __init__(
        self,
        *,
        repository: Any,
        workspace: Any,
        retry_delay_seconds: float = 5.0,
        stale_after_seconds: float = 180.0,
        scan_interval_seconds: float = 30.0,
    ) -> None:
        if min(retry_delay_seconds, stale_after_seconds, scan_interval_seconds) < 0:
            raise ValueError("recovery timing must not be negative")
        self._repository = repository
        self._workspace = workspace
        self._retry_delay_seconds = float(retry_delay_seconds)
        self._stale_after_seconds = float(stale_after_seconds)
        self._scan_interval_seconds = float(scan_interval_seconds)

    def recover_startup_queued(self) -> dict[str, RecoveryOutcome]:
        outcomes: dict[str, RecoveryOutcome] = {}
        for raw_job_id in self._workspace.list_queued_luxian_0609_batch_job_ids(
            dispatch_mode="rabbitmq"
        ):
            job_id = str(raw_job_id or "").strip()
            if not job_id:
                continue
            outcomes[job_id] = self.ensure_queued_delivery(job_id)
        return outcomes

    def recover_failed_candidates(self) -> dict[str, RecoveryOutcome]:
        """收口 stale fencing 已提交但终态死信尚未登记的崩溃窗口。"""

        outcomes: dict[str, RecoveryOutcome] = {}
        for dispatch in self._repository.list_recovery_candidates(limit=100):
            job_id = str(getattr(dispatch, "job_id", "") or "").strip()
            if not job_id:
                continue
            outcomes[job_id] = self.recover_failed_job(job_id)
        return outcomes

    def ensure_queued_delivery(self, job_id: str) -> RecoveryOutcome:
        dispatch = self._repository.get_dispatch(job_id)
        if (
            dispatch is None
            or str(getattr(dispatch, "mode", "")) != "rabbitmq"
            or self._repository.get_job_status(job_id) != "queued"
        ):
            return RecoveryOutcome.SKIPPED
        generation = int(getattr(dispatch, "generation", 0) or 0)
        if generation <= 0:
            return RecoveryOutcome.SKIPPED
        # 只有持久恢复 owner 可重新开放已 confirmed 但任务仍 queued 的同一 message_id。
        if not self._repository.register_recovery(
            job_id,
            generation,
            recovery_kind="delivery",
            reason_code="startup_queued_reconcile",
            scope=None,
        ):
            raise RuntimeError("queued delivery recovery lost its generation CAS")
        self._repository.ensure_due_delivery(job_id, generation, target="main")
        return RecoveryOutcome.DELIVERY_ENSURED

    def recover_stale_once(self, *, now: datetime | None = None) -> dict[str, RecoveryOutcome]:
        current = now or datetime.utcnow()
        stale_before = current - timedelta(seconds=self._stale_after_seconds)
        # workspace owner 以 status+filters+updated_at CAS fencing；dispatch_mode 保证不误伤非 MQ 任务。
        failed_job_ids = self._workspace.fail_stale_luxian_0609_running_jobs(
            stale_before=stale_before,
            dispatch_mode="rabbitmq",
        )
        return {
            job_id: self.recover_failed_job(job_id, error_code="worker_lease_expired")
            for job_id in failed_job_ids
        }

    def recover_failed_job(
        self, job_id: str, *, error_code: str = "worker_failed"
    ) -> RecoveryOutcome:
        dispatch = self._repository.get_dispatch(job_id)
        if (
            dispatch is None
            or str(getattr(dispatch, "mode", "")) != "rabbitmq"
            or self._repository.get_job_status(job_id) != "failed"
        ):
            return RecoveryOutcome.SKIPPED
        generation = int(getattr(dispatch, "generation", 0) or 0)
        if generation <= 0:
            return RecoveryOutcome.SKIPPED
        if getattr(dispatch, "recovery_reason_code", None) == "retry_successor_created":
            verifier = getattr(self._repository, "verify_legacy_retry_successor", None)
            if verifier is None:
                logger.warning(
                    "历史补跑后继核验器不可用，保持历史记录只读跳过: job_id=%s generation=%s",
                    job_id,
                    generation,
                )
            else:
                ok, reason = verifier(job_id, generation)
                if not ok:
                    logger.warning(
                        "历史补跑后继核验失败，保持历史记录只读跳过: job_id=%s generation=%s reason=%s",
                        job_id,
                        generation,
                        reason,
                    )
            return RecoveryOutcome.SKIPPED
        if getattr(dispatch, "last_failure_code", None):
            return RecoveryOutcome.TERMINAL_FAILURE

        resolved_code = str(error_code or "worker_failed").strip() or "worker_failed"
        if resolved_code == "worker_failed":
            job = self._workspace.get_batch_job_for_processing(job_id=job_id)
            summary = job.get("summary") if isinstance(job, dict) and isinstance(job.get("summary"), dict) else {}
            if summary.get("stale_attempt"):
                resolved_code = "worker_lease_expired"

        if not self._repository.record_terminal_failure(
            job_id,
            generation,
            error_code=resolved_code,
        ):
            refreshed = self._repository.get_dispatch(job_id)
            if refreshed is not None and getattr(refreshed, "last_failure_code", None):
                return RecoveryOutcome.TERMINAL_FAILURE
            raise RuntimeError("failed recovery could not be made terminal")
        return RecoveryOutcome.TERMINAL_FAILURE

    async def run(self) -> None:
        await asyncio.to_thread(self.recover_startup_queued)
        await asyncio.to_thread(self.recover_failed_candidates)
        while True:
            await asyncio.sleep(self._scan_interval_seconds)
            outcomes = await asyncio.to_thread(self.recover_stale_once)
            outcomes.update(await asyncio.to_thread(self.recover_failed_candidates))
            if outcomes:
                logger.warning("QC Worker 已处理 %d 个租约过期任务", len(outcomes))
