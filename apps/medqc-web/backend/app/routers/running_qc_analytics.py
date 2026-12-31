"""运行病历质控每日统计分析、逐级下钻、8-Sheet Excel 导出及任务记录 API。

路由前缀：/api/v1/qc/running
安全与口径不变量：
1. 与 /api/v1/qc/running/{overview,records,tracking} 共用同一套 fail-closed RBAC 解析：
   - doctor：仅限本人授权范围（禁止按其他医生或科室查询，跨范围立即 403；隐藏工程异常态）；
   - dept_qc / dept_director：仅限授权本科室范围（跨科室立即 403）；
   - qc_manager / admin / sync_admin / super_admin：按机构/全院授权范围查看；
2. 零 LLM 调用，仅基于冻结快照与运行账本进行纯确定性聚合；
3. 与终末质控统计/评分/导出完全隔离（scene="running"），且正式统计默认严格隔离推定试评（cohort_mode="formal"）。
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from ..core.response import get_trace_id, success_response
from ..core.security import get_current_user
from ..services.doctor_case_scope import DepartmentCaseScope, DoctorCaseScope
from ..services.running_qc_analytics import (
    RunningQCAnalyticsService,
    UNVERIFIED_ATTRIBUTION_KEY,
    _normalize_dept,
)
from ..services.running_qc_analytics_export import render_running_qc_analytics_workbook
from ..services.running_qc_analytics_store import RunningQCAnalyticsSnapshotStore
from ..services.running_qc_inpatient_adapter import (
    InpatientRosterAdapterError,
    get_active_inpatient_roster_adapter,
    is_inpatient_roster_adapter_enabled,
    resolve_running_qc_source_id,
)
from ..services.ward_assistant.access import resolve_request_clinical_source_id
from .running_qc_workspace import (
    _case_allowed_for_actor,
    _resolve_actor_and_scope,
    _resolve_schedule_summary,
    _session_factory,
    _tracking_service,
)


router = APIRouter(prefix="/api/v1/qc/running", tags=["running-qc-analytics"])


def _resolve_running_source_id(
    request: Request,
    explicit_source_id: Optional[str] = None,
) -> str:
    if get_active_inpatient_roster_adapter(request) is not None:
        return resolve_running_qc_source_id(request, explicit_source_id)
    return resolve_request_clinical_source_id(request, explicit_source_id)


def _analytics_service(request: Request) -> RunningQCAnalyticsService:
    injected = getattr(request.app.state, "running_qc_analytics_service", None)
    if isinstance(injected, RunningQCAnalyticsService):
        return injected
    tracking = _tracking_service(request)
    injected_snap = getattr(request.app.state, "running_qc_snapshot_store", None)
    snap_store = (
        injected_snap
        if isinstance(injected_snap, RunningQCAnalyticsSnapshotStore)
        else RunningQCAnalyticsSnapshotStore(_session_factory())
    )
    return RunningQCAnalyticsService(
        _session_factory(),
        tracking_service=tracking,
        snapshot_store=snap_store,
    )


def _enforce_analytics_query_scope(
    *,
    case_scope: DepartmentCaseScope | DoctorCaseScope | None,
    department: Optional[str],
    doctor: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """对统计筛选参数实施 fail-closed 权限收窄，禁止医生/科主任查询越权科室或医生。"""
    if isinstance(case_scope, DoctorCaseScope):
        if department == UNVERIFIED_ATTRIBUTION_KEY or doctor == UNVERIFIED_ATTRIBUTION_KEY:
            raise HTTPException(status_code=403, detail="医生账号仅可查看本人已核实归属的运行质控统计")
        case_scope.require_filters(department=department, doctor=doctor)
        return department or case_scope.department, doctor or case_scope.doctor_name

    if isinstance(case_scope, DepartmentCaseScope):
        if department == UNVERIFIED_ATTRIBUTION_KEY:
            raise HTTPException(status_code=403, detail="科室角色仅可查看本科室已核实归属的运行质控统计")
        if department and _normalize_dept(department) != _normalize_dept(case_scope.normalized_department()):
            raise HTTPException(status_code=403, detail="无权查看其他科室运行质控统计分析")
        return department or case_scope.department, doctor

    return department, doctor


def _build_scope_filter(
    actor: Mapping[str, Any],
    case_scope: DepartmentCaseScope | DoctorCaseScope | None,
):
    def _allowed(row: Mapping[str, Any]) -> bool:
        return _case_allowed_for_actor(row, actor=actor, case_scope=case_scope)

    return _allowed


def _validate_cohort_mode(cohort_mode: str) -> str:
    norm = str(cohort_mode or "formal").strip().lower()
    if norm not in {"formal", "trial"}:
        raise HTTPException(status_code=422, detail="cohort_mode 仅支持 formal 或 trial")
    return norm


@router.get("/analytics/dashboard")
async def get_running_qc_analytics_dashboard(
    request: Request,
    source_id: Optional[str] = Query(default=None, max_length=64),
    preset: str = Query(default="latest", max_length=24),
    qc_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    start_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    end_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    cohort_mode: str = Query(default="formal", max_length=16),
    department: Optional[str] = Query(default=None, max_length=128),
    doctor: Optional[str] = Query(default=None, max_length=128),
    rule_id: Optional[str] = Query(default=None, max_length=64),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    resolved_source = _resolve_running_source_id(request, source_id)
    resolved_cohort = _validate_cohort_mode(cohort_mode)
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=False
    )
    eff_dept, eff_doctor = _enforce_analytics_query_scope(
        case_scope=case_scope, department=department, doctor=doctor
    )
    inst_filter = None if actor.get("is_global_institute") else (actor.get("institute_id") or None)
    service = _analytics_service(request)

    data = await run_in_threadpool(
        service.build_analytics_dashboard,
        source_id=resolved_source,
        institute_id=inst_filter,
        scope_filter=_build_scope_filter(actor, case_scope),
        restricted_viewer=restricted_viewer,
        preset=preset,
        qc_date=qc_date,
        start_date=start_date,
        end_date=end_date,
        cohort_mode=resolved_cohort,
        department=eff_dept,
        doctor=eff_doctor,
        rule_id=rule_id,
    )
    inpatient_adapter = get_active_inpatient_roster_adapter(request)
    if inpatient_adapter is not None or is_inpatient_roster_adapter_enabled():
        target_day = qc_date or (
            (data.get("scope") or {}).get("anchor_date")
            if isinstance(data.get("scope"), Mapping)
            else None
        )
        target_cutoff = f"{target_day}T00:00:00+08:00" if target_day else None
        source_unavailable = False
        source_status = "available"
        source_error_msg: Optional[str] = None
        if inpatient_adapter is None:
            source_unavailable = True
            source_status = "unavailable"
            source_error_msg = "独立在院数据源只读适配器尚未就绪，未回退出院库。"
        else:
            try:
                await run_in_threadpool(inpatient_adapter.probe_availability, target_cutoff)
            except InpatientRosterAdapterError as exc:
                source_unavailable = True
                source_status = (
                    "no_frozen_snapshot"
                    if exc.code == "inpatient_roster_no_frozen_snapshot"
                    else "unavailable"
                )
                source_error_msg = (
                    "独立在院数据源暂不可用，当前未回退出院库。"
                    if restricted_viewer
                    else exc.user_message
                )
        if isinstance(data.get("scope"), dict):
            data["scope"]["source_unavailable"] = source_unavailable
            data["scope"]["inpatient_source_status"] = source_status
            data["scope"]["source_error_message"] = source_error_msg
        if source_unavailable:
            warnings_list = list(data.get("data_warnings") or [])
            if source_error_msg and source_error_msg not in warnings_list:
                warnings_list.insert(0, source_error_msg)
            data["data_warnings"] = warnings_list
    return success_response(
        data=data,
        message="获取运行病历质控每日统计分析成功",
        trace_id=get_trace_id(request),
    )


@router.get("/analytics/drilldown")
async def get_running_qc_analytics_drilldown(
    request: Request,
    source_id: Optional[str] = Query(default=None, max_length=64),
    preset: str = Query(default="latest", max_length=24),
    qc_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    start_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    end_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    cohort_mode: str = Query(default="formal", max_length=16),
    department: Optional[str] = Query(default=None, max_length=128),
    doctor: Optional[str] = Query(default=None, max_length=128),
    rule_id: Optional[str] = Query(default=None, max_length=64),
    patient_id: Optional[str] = Query(default=None, max_length=128),
    visit_id: Optional[str] = Query(default=None, max_length=128),
    issue_state: str = Query(default="open", max_length=24),
    aging_bucket: Optional[str] = Query(default=None, max_length=24),
    page: int = Query(default=1, ge=1, le=10000),
    page_size: int = Query(default=50, ge=1, le=200),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    resolved_source = _resolve_running_source_id(request, source_id)
    resolved_cohort = _validate_cohort_mode(cohort_mode)
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=False
    )
    eff_dept, eff_doctor = _enforce_analytics_query_scope(
        case_scope=case_scope, department=department, doctor=doctor
    )
    inst_filter = None if actor.get("is_global_institute") else (actor.get("institute_id") or None)
    service = _analytics_service(request)

    result = await run_in_threadpool(
        service.build_drilldown_details,
        source_id=resolved_source,
        institute_id=inst_filter,
        scope_filter=_build_scope_filter(actor, case_scope),
        restricted_viewer=restricted_viewer,
        preset=preset,
        qc_date=qc_date,
        start_date=start_date,
        end_date=end_date,
        cohort_mode=resolved_cohort,
        department=eff_dept,
        doctor=eff_doctor,
        rule_id=rule_id,
        patient_id=patient_id,
        visit_id=visit_id,
        issue_state=issue_state,
        aging_bucket=aging_bucket,
        page=page,
        page_size=page_size,
    )
    payload = {k: v for k, v in result.items() if k != "all_items"}
    return success_response(
        data=payload,
        message="获取运行质控统计下钻明细成功",
        trace_id=get_trace_id(request),
    )


@router.get("/analytics/export")
async def export_running_qc_analytics_excel(
    request: Request,
    source_id: Optional[str] = Query(default=None, max_length=64),
    preset: str = Query(default="latest", max_length=24),
    qc_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    start_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    end_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    cohort_mode: str = Query(default="formal", max_length=16),
    department: Optional[str] = Query(default=None, max_length=128),
    doctor: Optional[str] = Query(default=None, max_length=128),
    rule_id: Optional[str] = Query(default=None, max_length=64),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    resolved_source = _resolve_running_source_id(request, source_id)
    resolved_cohort = _validate_cohort_mode(cohort_mode)
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=False
    )
    eff_dept, eff_doctor = _enforce_analytics_query_scope(
        case_scope=case_scope, department=department, doctor=doctor
    )
    inst_filter = None if actor.get("is_global_institute") else (actor.get("institute_id") or None)
    service = _analytics_service(request)
    scope_filter = _build_scope_filter(actor, case_scope)

    def _build_export_stream():
        dashboard = service.build_analytics_dashboard(
            source_id=resolved_source,
            institute_id=inst_filter,
            scope_filter=scope_filter,
            restricted_viewer=restricted_viewer,
            preset=preset,
            qc_date=qc_date,
            start_date=start_date,
            end_date=end_date,
            cohort_mode=resolved_cohort,
            department=eff_dept,
            doctor=eff_doctor,
            rule_id=rule_id,
        )
        common_kwargs = dict(
            source_id=resolved_source,
            institute_id=inst_filter,
            scope_filter=scope_filter,
            restricted_viewer=restricted_viewer,
            preset=preset,
            qc_date=qc_date,
            start_date=start_date,
            end_date=end_date,
            cohort_mode=resolved_cohort,
            department=eff_dept,
            doctor=eff_doctor,
            rule_id=rule_id,
            page=1,
            page_size=5000,
        )
        new_res = service.build_drilldown_details(issue_state="new", **common_kwargs)
        pers_res = service.build_drilldown_details(issue_state="persisting", **common_kwargs)
        rect_res = service.build_drilldown_details(issue_state="rectified", **common_kwargs)
        unver_res = service.build_drilldown_details(issue_state="unverifiable", **common_kwargs)

        stream = render_running_qc_analytics_workbook(
            dashboard=dashboard,
            new_issues=new_res["all_items"],
            persisting_issues=pers_res["all_items"],
            rectified_issues=rect_res["all_items"],
            unverifiable_issues=unver_res["all_items"],
            abnormal_cases=new_res["abnormal_cases"],
            restricted_viewer=restricted_viewer,
        )
        scope = dashboard["scope"]
        tag = "试评隔离" if scope["cohort_mode"] == "trial" else "正式统计"
        date_span = (
            scope["anchor_date"]
            if scope["start_date"] == scope["end_date"]
            else f"{scope['start_date']}_{scope['end_date']}"
        )
        filename = f"运行病历质控每日报表-{tag}-{date_span}.xlsx"
        return stream, filename

    stream, filename = await run_in_threadpool(_build_export_stream)
    encoded_name = quote(filename)
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename=\"running-qc-report.xlsx\"; filename*=UTF-8''{encoded_name}",
            "Cache-Control": "no-store",
        },
    )


@router.get("/tasks")
async def list_running_qc_tasks(
    request: Request,
    source_id: Optional[str] = Query(default=None, max_length=64),
    start_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    end_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    trigger_mode: Optional[str] = Query(default=None, max_length=16),
    task_status: Optional[str] = Query(default=None, max_length=24),
    limit: int = Query(default=100, ge=1, le=200),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    resolved_source = _resolve_running_source_id(request, source_id)
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=False
    )
    inst_filter = None if actor.get("is_global_institute") else (actor.get("institute_id") or None)
    service = _analytics_service(request)

    data = await run_in_threadpool(
        service.list_task_records,
        source_id=resolved_source,
        institute_id=inst_filter,
        scope_filter=_build_scope_filter(actor, case_scope),
        restricted_viewer=restricted_viewer,
        is_scoped_actor=(case_scope is not None),
        start_date=start_date,
        end_date=end_date,
        trigger_mode=trigger_mode,
        task_status=task_status,
        limit=limit,
    )
    schedule = await run_in_threadpool(
        _resolve_schedule_summary,
        request,
        institute_id=inst_filter,
        actor_id=actor.get("actor_id"),
        can_edit=False,
        readonly_reason=None,
    )
    return success_response(
        data={
            **data,
            "schedule": schedule,
        },
        message="获取运行病历质控任务记录成功",
        trace_id=get_trace_id(request),
    )
