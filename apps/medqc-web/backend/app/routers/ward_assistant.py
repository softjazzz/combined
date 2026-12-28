"""AI 管床助手 V1.1 路由（全量在院速览、双时间戳新动态、个人状态/待办 CRUD 与三类工作清单）。

前缀 `/api/v1/ward-assistant`（`daily-note/*` 4 个端点由独立路由模块承载）。
所有端点统一返回 `success_response(...)`，并严格执行 fail-closed 权限、机构与病例作用域隔离。
"""
from __future__ import annotations

from typing import Annotated, Any, Dict, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from ..core.response import get_trace_id, success_response
from ..core.security import get_current_user
from ..services.ward_assistant.access import (
    authorize_ward_case,
    build_case_authorizer,
    resolve_request_clinical_source_id,
    resolve_ward_assistant_actor,
    resolve_ward_case_scope,
)
from ..services.ward_assistant.roster_aggregator import (
    collect_case_dynamics,
    collect_ward_roster,
    resolve_window_start,
)
from ..services.ward_assistant.state_store import (
    WardTodoClockConflictError,
    batch_update_handover_order,
    create_todos,
    delete_todo,
    get_global_watermark,
    get_or_update_patient_state,
    get_todo_by_id,
    hospital_now,
    list_todos,
    mark_viewed,
    update_todo,
)
from ..services.ward_assistant.worklist_service import (
    build_morning_worklist,
    build_sbar_worklist,
    build_tomorrow_worklist,
)

router = APIRouter(prefix="/api/v1/ward-assistant", tags=["ward-assistant"])

Coordinate = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
WindowMode = Literal["since_last", "24h", "48h", "custom"]
SortMode = Literal["priority", "bed", "visit"]
TodoCategory = Literal["review", "pending_report", "consult", "pre_op", "discharge", "memo"]
TodoSourceType = Literal["manual", "plan_tracking", "daily_note_plan", "mdt_handoff"]
TodoStatus = Literal["open", "done", "deferred", "archived"]


class RosterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    window: WindowMode = "since_last"
    custom_since: str | None = Field(default=None, max_length=64)
    sort: SortMode = "priority"
    filter: str = Field(default="all", max_length=32)
    q: str = Field(default="", max_length=128)
    clinical_source_id: str | None = Field(default=None, max_length=64)


class MarkViewedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["global", "case"] = "global"
    institute_id: str = Field(default="", max_length=128)
    patient_id: str = Field(default="", max_length=128)
    visit_id: str = Field(default="", max_length=128)
    clinical_source_id: str | None = Field(default=None, max_length=64)


class CaseDynamicsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    institute_id: Coordinate
    patient_id: Coordinate
    visit_id: Coordinate
    window: WindowMode = "24h"
    custom_since: str | None = Field(default=None, max_length=64)
    clinical_source_id: str | None = Field(default=None, max_length=64)


class CaseStateUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    institute_id: Coordinate
    patient_id: Coordinate
    visit_id: Coordinate
    is_starred: bool | None = None
    is_priority: bool | None = None
    personal_memo: str | None = Field(default=None, max_length=1000)
    shift_handover_note: str | None = Field(default=None, max_length=2000)
    shift_included: bool | None = None
    shift_sort_order: int | None = Field(default=None, ge=0, le=100000)
    clinical_source_id: str | None = Field(default=None, max_length=64)


class HandoverOrderItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    institute_id: Coordinate
    patient_id: Coordinate
    visit_id: Coordinate
    shift_included: bool = True
    shift_sort_order: int | None = Field(default=None, ge=0, le=100000)
    shift_handover_note: str | None = Field(default=None, max_length=2000)


class HandoverOrderBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[HandoverOrderItem] = Field(default_factory=list, max_length=200)
    clear_unlisted: bool = False
    clinical_source_id: str | None = Field(default=None, max_length=64)


class TodoCreateItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    institute_id: Coordinate
    patient_id: Coordinate
    visit_id: Coordinate
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    category: TodoCategory = "memo"
    source_type: TodoSourceType = "manual"
    due_date: str | None = Field(default=None, max_length=32)
    source_ref_hash: str | None = Field(default=None, max_length=64)


class TodoCreateRequest(BaseModel):
    """兼容单条提交或批量 items 提交（如病程计划确认入待办）。"""

    model_config = ConfigDict(extra="forbid")
    items: list[TodoCreateItem] | None = Field(default=None, max_length=100)
    institute_id: str | None = Field(default=None, max_length=128)
    patient_id: str | None = Field(default=None, max_length=128)
    visit_id: str | None = Field(default=None, max_length=128)
    content: str | None = Field(default=None, max_length=500)
    category: TodoCategory = "memo"
    source_type: TodoSourceType = "manual"
    due_date: str | None = Field(default=None, max_length=32)
    source_ref_hash: str | None = Field(default=None, max_length=64)
    clinical_source_id: str | None = Field(default=None, max_length=64)


class TodoUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None = None
    category: TodoCategory | None = None
    due_date: str | None = Field(default=None, max_length=32)
    status: TodoStatus | None = None
    defer_to_tomorrow: bool = False
    clinical_source_id: str | None = Field(default=None, max_length=64)


class MorningWorklistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    window: WindowMode = "24h"
    custom_since: str | None = Field(default=None, max_length=64)
    sort: SortMode = "priority"
    starred_only: bool = False
    clinical_source_id: str | None = Field(default=None, max_length=64)


class SbarWorklistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    window: WindowMode = "24h"
    custom_since: str | None = Field(default=None, max_length=64)
    include_all_starred: bool = True
    clinical_source_id: str | None = Field(default=None, max_length=64)


class TomorrowWorklistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_date: str | None = Field(default=None, max_length=32)
    categories: list[TodoCategory] | None = None
    include_overdue: bool = True
    clinical_source_id: str | None = Field(default=None, max_length=64)


# ==================== 1. 全量速览与新动态 ====================


@router.post("/roster")
async def post_ward_roster(
    request: Request,
    payload: RosterRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=False
    )
    case_scope = await run_in_threadpool(
        resolve_ward_case_scope, request, current_user, actor, require_write=False
    )
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)
    data = await run_in_threadpool(
        collect_ward_roster,
        actor=actor,
        case_scope=case_scope,
        clinical_source_id=source_id,
        window=payload.window,
        custom_since=payload.custom_since,
        sort=payload.sort,
        filter_mode=payload.filter,
        q=payload.q,
    )
    return success_response(
        data=data,
        message="已加载在院患者管床速览",
        trace_id=get_trace_id(request),
    )


@router.post("/watermark/mark-viewed")
async def post_mark_viewed(
    request: Request,
    payload: MarkViewedRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)
    if payload.scope == "case":
        actor_id, iid, pid, vid = await run_in_threadpool(
            authorize_ward_case,
            request,
            current_user,
            institute_id=payload.institute_id,
            patient_id=payload.patient_id,
            visit_id=payload.visit_id,
            require_write=True,
        )
        data = await run_in_threadpool(
            mark_viewed,
            actor_id=actor_id,
            institute_id=iid,
            clinical_source_id=source_id,
            scope="case",
            patient_id=pid,
            visit_id=vid,
        )
    else:
        actor = await run_in_threadpool(
            resolve_ward_assistant_actor, current_user, require_write=True
        )
        data = await run_in_threadpool(
            mark_viewed,
            actor_id=actor["actor_id"],
            institute_id=actor["institute_id"],
            clinical_source_id=source_id,
            scope="global",
        )
    return success_response(
        data=data,
        message="已更新查看水位线",
        trace_id=get_trace_id(request),
    )


@router.post("/cases/dynamics")
async def post_case_dynamics(
    request: Request,
    payload: CaseDynamicsRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=False
    )
    actor_id, iid, pid, vid = await run_in_threadpool(
        authorize_ward_case,
        request,
        current_user,
        institute_id=payload.institute_id,
        patient_id=payload.patient_id,
        visit_id=payload.visit_id,
        require_write=False,
    )
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)
    now_dt = hospital_now().replace(tzinfo=None)
    watermark = None
    if payload.window == "since_last":
        watermark = await run_in_threadpool(
            get_global_watermark,
            actor_id=actor_id,
            institute_id=actor["institute_id"],
            clinical_source_id=source_id,
        )
    window_start, _resolved, _fallback = resolve_window_start(
        window=payload.window,
        custom_since=payload.custom_since,
        now_dt=now_dt,
        global_watermark=watermark,
    )
    data = await run_in_threadpool(
        collect_case_dynamics,
        institute_id=iid,
        patient_id=pid,
        visit_id=vid,
        window_start=window_start,
        now=now_dt,
    )
    return success_response(
        data=data,
        message="已加载患者新动态",
        trace_id=get_trace_id(request),
    )


# ==================== 2. 个人状态与待办 ====================


