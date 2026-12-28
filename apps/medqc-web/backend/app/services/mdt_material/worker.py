"""独立消费进程。用 python -m app.services.mdt_material.worker 启动，不嵌入 API 或质控 worker。"""

import asyncio
import logging
import os
import time
from contextlib import contextmanager, suppress

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder

from ...database import clinical_connection
from ...schemas.mdt_material import GenerateRequest
from .. import clinical_sources, doctor_case_scope
from ..case_material_snapshot import source_binding
from ..clinical_demo_ward.clock import demo_context, is_demo_source_id
from ..clinical_demo_ward.service import resolve_demo_worker_context
from ..clinical_source_contract import KEYS
from ..detached_task_runner import submit_detached_task
from ..product_activation import ProductActivationError, get_product_activation_service
from . import context
from .access import DemoMdtCaseScope, generation_enabled, reauthorize
from .draft import DraftError
from .extraction import Budget, ExtractionFailed, extract_facts
from .jobs import JobQueue, Lease
from .pipeline import generate_draft
from .privacy import GenerationRevoked, ModelFailure, PrivacyBlocked, model_key
from .repository import MaterialRepository

logger = logging.getLogger(__name__)


def _resolve_lease_source(lease: Lease, case: dict):
    if not generation_enabled():
        raise PermissionError
    if is_demo_source_id(getattr(lease, "source_id", None)):
        raw_request = getattr(lease, "request", None)
        demo_meta = raw_request.get("_demo_context") if isinstance(raw_request, dict) else None
        demo_ctx, selected = resolve_demo_worker_context(
            source_id=str(lease.source_id),
            binding=getattr(lease, "binding", None),
            demo_meta=demo_meta,
            actor_id=getattr(lease, "actor_id", None),
        )
        return demo_ctx, selected
    # 只保存来源名称和不可逆绑定，凭据按当前配置重新取得。登记的本地副本仍走原权限入口。
    if clinical_sources._registered_local_case(case):
        selected = clinical_sources.legacy_snapshot()
    else:
        selected = clinical_sources.snapshot(clinical_sources.configuration(), lease.source_id)
    if selected["id"] != lease.source_id:
        raise HTTPException(409, "mdt_source_changed")
    return None, selected


def _selection(lease: Lease, case: dict):
    _, selected = _resolve_lease_source(lease, case)
    return selected


@contextmanager
def _bound_lease_source(lease: Lease, case: dict):
    demo_ctx, selection = _resolve_lease_source(lease, case)
    with demo_context(demo_ctx), clinical_connection.selected(selection):
        yield demo_ctx, selection


def _authorize(lease: Lease, case: dict):
    if not generation_enabled():
        raise PermissionError
    try:
        get_product_activation_service().enforce()
    except ProductActivationError:
        raise PermissionError from None
    if source_binding(tuple(case[k] for k in KEYS)) != lease.binding:
        raise HTTPException(409, "mdt_source_changed")
    scope = reauthorize(lease.actor_id, case)
    if isinstance(scope, DemoMdtCaseScope):
        from ..medical_records.detail_service import _normalize_user_roles

        actor = dict(scope.actor)
        actor["id"] = lease.actor_id
        roles = sorted(_normalize_user_roles(actor))
        if not roles:
            raise HTTPException(403, "当前账号缺少有效角色，拒绝继续执行演示任务")
        actor["roles"] = roles
        return actor
    role = "dept_director" if isinstance(scope, doctor_case_scope.DepartmentCaseScope) else "doctor"
    return {"id": lease.actor_id, "roles": [role]}


def _verify_current(lease, case):
    with _bound_lease_source(lease, case):
        return _authorize(lease, case)


class _JobClient:
    """在最终请求通过身份门禁后按任务分配模型名额，等待期间不占用连接。"""

    def __init__(self, queue, lease, case, concurrency, client):
        self.queue, self.lease, self.case = queue, lease, case
        self.model = model_key(client)
        self.client = client
        self.concurrency = concurrency
        self.total = min(
            max(1, int(os.getenv("MEDQC_MDT_MODEL_SLOTS", "8"))),
            max(1, int(getattr(client, "http_max_concurrency", 8))),
        )

    async def generate(self, prompt, **options):
        from .quota import model_slot

        async with model_slot(self.queue.engine, self.lease, total=self.total, per_case=self.concurrency):
            try:
                await asyncio.to_thread(_verify_current, self.lease, self.case)
            except PermissionError:
                raise GenerationRevoked() from None
            except HTTPException as exc:
                if exc.status_code == 403:
                    raise GenerationRevoked() from None
                raise
            return await self.client.generate(prompt, **options)


