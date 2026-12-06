"""SQL-indexed QC analytics, LLM daily stats, and canonical dictionary endpoints (P2).

Reads directly from normalized indexed tables (``qc.qc_evaluation_items``,
``sys.llm_call_daily_stats``, ``sys.sys_departments``, ``sys.sys_roles``)
without deserializing multi-megabyte JSON blobs from ``custom_qc_batch_jobs``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
import sqlalchemy as sa
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from ..core.response import get_trace_id, success_response
from ..core.roles import effective_roles
from ..core.security import (
    get_current_user,
    is_global_system_admin_principal,
    require_roles,
)
from ..database import connection as db_conn
from ..services.qc_workspace.evaluation_items_store import (
    is_evaluation_items_table_ready,
    query_department_defect_summary,
    query_evaluation_items_page,
    query_job_rule_breakdown,
)
from ..services.sys_governance import (
    normalize_department_name,
    query_llm_daily_stats,
    query_sys_departments,
    query_sys_roles,
)

router = APIRouter(prefix="/api/v1/qc/analytics", tags=["qc-analytics"])


def _session_factory():
    factory = getattr(db_conn, "SessionLocal", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="分析数据库会话不可用",
        )
    return factory


def _resolve_batch_jobs_table_sql(session: Any) -> Optional[str]:
    conn = session.connection()
    dialect = getattr(getattr(conn, "dialect", None), "name", "")
    insp = sa.inspect(conn)
    if dialect == "postgresql":
        if insp.has_table("custom_qc_batch_jobs", schema="qc"):
            return '"qc"."custom_qc_batch_jobs"'
        if insp.has_table("custom_qc_batch_jobs", schema="public"):
            return '"public"."custom_qc_batch_jobs"'
        return None
    if insp.has_table("custom_qc_batch_jobs"):
        return '"custom_qc_batch_jobs"'
    return None


def _authorize_batch_job_access(
    session: Any, *, job_id: str, current_user: Dict[str, Any]
) -> Dict[str, Any]:
    """Verify job exists and enforce ownership / institute-scoped QC access."""
    q_jobs = _resolve_batch_jobs_table_sql(session)
    if not q_jobs:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批量任务不存在")

    row = (
        session.execute(
            text(
                f"SELECT id, parent_job_id, created_by, status, rule_code, scene "
                f"FROM {q_jobs} WHERE id = :job_id LIMIT 1"
            ),
            {"job_id": str(job_id).strip()},
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批量任务不存在")

    roles = set(effective_roles(current_user.get("roles")))
    actor_id = str(current_user.get("id") or current_user.get("user_id") or "").strip()
    actor_inst = str(current_user.get("institute_id") or "").strip()
    owner_id = str(row.get("created_by") or "").strip()
    root_job_id = str(row.get("parent_job_id") or row.get("id") or "").strip()

    if is_global_system_admin_principal(roles, actor_inst):
        return {"job": dict(row), "root_job_id": root_job_id, "institute_filter": None}

    if actor_id and owner_id and actor_id == owner_id:
        return {"job": dict(row), "root_job_id": root_job_id, "institute_filter": actor_inst or None}

    if roles & {"admin", "qc_manager", "qc_staff"}:
        # Hospital-wide QC roles may inspect jobs within their bound institute
        return {"job": dict(row), "root_job_id": root_job_id, "institute_filter": actor_inst or None}

    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权查看该批量任务的明细统计")


@router.get("/jobs/{job_id}/rule-breakdown")
async def get_job_rule_breakdown(
    request: Request,
    job_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Per-rule defect & token breakdown for a batch job via SQL index scan."""

    def _run():
        with _session_factory()() as session:
            authz = _authorize_batch_job_access(
                session, job_id=job_id, current_user=current_user
            )
            if not is_evaluation_items_table_ready(session):
                return {
                    "job_id": job_id,
                    "root_job_id": authz["root_job_id"],
                    "source": "unmigrated",
                    "rules": [],
                }
            rules = query_job_rule_breakdown(
                session,
                root_job_id=authz["root_job_id"],
                institute_id=authz["institute_filter"],
            )
            return {
                "job_id": job_id,
                "root_job_id": authz["root_job_id"],
                "source": "qc_evaluation_items",
                "total_rules": len(rules),
                "total_items": sum(r["total_count"] for r in rules),
                "total_defects": sum(r["non_compliant"] for r in rules),
                "rules": rules,
            }

    data = await run_in_threadpool(_run)
    return success_response(
        data=data,
        message="获取任务规则统计成功",
        trace_id=get_trace_id(request),
    )