@router.put("/cases/state")
async def put_case_state(
    request: Request,
    payload: CaseStateUpdateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor_id, iid, pid, vid = await run_in_threadpool(
        authorize_ward_case,
        request,
        current_user,
        institute_id=payload.institute_id,
        patient_id=payload.patient_id,
        visit_id=payload.visit_id,
        require_write=True,
    )
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)
    try:
        data = await run_in_threadpool(
            get_or_update_patient_state,
            actor_id=actor_id,
            institute_id=iid,
            clinical_source_id=source_id,
            patient_id=pid,
            visit_id=vid,
            is_starred=payload.is_starred,
            is_priority=payload.is_priority,
            personal_memo=payload.personal_memo,
            shift_handover_note=payload.shift_handover_note,
            shift_included=payload.shift_included,
            shift_sort_order=payload.shift_sort_order,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return success_response(
        data=data,
        message="已保存个人管床状态",
        trace_id=get_trace_id(request),
    )


@router.put("/handover/order")
async def put_handover_order(
    request: Request,
    payload: HandoverOrderBatchRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=True
    )
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)

    authorized_items: list[dict[str, Any]] = []
    for item in payload.items:
        _actor_id, iid, pid, vid = await run_in_threadpool(
            authorize_ward_case,
            request,
            current_user,
            institute_id=item.institute_id,
            patient_id=item.patient_id,
            visit_id=item.visit_id,
            require_write=True,
        )
        authorized_items.append(
            {
                "institute_id": iid,
                "patient_id": pid,
                "visit_id": vid,
                "shift_included": item.shift_included,
                "shift_sort_order": item.shift_sort_order,
                "shift_handover_note": item.shift_handover_note,
            }
        )
    try:
        updated = await run_in_threadpool(
            batch_update_handover_order,
            actor_id=actor["actor_id"],
            institute_id=actor["institute_id"] if not actor["is_global_institute"] else None,
            clinical_source_id=source_id,
            items=authorized_items,
            clear_unlisted=payload.clear_unlisted,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return success_response(
        data={"items": updated, "total": len(updated)},
        message="已保存 SBAR 交班排序与勾选",
        trace_id=get_trace_id(request),
    )


@router.get("/todos")
async def get_todos(
    request: Request,
    status: str | None = Query(default=None, max_length=24),
    patient_id: str | None = Query(default=None, max_length=128),
    visit_id: str | None = Query(default=None, max_length=128),
    category: str | None = Query(default=None, max_length=32),
    source_id: str | None = Query(default=None, max_length=64),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=False
    )
    case_scope = await run_in_threadpool(
        resolve_ward_case_scope, request, current_user, actor, require_write=False
    )
    resolved_source = resolve_request_clinical_source_id(request, source_id)
    case_authorizer = build_case_authorizer(case_scope=case_scope, actor=actor)
    try:
        data = await run_in_threadpool(
            list_todos,
            actor_id=actor["actor_id"],
            institute_id=actor["institute_id"] if not actor["is_global_institute"] else None,
            clinical_source_id=resolved_source,
            status=status,
            patient_id=patient_id,
            visit_id=visit_id,
            category=category,
            case_authorizer=case_authorizer,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return success_response(
        data=data,
        message="已加载我的待办",
        trace_id=get_trace_id(request),
    )


@router.post("/todos")
async def post_todos(
    request: Request,
    payload: TodoCreateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=True
    )
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)

    raw_items: list[dict[str, Any]] = []
    if payload.items is not None:
        raw_items = [item.model_dump() for item in payload.items]
    elif payload.content is not None and payload.institute_id and payload.patient_id and payload.visit_id:
        raw_items = [
            {
                "institute_id": payload.institute_id,
                "patient_id": payload.patient_id,
                "visit_id": payload.visit_id,
                "content": payload.content,
                "category": payload.category,
                "source_type": payload.source_type,
                "due_date": payload.due_date,
                "source_ref_hash": payload.source_ref_hash,
            }
        ]
    if not raw_items:
        raise HTTPException(status_code=422, detail="请提供至少一条待办内容及完整病例三坐标")

    authorized_items: list[dict[str, Any]] = []
    for item in raw_items:
        _actor_id, iid, pid, vid = await run_in_threadpool(
            authorize_ward_case,
            request,
            current_user,
            institute_id=str(item.get("institute_id") or ""),
            patient_id=str(item.get("patient_id") or ""),
            visit_id=str(item.get("visit_id") or ""),
            require_write=True,
        )
        authorized_items.append({**item, "institute_id": iid, "patient_id": pid, "visit_id": vid})

    try:
        data = await run_in_threadpool(
            create_todos,
            actor_id=actor["actor_id"],
            institute_id=actor["institute_id"] if not actor["is_global_institute"] else None,
            clinical_source_id=source_id,
            items=authorized_items,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return success_response(
        data=data,
        message="已加入我的待办",
        trace_id=get_trace_id(request),
    )


@router.patch("/todos/{todo_id}")
async def patch_todo(
    request: Request,
    todo_id: str,
    payload: TodoUpdateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=True
    )
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)
    existing_todo = await run_in_threadpool(
        get_todo_by_id,
        actor_id=actor["actor_id"],
        institute_id=actor["institute_id"] if not actor["is_global_institute"] else None,
        clinical_source_id=source_id,
        todo_id=todo_id,
    )
    if existing_todo is None:
        raise HTTPException(status_code=404, detail="待办不存在或无权操作")
    await run_in_threadpool(
        authorize_ward_case,
        request,
        current_user,
        institute_id=existing_todo["institute_id"],
        patient_id=existing_todo["patient_id"],
        visit_id=existing_todo["visit_id"],
        require_write=True,
    )
    try:
        data = await run_in_threadpool(
            update_todo,
            actor_id=actor["actor_id"],
            institute_id=actor["institute_id"] if not actor["is_global_institute"] else None,
            clinical_source_id=source_id,
            todo_id=todo_id,
            content=payload.content,
            category=payload.category,
            due_date=payload.due_date,
            status=payload.status,
            defer_to_tomorrow=payload.defer_to_tomorrow,
            manual_confirm=True,
        )
    except WardTodoClockConflictError as exc:
        raise HTTPException(status_code=409, detail=exc.to_detail()) from None
    except LookupError:
        raise HTTPException(status_code=404, detail="待办不存在或无权操作") from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return success_response(
        data=data,
        message="已更新待办",
        trace_id=get_trace_id(request),
    )


@router.delete("/todos/{todo_id}")
async def remove_todo(
    request: Request,
    todo_id: str,
    source_id: str | None = Query(default=None, max_length=64),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=True
    )
    resolved_source = resolve_request_clinical_source_id(request, source_id)
    existing_todo = await run_in_threadpool(
        get_todo_by_id,
        actor_id=actor["actor_id"],
        institute_id=actor["institute_id"] if not actor["is_global_institute"] else None,
        clinical_source_id=resolved_source,
        todo_id=todo_id,
    )
    if existing_todo is None:
        raise HTTPException(status_code=404, detail="待办不存在或无权操作")
    await run_in_threadpool(
        authorize_ward_case,
        request,
        current_user,
        institute_id=existing_todo["institute_id"],
        patient_id=existing_todo["patient_id"],
        visit_id=existing_todo["visit_id"],
        require_write=True,
    )
    try:
        data = await run_in_threadpool(
            delete_todo,
            actor_id=actor["actor_id"],
            institute_id=actor["institute_id"] if not actor["is_global_institute"] else None,
            clinical_source_id=resolved_source,
            todo_id=todo_id,
        )
    except WardTodoClockConflictError as exc:
        raise HTTPException(status_code=409, detail=exc.to_detail()) from None
    except LookupError:
        raise HTTPException(status_code=404, detail="待办不存在或无权操作") from None
    return success_response(
        data=data,
        message="已删除待办",
        trace_id=get_trace_id(request),
    )


# ==================== 3. 三类工作清单（0 LLM） ====================


@router.post("/worklists/morning")
async def post_morning_worklist(
    request: Request,
    payload: MorningWorklistRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=False
    )
    case_scope = await run_in_threadpool(
        resolve_ward_case_scope, request, current_user, actor, require_write=False
    )
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)
    data = await run_in_threadpool(
        build_morning_worklist,
        actor=actor,
        case_scope=case_scope,
        clinical_source_id=source_id,
        window=payload.window,
        custom_since=payload.custom_since,
        sort=payload.sort,
        starred_only=payload.starred_only,
    )
    return success_response(
        data=data,
        message="已生成早查房工作清单",
        trace_id=get_trace_id(request),
    )


