"""SQL-indexed QC analytics, LLM daily stats, and canonical dictionary endpoints (P2).

Reads directly from normalized indexed tables (``qc.qc_evaluation_items``,
``sys.llm_call_daily_stats``, ``sys.sys_departments``, ``sys.sys_roles``)
without deserializing multi-megabyte JSON blobs from ``custom_qc_batch_jobs``.

Security invariants (hardened per Codex adversarial review):
- Job endpoints enforce exact owner-or-super-admin contract matching
  ``/api/v1/qc/sichuan/workspace/batch-jobs/{job_id}`` and return uniform 404 for
  unauthorized or nonexistent jobs (no existence enumeration or ``root_job_id`` leak).
- Non-global roles without a bound ``institute_id`` fail closed with 403.
- ``/items`` projects strict allowlisted fields using HMAC ``record_ref`` in place of
  raw three-coordinate identifiers and never exposes raw ``facts_json``.
- Restricted demo accounts are strictly trimmed to ``non_compliant`` confirmed results.
- ``/llm-daily-stats`` requires ``require_global_system_admin`` (matching
  ``llm_observability_read.py``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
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
    require_global_system_admin,
    require_roles,
)
from ..core.settings import get_settings
from ..database import connection as db_conn
from ..services.defect_rectification_service import RectificationError
from ..services.luxian_0609.customer_renderer import (
    SEVEN_STATE_ORDER,
    project_seven_state_status,
)
from ..services.qc_workspace.evaluation_items_store import (
    is_evaluation_items_table_ready,
    query_department_defect_summary,
    query_evaluation_items_page,
    query_job_rule_breakdown,
)
from ..services.qc_workspace.failed_rule_retry import FAILED_RULE_RETRY_FILTER_KEY
from ..services.qc_workspace.result_role_projection import (
    is_restricted_demo_account,
    is_restricted_result_viewer,
)
from ..services.report_institute_scope import authorized_report_institute
from ..services.sys_governance import (
    normalize_department_name,
    query_llm_daily_stats,
    query_sys_departments,
    query_sys_roles,
)

router = APIRouter(prefix="/api/v1/qc/analytics", tags=["qc-analytics"])
logger = logging.getLogger(__name__)

_SUPER_ADMIN_ROLES = {"sync_admin", "super_admin"}
_DEMO_FULL_RESULT_ROLES = {"sync_admin", "super_admin", "developer"}


def _session_factory():
    factory = getattr(db_conn, "SessionLocal", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="分析数据库会话不可用",
        )
    return factory


def _is_restricted_demo_account(current_user: Optional[Dict[str, Any]]) -> bool:
    return is_restricted_result_viewer(current_user)


def _resolve_strict_institute_scope(current_user: Dict[str, Any]) -> Optional[str]:
    """Return ``None`` only for global system admins; non-global accounts fail closed."""
    roles = set(effective_roles(current_user.get("roles")))
    actor_id = str(current_user.get("id") or current_user.get("user_id") or "").strip()
    actor_inst = str(current_user.get("institute_id") or "").strip()
    if is_global_system_admin_principal(roles, actor_inst):
        return None
    if actor_inst:
        return actor_inst
    try:
        resolved = authorized_report_institute(actor_id)
    except RectificationError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="账号未绑定机构范围，无权访问全院区分析数据",
        ) from None
    resolved_str = str(resolved or "").strip()
    if not resolved_str:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="账号未绑定机构范围，无权访问全院区分析数据",
        )
    return resolved_str


def _hmac_record_ref(item: Dict[str, Any]) -> str:
    secret = str(get_settings().JWT_SECRET or "medqc-record-ref").encode("utf-8")
    raw_key = "\x1f".join(
        (
            str(item.get("institute_id") or ""),
            str(item.get("patient_id") or ""),
            str(item.get("visit_id") or ""),
        )
    ).encode("utf-8")
    return hmac.new(secret, raw_key, hashlib.sha256).hexdigest()[:24]


def _project_safe_evaluation_item(
    item: Dict[str, Any], *, restricted: bool = False
) -> Dict[str, Any]:
    """Strict allowlist projection: replaces 3-coordinates with HMAC record_ref and omits facts_json."""
    evaluated_at = item.get("evaluated_at")
    facts_raw = item.get("facts_json")
    if isinstance(facts_raw, str):
        try:
            facts_raw = json.loads(facts_raw)
        except Exception:
            facts_raw = None
    if restricted:
        seven = {
            "business_status_code": "S02",
            "business_status": "non_compliant",
            "business_status_label": "不合规",
            "business_reason_summary": "不合规",
            "business_dimension": "clinical",
            "data_gap_subcode": None,
        }
    else:
        seven = project_seven_state_status(
            {
                "rule_id": str(item.get("rule_id") or ""),
                "status": str(item.get("status") or ""),
                "reason_code": str(item.get("reason_code") or ""),
                "customer_display_facts": facts_raw if isinstance(facts_raw, dict) else None,
            }
        )
    return {
        "id": str(item.get("id") or ""),
        "job_id": str(item.get("job_id") or ""),
        "record_ref": _hmac_record_ref(item),
        "department": str(item.get("department") or ""),
        "scene": str(item.get("scene") or ""),
        "rule_set_key": str(item.get("rule_set_key") or ""),
        "rule_set_version": str(item.get("rule_set_version") or ""),
        "rule_id": str(item.get("rule_id") or ""),
        "rule_name": str(item.get("rule_name") or ""),
        "status": str(item.get("status") or ""),
        "reason_code": "" if restricted else str(item.get("reason_code") or ""),
        "defect_level": str(item.get("defect_level") or ""),
        "score_deduct": float(item.get("score_deduct") or 0.0),
        "executor_type": "" if restricted else str(item.get("executor_type") or ""),
        "tokens_total": 0 if restricted else int(item.get("tokens_total") or 0),
        "duration_seconds": 0.0 if restricted else float(item.get("duration_seconds") or 0.0),
        "evaluated_at": evaluated_at.isoformat() if isinstance(evaluated_at, datetime) else str(evaluated_at or ""),
        **seven,
    }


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
    """Enforce exact owner-or-super-admin contract; return uniform 404 when unauthorized.

    同时区分两类查询目标：
    - 独立补跑子尝试（携带 failed_rule_retry + retry_lineage）：按该次原轮 job_id 查询本轮交付明细；
    - 根任务 / 父任务：按根任务已核验合法派生链查询当前有效结果，失信补跑轮次不混入。
    """
    q_jobs = _resolve_batch_jobs_table_sql(session)
    if not q_jobs:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批量任务不存在")

    insp = sa.inspect(session.connection())
    table_name = "custom_qc_batch_jobs"
    schema_name = "qc" if q_jobs.startswith('"qc".') else ("public" if q_jobs.startswith('"public".') else None)
    available_cols = {c["name"] for c in insp.get_columns(table_name, schema=schema_name)}
    select_cols = ["id", "parent_job_id", "created_by", "status", "rule_code", "scene"]
    if "filters_json" in available_cols:
        select_cols.append("filters_json")
    if "job_kind" in available_cols:
        select_cols.append("job_kind")

    row = (
        session.execute(
            text(
                f"SELECT {', '.join(select_cols)} "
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
    is_super_admin = bool(roles & _SUPER_ADMIN_ROLES)
    actor_id = str(current_user.get("id") or current_user.get("user_id") or "").strip()
    owner_id = str(row.get("created_by") or "").strip()
    if not is_super_admin and (not actor_id or not owner_id or actor_id != owner_id):
        # Uniform 404 prevents job_id existence enumeration across users/institutes
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批量任务不存在")

    raw_filters = row.get("filters_json")
    try:
        filters = json.loads(raw_filters) if isinstance(raw_filters, str) and raw_filters.strip() else {}
    except Exception:
        filters = {}
    if not isinstance(filters, dict):
        filters = {}

    lineage = filters.get("retry_lineage") if isinstance(filters.get("retry_lineage"), dict) else {}
    lineage_root_id = str(lineage.get("root_job_id") or "").strip()
    is_retry_child = bool(
        filters.get(FAILED_RULE_RETRY_FILTER_KEY)
        and lineage_root_id
        and lineage_root_id != str(row.get("id") or "").strip()
    )

    job_payload = {k: v for k, v in dict(row).items() if k != "filters_json"}
    root_job_id = lineage_root_id if is_retry_child else str(row.get("parent_job_id") or row.get("id") or "").strip()
    query_mode = "attempt" if is_retry_child else "root"
    attempt_job_id: Optional[str] = str(row.get("id") or "").strip() if is_retry_child else None
    allowed_job_ids: Optional[tuple[str, ...]] = None

    if is_retry_child:
        # 核实派生根任务存在且归属同一创建者（超级管理员除外），防止伪造派生链越权读取。
        root_owner_row = (
            session.execute(
                text(f"SELECT id, created_by FROM {q_jobs} WHERE id = :root_id LIMIT 1"),
                {"root_id": lineage_root_id},
            )
            .mappings()
            .one_or_none()
        )
        if root_owner_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批量任务不存在")
        root_owner = str(root_owner_row.get("created_by") or "").strip()
        if not is_super_admin and root_owner != actor_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批量任务不存在")
    elif str(job_payload.get("status") or "").strip().lower() == "failed" and not job_payload.get("parent_job_id"):
        try:
            from ..services.custom_qc_workspace_service import CustomQCWorkspaceService
            eff_status, verified_lineage = CustomQCWorkspaceService(
                readonly=True
            ).resolve_effective_batch_job_lineage(session, root_job_id)
            if eff_status:
                job_payload["status"] = eff_status
            allowed_job_ids = verified_lineage or (root_job_id,)
        except Exception:
            # 派生链核验异常时必须失败闭合，仅限定根尝试本身，绝不放宽为 None。
            logger.warning(
                "分析接口解析失败根任务派生链异常，失败闭合仅保留根尝试: root_job_id=%s",
                root_job_id,
                exc_info=True,
            )
            allowed_job_ids = (root_job_id,)

    institute_filter = None if is_super_admin else _resolve_strict_institute_scope(current_user)
    return {
        "job": job_payload,
        "root_job_id": root_job_id,
        "query_mode": query_mode,
        "attempt_job_id": attempt_job_id,
        "allowed_job_ids": allowed_job_ids,
        "institute_filter": institute_filter,
    }


@router.get("/jobs/{job_id}/rule-breakdown")
async def get_job_rule_breakdown(
    request: Request,
    job_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Per-rule defect & token breakdown for a batch job via SQL index scan."""
    restricted_viewer = is_restricted_result_viewer(current_user)

    def _run():
        with _session_factory()() as session:
            authz = _authorize_batch_job_access(
                session, job_id=job_id, current_user=current_user
            )
            if not is_evaluation_items_table_ready(session):
                return {
                    "job_id": job_id,
                    "source": "unmigrated",
                    "total_rules": 0,
                    "total_items": 0,
                    "total_defects": 0,
                    "seven_state_counts": {code: 0 for code in SEVEN_STATE_ORDER},
                    "rules": [],
                }
            rules = query_job_rule_breakdown(
                session,
                root_job_id=None if authz["query_mode"] == "attempt" else authz["root_job_id"],
                job_id=authz["attempt_job_id"],
                allowed_job_ids=authz["allowed_job_ids"],
                institute_id=authz["institute_filter"],
            )
            if restricted_viewer:
                trimmed = []
                for r in rules:
                    nc = int(r["non_compliant"] or 0)
                    if nc <= 0:
                        continue
                    trimmed.append(
                        {
                            "rule_id": r["rule_id"],
                            "rule_name": r["rule_name"],
                            "total_count": nc,
                            "compliant": 0,
                            "non_compliant": nc,
                            "uncertain": 0,
                            "not_applicable": 0,
                            "data_gap": 0,
                            "technical_error": 0,
                            "not_executed": 0,
                            "tokens_total": 0,
                            "defect_rate": None,
                            "seven_state_counts": {"S02": nc},
                        }
                    )
                rules = trimmed
            total_seven_state_counts = (
                {"S02": sum(r["non_compliant"] for r in rules)}
                if restricted_viewer
                else {
                    code: sum(
                        int((r.get("seven_state_counts") or {}).get(code) or 0)
                        for r in rules
                    )
                    for code in SEVEN_STATE_ORDER
                }
            )
            return {
                "job_id": job_id,
                "source": "qc_evaluation_items",
                "total_rules": len(rules),
                "total_items": sum(r["total_count"] for r in rules),
                "total_defects": sum(r["non_compliant"] for r in rules),
                "seven_state_counts": total_seven_state_counts,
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
    """Filtered, paginated SQL query over customer-safe evaluation item projections."""
    restricted_viewer = is_restricted_result_viewer(current_user)
    effective_status = "non_compliant" if restricted_viewer else item_status
    effective_reason_code = None if restricted_viewer else reason_code

    def _run():
        with _session_factory()() as session:
            authz = _authorize_batch_job_access(
                session, job_id=job_id, current_user=current_user
            )
            if not is_evaluation_items_table_ready(session):
                return {
                    "job_id": job_id,
                    "total": 0,
                    "page": page,
                    "page_size": page_size,
                    "items": [],
                }
            norm_dept = normalize_department_name(department) if department else None
            result = query_evaluation_items_page(
                session,
                root_job_id=None if authz["query_mode"] == "attempt" else authz["root_job_id"],
                job_id=authz["attempt_job_id"],
                allowed_job_ids=authz["allowed_job_ids"],
                institute_id=authz["institute_filter"],
                department=norm_dept,
                rule_id=rule_id,
                status=effective_status,
                reason_code=effective_reason_code,
                page=page,
                page_size=page_size,
            )
            return {
                "job_id": job_id,
                "total": result["total"],
                "page": result["page"],
                "page_size": result["page_size"],
                "items": [
                    _project_safe_evaluation_item(row, restricted=restricted_viewer)
                    for row in result["items"]
                ],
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
    scene: str = Query(default="final", pattern="^(final|running)$"),
    days: Optional[int] = Query(default=None, ge=1, le=3650),
    current_user: Dict[str, Any] = Depends(
        require_roles("admin", "qc_manager", "qc_staff")
    ),
):
    """Department-level defect counts & rates aggregated directly via SQL GROUP BY."""
    demo_restricted = _is_restricted_demo_account(current_user)
    req_inst = str(institute_id or "").strip()
    req_dept = normalize_department_name(department) if department else ""
    bound_inst = _resolve_strict_institute_scope(current_user)

    if bound_inst is None:
        effective_inst = req_inst or None
    else:
        if req_inst and req_inst != bound_inst:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="无权跨院区查询科室质控统计",
            )
        effective_inst = bound_inst
    effective_dept = req_dept or None

    since_dt = (
        datetime.now(timezone.utc) - timedelta(days=int(days))
        if days is not None
        else None
    )

    def _run():
        with _session_factory()() as session:
            if not is_evaluation_items_table_ready(session):
                return {"groups": [], "total_groups": 0, "source": "unmigrated", "scene": scene}
            groups = query_department_defect_summary(
                session,
                institute_id=effective_inst,
                department=effective_dept,
                rule_set_key=rule_set_key,
                scene=scene,
                since=since_dt,
            )
            if demo_restricted:
                groups = [
                    {
                        **g,
                        "data_gap_items": 0,
                        "seven_state_counts": {"S02": int(g.get("defect_items") or 0)},
                    }
                    for g in groups
                ]
            return {
                "source": "qc_evaluation_items",
                "scene": scene,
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
    current_user: Dict[str, Any] = Depends(require_global_system_admin),
):
    """Daily LLM token, latency, and error-rate trends (global system admins only)."""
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