@router.get("/jobs/{job_id}/items")
async def get_job_evaluation_items(
    request: Request,
    job_id: str,
    department: Optional[str] = Query(default=None, max_length=128),
    rule_id: Optional[str] = Query(default=None, max_length=128),
    item_status: Optional[str] = Query(default=None, alias="status", max_length=32),
    reason_code: Optional[str] = Query(default=None, max_length=128),
    page: int = Query(default=1, ge=1, le=10000),
    page_size: int = Query(default=50, ge=1, le=200),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Filtered, paginated SQL query over normalized evaluation items for a job."""

    def _run():
        with _session_factory()() as session:
            authz = _authorize_batch_job_access(
                session, job_id=job_id, current_user=current_user
            )
            if not is_evaluation_items_table_ready(session):
                return {
                    "job_id": job_id,
                    "root_job_id": authz["root_job_id"],
                    "total": 0,
                    "page": page,
                    "page_size": page_size,
                    "items": [],
                }
            norm_dept = normalize_department_name(department) if department else None
            result = query_evaluation_items_page(
                session,
                root_job_id=authz["root_job_id"],
                institute_id=authz["institute_filter"],
                department=norm_dept,
                rule_id=rule_id,
                status=item_status,
                reason_code=reason_code,
                page=page,
                page_size=page_size,
            )
            return {
                "job_id": job_id,
                "root_job_id": authz["root_job_id"],
                **result,
            }

    data = await run_in_threadpool(_run)
    return success_response(
        data=data,
        message="获取任务明细分页成功",
        trace_id=get_trace_id(request),
    )


@router.get("/departments/defect-summary")
async def get_department_defect_summary(
    request: Request,
    institute_id: Optional[str] = Query(default=None, max_length=128),
    department: Optional[str] = Query(default=None, max_length=128),
    rule_set_key: Optional[str] = Query(default=None, max_length=128),
    days: Optional[int] = Query(default=None, ge=1, le=3650),
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "qc_staff")
    ),
):
    """Department-level defect counts & rates aggregated directly via SQL GROUP BY."""
    roles = set(effective_roles(current_user.get("roles")))
    actor_inst = str(current_user.get("institute_id") or "").strip()
    actor_dept = normalize_department_name(current_user.get("department"))
    req_inst = str(institute_id or "").strip()
    req_dept = normalize_department_name(department) if department else ""

    if is_global_system_admin_principal(roles, actor_inst):
        effective_inst = req_inst or None
        effective_dept = req_dept or None
    else:
        if req_inst and actor_inst and req_inst != actor_inst:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="无权跨院区查询科室质控统计",
            )
        effective_inst = actor_inst or req_inst or None
        is_hospital_qc = bool(roles & {"admin", "qc_manager", "qc_staff"})
        if is_hospital_qc:
            effective_dept = req_dept or None
        else:
            if req_dept and actor_dept and req_dept != actor_dept:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="科室级角色仅可查询本科室质控统计",
                )
            effective_dept = actor_dept or req_dept or None

    since_dt = (
        datetime.now(timezone.utc) - timedelta(days=int(days))
        if days is not None
        else None
    )

    def _run():
        with _session_factory()() as session:
            if not is_evaluation_items_table_ready(session):
                return {"groups": [], "total_groups": 0, "source": "unmigrated"}
            groups = query_department_defect_summary(
                session,
                institute_id=effective_inst,
                department=effective_dept,
                rule_set_key=rule_set_key,
                since=since_dt,
            )
            return {
                "source": "qc_evaluation_items",
                "institute_id": effective_inst,
                "department": effective_dept,
                "rule_set_key": rule_set_key,
                "days": days,
                "total_groups": len(groups),
                "groups": groups,
            }

    data = await run_in_threadpool(_run)
    return success_response(
        data=data,
        message="获取科室质控缺陷汇总成功",
        trace_id=get_trace_id(request),
    )


@router.get("/llm-daily-stats")
async def get_llm_daily_stats(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    provider_code: Optional[str] = Query(default=None, max_length=64),
    model: Optional[str] = Query(default=None, max_length=128),
    business_scene: Optional[str] = Query(default=None, max_length=64),
    current_user: Dict[str, Any] = Depends(require_roles("admin", "qc_manager")),
):
    """Daily LLM token, latency, and error-rate trends from ``sys.llm_call_daily_stats``."""
    _ = current_user

    def _run():
        with _session_factory()() as session:
            return query_llm_daily_stats(
                session,
                days=days,
                provider_code=provider_code,
                model=model,
                business_scene=business_scene,
            )

    data = await run_in_threadpool(_run)
    return success_response(
        data=data,
        message="获取模型调用日汇总成功",
        trace_id=get_trace_id(request),
    )


@router.get("/dictionaries/departments")
async def list_canonical_departments(
    request: Request,
    active_only: bool = Query(default=True),
    current_user: Dict[str, Any] = Depends(require_roles("admin", "qc_manager", "qc_staff")),
):
    """Canonical clinical department dictionary backed by ``sys.sys_departments``."""
    _ = current_user

    def _run():
        with _session_factory()() as session:
            items = query_sys_departments(session, active_only=active_only)
            return {"total": len(items), "items": items}

    data = await run_in_threadpool(_run)
    return success_response(
        data=data,
        message="获取规范科室字典成功",
        trace_id=get_trace_id(request),
    )


@router.get("/dictionaries/roles")
async def list_canonical_roles(
    request: Request,
    active_only: bool = Query(default=True),
    current_user: Dict[str, Any] = Depends(require_roles("admin", "qc_manager", "qc_staff")),
):
    """Canonical RBAC role dictionary backed by ``sys.sys_roles``."""
    _ = current_user

    def _run():
        with _session_factory()() as session:
            items = query_sys_roles(session, active_only=active_only)
            return {"total": len(items), "items": items}

    data = await run_in_threadpool(_run)
    return success_response(
        data=data,
        message="获取规范角色字典成功",
        trace_id=get_trace_id(request),
    )