@router.post("/worklists/sbar")
async def post_sbar_worklist(
    request: Request,
    payload: SbarWorklistRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=False
    )
    case_scope = await run_in_threadpool(
        resolve_ward_case_scope, request, current_user, actor, require_write=False
    )
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)
    data = await run_in_threadpool(
        build_sbar_worklist,
        actor=actor,
        case_scope=case_scope,
        clinical_source_id=source_id,
        window=payload.window,
        custom_since=payload.custom_since,
        include_all_starred=payload.include_all_starred,
    )
    return success_response(
        data=data,
        message="已生成值班交班清单（SBAR）",
        trace_id=get_trace_id(request),
    )


@router.post("/worklists/tomorrow")
async def post_tomorrow_worklist(
    request: Request,
    payload: TomorrowWorklistRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    actor = await run_in_threadpool(
        resolve_ward_assistant_actor, current_user, require_write=False
    )
    case_scope = await run_in_threadpool(
        resolve_ward_case_scope, request, current_user, actor, require_write=False
    )
    source_id = resolve_request_clinical_source_id(request, payload.clinical_source_id)
    try:
        data = await run_in_threadpool(
            build_tomorrow_worklist,
            actor=actor,
            case_scope=case_scope,
            clinical_source_id=source_id,
            target_date=payload.target_date,
            categories=payload.categories,
            include_overdue=payload.include_overdue,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return success_response(
        data=data,
        message="已生成明日工作清单",
        trace_id=get_trace_id(request),
    )
