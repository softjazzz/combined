"""临床演示病区控制路由（/api/v1/clinical-demo-ward/*）。

严格边界：
- 仅向服务端可信主体具备 `can_use_clinical_demo_ward` 权限的账号开放，默认关闭（official）；
- 严禁修改服务器系统时间，仅维护当前账号独立的演示业务时钟与演示病区选择；
- 历史病历演示数据源不可用时直接返回 503，绝不回退生产数据；
- 重置操作仅清理当前授权账号在当前演示病区命名空间下的演示态，绝不影响正式数据。
"""
from __future__ import annotations

from typing import Any, Dict, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from ..core.response import get_trace_id, success_response
from ..core.security import get_current_user
from ..services.clinical_demo_ward import (
    advance_demo_ward_day,
    build_demo_ward_status,
    reset_demo_ward_scenario,
    update_demo_ward_session,
)

router = APIRouter(prefix="/api/v1/clinical-demo-ward", tags=["clinical-demo-ward"])


class DemoSessionUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    demo_mode: Literal["official", "standard", "historical"]
    ward_id: str | None = Field(default=None, max_length=64)
    demo_clock: str | None = Field(default=None, max_length=32)


class DemoAdvanceDayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: int = Field(default=1, ge=-14, le=14)
    demo_mode: Literal["standard", "historical"] | None = None
    ward_id: str | None = Field(default=None, max_length=64)
    current_clock: str | None = Field(default=None, max_length=32)


class DemoResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    demo_mode: Literal["standard", "historical"] | None = None
    ward_id: str | None = Field(default=None, max_length=64)


@router.get("/status")
async def get_demo_ward_status(
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    data = await run_in_threadpool(build_demo_ward_status, current_user)
    return success_response(data=data, message="成功", trace_id=get_trace_id(request))


@router.put("/session")
async def put_demo_ward_session(
    request: Request,
    payload: DemoSessionUpdateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    data = await run_in_threadpool(
        update_demo_ward_session,
        current_user=current_user,
        demo_mode=payload.demo_mode,
        ward_id=payload.ward_id,
        demo_clock=payload.demo_clock,
    )
    return success_response(data=data, message="演示病区设置已更新", trace_id=get_trace_id(request))


@router.post("/advance-day")
async def post_demo_ward_advance_day(
    request: Request,
    payload: DemoAdvanceDayRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    data = await run_in_threadpool(
        advance_demo_ward_day,
        current_user=current_user,
        days=payload.days,
        ward_id=payload.ward_id,
        current_clock=payload.current_clock,
        demo_mode=payload.demo_mode,
    )
    return success_response(data=data, message="演示业务时钟已推进", trace_id=get_trace_id(request))


@router.post("/reset")
async def post_demo_ward_reset(
    request: Request,
    payload: DemoResetRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    data = await run_in_threadpool(
        reset_demo_ward_scenario,
        current_user=current_user,
        demo_mode=payload.demo_mode,
        ward_id=payload.ward_id,
    )
    return success_response(data=data, message="当前演示病区状态已重置", trace_id=get_trace_id(request))