async def _generate(queue: JobQueue, lease: Lease):
    raw_req = dict(lease.request) if isinstance(lease.request, dict) else {}
    raw_req.pop("_demo_context", None)
    body = GenerateRequest.model_validate(raw_req)
    case = {k: getattr(body, k) for k in KEYS}

    async def progress(stage, percent, done=0, total=0):
        if not await asyncio.to_thread(
            queue.progress, lease, stage=stage, percent=percent, completed_batches=done, total_batches=total
        ):
            raise PermissionError

    await progress("S1", 3)
    demo_ctx, selection = await asyncio.to_thread(_resolve_lease_source, lease, case)
    with demo_context(demo_ctx), clinical_connection.selected(selection):
        user = await asyncio.to_thread(_authorize, lease, case)
        await progress("S2", 8)
        ctx = await asyncio.to_thread(
            context.revalidate,
            body,
            user=user,
            roles=set(user["roles"]),
            source_id=lease.source_id,
            for_model=True,
        )
        await progress("S3", 15)
        budget = Budget(concurrency=int(os.getenv("MEDQC_MDT_EXTRACT_CONCURRENCY", "4")))
        client = _JobClient(queue, lease, case, budget.concurrency, context.model_client())
        info = {"model": client.model}
        await progress("S4", 20)
        bundle = await extract_facts(
            ctx.snapshot,
            budget,
            identity=ctx.privacy,
            client=client,
            progress=lambda done, total: progress("S4", 20 + int(40 * done / max(1, total)), done, total),
            stats=info,
        )
        result = await generate_draft(
            snapshot=ctx.snapshot,
            sources=ctx.sources,
            prepared=ctx.prepared,
            inputs=raw_req,
            facts=bundle.facts,
            nominations=ctx.nominations,
            identity=ctx.privacy,
            client=client,
            progress=progress,
            stats=info,
            staff_names=ctx.staff_names,
            registration=ctx.registration,
        )
        result["evidence_json"]["segments"] = bundle.segments
        result["stats_json"].update(downgraded=bundle.downgraded, cache_hits=bundle.cache_hits)
        if bundle.downgraded:
            result["content_json"]["warnings"].append(
                f"{bundle.downgraded} 份文书因预算限制改为略读，请重点核查。"
            )
    await asyncio.to_thread(_verify_current, lease, case)
    encoded = jsonable_encoder(result)
    return await asyncio.to_thread(
        queue.complete,
        lease,
        content=encoded["content_json"],
        evidence=encoded["evidence_json"],
        stats=encoded["stats_json"],
        model_info=encoded["model_info_json"],
    )


async def _maintain(queue, lease):
    while True:
        await asyncio.sleep(queue.lease_seconds / 3)
        if not await asyncio.to_thread(queue.heartbeat, lease):
            raise PermissionError


async def run_lease(queue: JobQueue, lease: Lease) -> bool:
    """租约丢失即停止模型工作。任何失败都只向队列提交白名单代码。"""
    runner = asyncio.create_task(_generate(queue, lease))
    guard = asyncio.create_task(_maintain(queue, lease))
    try:
        done, _ = await asyncio.wait((runner, guard), return_when=asyncio.FIRST_COMPLETED)
        if guard in done:
            return False
        return runner.result()
    except PrivacyBlocked:
        code = "privacy_blocked"
    except ExtractionFailed:
        code = "extraction_failed"
    except DraftError:
        code = "invalid_draft"
    except ModelFailure:
        code = "model_unavailable"
    except PermissionError:
        code = "access_revoked"
    except HTTPException as exc:
        code = {403: "access_revoked", 409: "source_changed", 422: "source_changed"}.get(
            exc.status_code, "generation_failed"
        )
    except Exception:
        code = "generation_failed"
    finally:
        for task in (guard, runner):
            if not task.done():
                task.cancel()
        await asyncio.gather(guard, runner, return_exceptions=True)
    with suppress(Exception):
        await asyncio.to_thread(queue.fail, lease, code)
    return False


def main():
    from ...database.connection import engine

    if not generation_enabled() or engine is None or engine.dialect.name != "postgresql":
        raise SystemExit("需要开启 MDT 生成功能并配置隔离的任务存储")
    queue = JobQueue(MaterialRepository(engine), max_active=int(os.getenv("MEDQC_MDT_ACTIVE_CASES", "2")))
    # 只在独立进程使用后台线程池。没有空闲线程时不预领租约。
    capacity = min(queue.max_active, max(1, int(os.getenv("MEDQC_DETACHED_TASK_WORKERS", "4"))))
    active = set()
    while generation_enabled():
        active = {future for future in active if not future.done()}
        try:
            if len(active) < capacity and (lease := queue.claim()):
                active.add(submit_detached_task("mdt_material", run_lease, queue, lease))
                continue
        except Exception:
            logger.error("MDT 任务领取失败，将稍后重试")
            time.sleep(3)
        time.sleep(0.6)


if __name__ == "__main__":
    main()
