"""每日质控计划：仅持久管理账号可配置，不提供立即执行入口。"""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from ..core.security import get_current_user
from ..core.settings import get_settings
from ..core.response import success_response
from ..services.daily_qc import service
from ..services.daily_qc.contracts import PlanInput
from ..services.daily_qc.store import PlanConflict
from ..services.qc_workspace.result_role_projection import is_restricted_demo_account


router = APIRouter(prefix="/api/v1/qc/daily-schedules", tags=["daily-qc-schedules"])


def store_dependency():
    try:
        return service.default_store()
    except RuntimeError as exc:
        raise HTTPException(503, "定时质控存储未配置") from exc


def authorized(current_user=Depends(get_current_user), store=Depends(store_dependency)):
    if is_restricted_demo_account(current_user):
        raise HTTPException(403, "演示账号禁止修改定时质控配置")
    actor_id = str(current_user.get("id") or "")
    person = service.require_manager(store, actor_id)
    return store, actor_id, service.can_manage_all_owners(person)


def authorized_viewer(
    current_user=Depends(get_current_user), store=Depends(store_dependency)
):
    actor_id = str(current_user.get("id") or "")
    person = service.require_schedule_viewer(store, actor_id)
    all_owners = service.can_view_all_schedule_owners(person)
    scoped_inst = service._scoped_institute(person)
    return store, actor_id, all_owners, scoped_inst


@router.get("/options")
def options(
    institute_id: str | None = None,
    scope: str = Query("final", pattern="^(running|final)$"),
    context=Depends(authorized),
):
    store, actor, _ = context
    try:
        return success_response(
            service.options(store, actor, institute_id=institute_id, scope=scope)
        )
    except SQLAlchemyError as exc:
        raise HTTPException(503, "计划选项读取失败") from exc


@router.get("")
def list_plans(request: Request, context=Depends(authorized_viewer)):
    store, actor, all_owners, scoped_inst = context
    try:
        rows = [
            service.project_plan(row)
            for row in store.list(actor, all_owners=all_owners)
        ]
        if scoped_inst is not None and all_owners:
            rows = [
                row
                for row in rows
                if str(row.get("institute_id") or "") == scoped_inst
            ]
    except SQLAlchemyError as exc:
        raise HTTPException(503, "定时质控存储未就绪，请先执行064迁移") from exc
    return success_response(
        {
            "items": rows,
            "scheduler_enabled": get_settings().QC_DAILY_SCHEDULER_ENABLED,
            "local_process_active": bool(
                (task := getattr(request.app.state, "daily_qc_task", None)) is not None
                and not task.done()
            ),
        }
    )


@router.post("")
def create_plan(payload: PlanInput, context=Depends(authorized)):
    store, actor, _ = context
    service.assert_plan_institute_scope(store, actor, payload.institute_id)
    definition = service.validate_definition(store, actor, payload)
    try:
        plan_id = store.save(actor, definition, datetime.now(timezone.utc))
        return success_response(service.project_plan(store.current(plan_id)))
    except PlanConflict as exc:
        raise HTTPException(409, "计划数量已达到上限") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "定时质控存储未就绪，未保存计划") from exc


class PlanUpdate(BaseModel):
    revision: int = Field(ge=1)
    definition: PlanInput


@router.put("/{plan_id}")
def update_plan(plan_id: UUID, payload: PlanUpdate, context=Depends(authorized)):
    store, actor, all_owners = context
    service.assert_plan_institute_scope(store, actor, payload.definition.institute_id)
    definition = service.validate_definition(store, actor, payload.definition)
    try:
        store.save(
            actor,
            definition,
            datetime.now(timezone.utc),
            str(plan_id),
            payload.revision,
            all_owners=all_owners,
        )
        return success_response(service.project_plan(store.current(str(plan_id))))
    except PlanConflict as exc:
        raise HTTPException(409, "计划已变化或无权访问，请刷新后重试") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "计划保存失败") from exc


@router.delete("/{plan_id}")
def delete_plan(plan_id: UUID, context=Depends(authorized)):
    store, actor, all_owners = context
    try:
        store.delete(str(plan_id), actor, all_owners=all_owners)
        return success_response({"id": str(plan_id), "deleted": True})
    except KeyError as exc:
        raise HTTPException(404, "计划不存在或无权删除") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "计划删除失败") from exc


@router.get("/{plan_id}/runs")
def history(plan_id: UUID, context=Depends(authorized_viewer)):
    store, actor, all_owners, scoped_inst = context
    try:
        if scoped_inst is not None and all_owners:
            plan_row = store.current(str(plan_id))
            if not plan_row:
                raise KeyError("plan_not_found")
            plan_def = service.project_plan(plan_row)
            if str(plan_def.get("institute_id") or "") != scoped_inst:
                raise KeyError("plan_not_found")
        return success_response(
            {
                "items": [
                    service.project_run(row)
                    for row in store.history(str(plan_id), actor, all_owners=all_owners)
                ]
            }
        )
    except KeyError as exc:
        raise HTTPException(404, "计划不存在或无权查看") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "触发记录读取失败") from exc
