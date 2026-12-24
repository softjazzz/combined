"""
数据同步 API 路由（V4）

统一归口：
- /api/v1/sync/config/pg
- /api/v1/sync/status
- /api/v1/sync/statistics
- /api/v1/sync/test-connection/*
- /api/v1/sync/preflight
- /api/v1/sync/trigger
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import OperationalError as SAOperationalError
from starlette.concurrency import run_in_threadpool

try:
    from psycopg2 import OperationalError as PGOperationalError
except Exception:  # pragma: no cover - 防御性兜底
    PGOperationalError = tuple()  # type: ignore[assignment]

from ..core.audit import audit_event
from ..core.http import validate_db_target_host
from ..core.security import (
    get_current_user,
    is_global_system_admin_principal,
    verify_global_system_admin,
)
from ..services.product_activation import require_product_activation
from ..core.rate_limit import enforce_rate_limit
from ..core.response import success_response, get_trace_id

logger = logging.getLogger(__name__)
_AUTO_QC_ENQUEUE_FAILED_WARNING = "资料同步已完成，但质控任务未创建；可重试创建质控任务"
_AUTO_QC_WORKFLOW_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,95}$")
_AUTO_QC_FINAL_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONN_URI_PATTERN = re.compile(
    r"(?:postgres(?:ql)?(?:\+\w+)?|mysql(?:\+\w+)?|sqlite)://\S+",
    re.IGNORECASE,
)
_SENSITIVE_CONN_KEYS = frozenset({"url", "display_url", "connection_url", "dsn", "traceback", "stack"})


def _sanitize_error_message(raw: object, default: str = "同步服务处理失败，请稍后重试") -> str:
    text = str(raw or "").strip()
    if not text:
        return default
    lowered = text.lower()
    if (
        "traceback (most recent call last)" in lowered
        or "file \"" in lowered
        or "\n" in text
        or _CONN_URI_PATTERN.search(text)
        or "psycopg2" in lowered
        or "sqlalchemy" in lowered
    ):
        return default
    return text


def _sanitize_connection_result(raw: object, *, source_label: str = "数据库") -> dict:
    """脱敏连接测试结果：不回传 display_url/url 连接串与底层异常堆栈。"""
    if not isinstance(raw, dict):
        return {"connected": False, "error": f"{source_label}连接失败，请检查配置或网络连通性"}
    connected = bool(raw.get("connected"))
    sanitized = {k: v for k, v in raw.items() if k not in _SENSITIVE_CONN_KEYS}
    sanitized["connected"] = connected
    if connected:
        sanitized["error"] = ""
    else:
        raw_err = str(raw.get("error") or "").strip()
        if raw_err == "REMOTE_DB_URL 未配置":
            sanitized["error"] = "远端数据库连接未配置"
        else:
            sanitized["error"] = f"{source_label}连接失败，请检查配置或网络连通性"
    return sanitized

def require_legacy_sync_available():
    from ..services.clinical_source_policy import fixed_cdm
    if fixed_cdm():
        raise HTTPException(409,"legacy_sync_disabled_in_fixed_cdm")


router = APIRouter(prefix="/api/v1/sync", tags=["data-sync"], dependencies=[Depends(require_legacy_sync_available)])


def _ok(request: Request, data: dict | list | str | int | float | bool | None, message: str | None = None):
    return success_response(data=data, message=message, trace_id=get_trace_id(request))


def _err(request: Request, error: str, code: str, data: dict | None = None):
    payload = {
        "success": False,
        "error": error,
        "code": code,
        "trace_id": get_trace_id(request),
    }
    if data is not None:
        payload["data"] = data
    return payload


def _public_sync_result(result: dict[str, object]) -> dict[str, object]:
    """剥离仅供服务端补建质控任务使用的病例三坐标，并脱敏连接串/堆栈字段。"""

    payload = {k: v for k, v in dict(result).items() if k not in _SENSITIVE_CONN_KEYS}
    payload.pop("_internal_synced_case_refs", None)
    if payload.get("error"):
        payload["error"] = _sanitize_error_message(payload.get("error"), default="同步执行失败，请稍后重试")
    auto_qc = payload.get("auto_qc")
    if isinstance(auto_qc, dict):
        payload["auto_qc"] = {
            key: value for key, value in auto_qc.items() if key != "claimed_at"
        }
    return payload


async def _enqueue_qc_after_sync(
    *,
    request: Request,
    current_user: dict,
    record_refs: list[dict[str, str]],
    qc_scope: Literal["running", "final"],
    explicit_request: bool = False,
) -> dict[str, object]:
    """仅使用本次同步确认可见的三坐标病例创建正式质控任务。"""

    if not record_refs:
        return {
            "status": "not_applicable",
            "scene": qc_scope,
            "reason_code": "no_deliverable_records",
            "eligible_records": 0,
            "queued_records": 0,
            "job_id": "",
        }
    from . import qc_sichuan

    if qc_scope == "final" and not explicit_request:
        workspace = qc_sichuan._sichuan_workspace_service()
        eligible_refs = await asyncio.to_thread(
            workspace.find_terminal_reevaluation_candidates,
            record_refs=record_refs,
        )
        if not eligible_refs:
            return {
                "status": "not_needed",
                "scene": qc_scope,
                "eligible_records": 0,
                "queued_records": 0,
                "job_id": "",
            }
        eligible_record_refs = [ref.as_dict() for ref in eligible_refs]
        date_field = "discharge"
    else:
        eligible_record_refs = record_refs
        date_field = "discharge" if qc_scope == "final" else "admission"

    response = await qc_sichuan.create_workspace_batch_job(
        request=request,
        payload=qc_sichuan.SichuanWorkspaceBatchJobCreateRequest(
            rule_set_key=qc_sichuan.LUXIAN_0609_RULE_SET_KEY,
            scope=qc_scope,
            date_field=date_field,
            record_refs=eligible_record_refs,
            run_mode="parallel",
        ),
        qc_service=await qc_sichuan.get_qc_service(),
        current_user=current_user,
    )
    if not isinstance(response, dict) or response.get("success") is not True:
        raise RuntimeError("质控任务创建失败")
    data = response.get("data") if isinstance(response, dict) else None
    job_data = data if isinstance(data, dict) else {}
    job_id = str(job_data.get("id") or "").strip()
    if not job_id:
        raise RuntimeError("质控任务创建未返回任务标识")
    reused = bool(job_data.get("idempotency_reused"))
    return {
        "status": "reused" if reused else "queued",
        "scene": qc_scope,
        "eligible_records": len(eligible_record_refs),
        "queued_records": len(eligible_record_refs),
        "job_id": job_id,
    }


async def _enqueue_terminal_reevaluation_after_sync(
    *,
    request: Request,
    current_user: dict,
    record_refs: list[dict[str, str]],
) -> dict[str, object]:
    """保留既有终末复评摘要形状，正式创建逻辑由统一入口负责。"""

    summary = await _enqueue_qc_after_sync(
        request=request,
        current_user=current_user,
        record_refs=record_refs,
        qc_scope="final",
        explicit_request=False,
    )
    return {
        "status": str(summary["status"]),
        "eligible_records": int(summary["eligible_records"]),
        "queued_records": int(summary["queued_records"]),
        "job_id": str(summary["job_id"]),
    }


def _extract_roles(current_user: dict) -> set[str]:
    roles = current_user.get("roles")
    if isinstance(roles, list):
        return {str(role) for role in roles}
    role = current_user.get("role")
    if role:
        return {str(role)}
    return set()


def require_sync_read_access(current_user: dict = Depends(get_current_user)) -> dict:
    roles = _extract_roles(current_user)
    if not roles.intersection({"admin", "qc_manager", "sync_admin", "super_admin"}):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="数据同步读取权限不足（仅 admin / qc_manager / sync_admin / super_admin 可访问）",
        )
    return current_user


def require_sync_write_access(current_user: dict = Depends(get_current_user)) -> dict:
    from ..core.demo_policy import reject_demo_production_mutation

    reject_demo_production_mutation(current_user, "演示账号禁止修改生产数据同步配置")
    return verify_global_system_admin(current_user)


def require_sync_trigger_access(current_user: dict = Depends(get_current_user)) -> dict:
    from ..core.demo_policy import reject_demo_production_mutation

    reject_demo_production_mutation(current_user, "演示账号禁止触发正式生产数据同步")
    roles = _extract_roles(current_user)
    if not roles.intersection({"admin", "qc_manager", "sync_admin", "super_admin"}):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="数据同步操作权限不足（仅 admin / qc_manager / sync_admin / super_admin 可操作）",
        )
    return current_user


def _is_auto_qc_scene_supported(scene: Optional[str]) -> bool:
    return str(scene or "").strip().lower() in {"running", "final"}


def _assert_auto_qc_scene(req: TriggerRequest) -> None:
    """自动质控仅有运行、终末两种已定义的任务范围。"""

    if req.auto_qc_after_sync and not _is_auto_qc_scene_supported(req.scene):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="自动质控仅支持运行病历或终末病历场景",
        )


def _resolve_auto_qc_workflow_token(req: TriggerRequest) -> str:
    """自动流程的点击标识：同一标识仅用于当前点击的重试。"""

    if not req.auto_qc_after_sync:
        return ""
    workflow_token = str(req.auto_qc_workflow_token or "").strip()
    if not _AUTO_QC_WORKFLOW_TOKEN_PATTERN.fullmatch(workflow_token):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="一键同步并质控需要有效的流程标识（8-96 位字母、数字、点、下划线或连字符）",
        )
    return workflow_token


def _assert_qc_manager_one_click_request(req: TriggerRequest, current_user: dict) -> None:
    """限制质控科及非全局管理员仅能执行预设的一键同步并质控，不赋予全局同步配置权限。"""

    roles = _extract_roles(current_user)
    if is_global_system_admin_principal(roles, current_user.get("institute_id")):
        verify_global_system_admin(current_user)
        return
    if not roles.intersection({"qc_manager", "admin"}):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="数据同步操作权限不足")
    if req.auto_qc_after_sync is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="质控科仅可使用同步并质控功能",
        )
    if not _is_auto_qc_scene_supported(req.scene):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="质控科仅可同步运行病历或终末病历",
        )
    if req.tables is not None or req.table_groups is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="质控科不可自定义同步表或同步分组",
        )
    if req.sync_date is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="质控科不可自定义同步日期",
        )
    if req.policy_version is not None or req.preflight_fingerprint is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="质控科不可携带同步策略或预检标识",
        )
def _mask_pg_config(raw: dict) -> dict:
    data = dict(raw)
    password = str(data.get("remote_password") or "")
    data.pop("remote_password", None)
    data["remote_password_set"] = bool(password)
    data["remote_password_display"] = "***" if password else ""
    data["remote_password_ref"] = str(data.get("remote_password_ref") or "")
    data["remote_schema"] = str(data.get("remote_schema") or "public")
    raw_institute_id = str(data.get("default_institute_id") or "").strip()
    institute_configured = bool(raw_institute_id) and (
        raw_institute_id.upper() != "LOCAL-HOSPITAL"
    )
    data["default_institute_id"] = raw_institute_id if institute_configured else ""
    data["default_institute_configured"] = institute_configured
    data["sync_mode"] = str(data.get("sync_mode") or "table")
    return data


class TriggerRequest(BaseModel):
    source: Literal["pg"] = "pg"
    sync_date: Optional[str] = None
    tier: Literal["all"] = "all"
    tables: Optional[list[str]] = None
    scene: Optional[Literal["running", "final", "frontpage", "coding", "settlement", "both"]] = "both"
    date_window: Optional[dict[str, str]] = None
    target_departments: Optional[list[str]] = None
    policy_version: Optional[str] = Field(default=None, max_length=128)
    table_groups: Optional[list[str]] = None
    preflight_fingerprint: Optional[str] = Field(default=None, max_length=96)
    auto_qc_after_sync: bool = False
    auto_qc_workflow_token: Optional[str] = Field(default=None, max_length=96)


class PgConfigUpdate(BaseModel):
    remote_host: Optional[str] = Field(default=None, min_length=1, max_length=255)
    remote_port: Optional[int] = Field(default=None, ge=1, le=65535)
    remote_database: Optional[str] = Field(default=None, min_length=1, max_length=128)
    remote_username: Optional[str] = Field(default=None, min_length=1, max_length=128)
    remote_password_ref: Optional[str] = Field(default=None, max_length=128)
    remote_password: Optional[str] = Field(default=None, max_length=256)
    remote_schema: Optional[str] = Field(default=None, min_length=1, max_length=128)
    default_institute_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    sync_mode: Optional[Literal["table", "procedure"]] = None


class SyncPolicyScheduleUpdate(BaseModel):
    mode: Optional[Literal["interval", "cron"]] = "interval"
    minutes: Optional[int] = Field(default=None, ge=1, le=1440)


class SyncPolicyNightWindowUpdate(BaseModel):
    start: Optional[str] = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    end: Optional[str] = Field(default=None, pattern=r"^\d{2}:\d{2}$")


class SyncPolicyUpdate(BaseModel):
    scope: Optional[Literal["running", "final", "frontpage", "coding", "settlement", "both"]] = None
    target_departments: Optional[list[str]] = None
    start_date: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    schedule: Optional[SyncPolicyScheduleUpdate] = None
    night_window: Optional[SyncPolicyNightWindowUpdate] = None
    mirror_delay_base_minutes: Optional[int] = Field(default=None, ge=0, le=720)
    keep_policy_version: Optional[bool] = False


class PreflightRequest(BaseModel):
    source: Literal["pg"] = "pg"
    tier: Literal["all"] = "all"
    tables: Optional[list[str]] = None
    scene: Optional[Literal["running", "final", "frontpage", "coding", "settlement", "both"]] = "both"
    date_window: Optional[dict[str, str]] = None
    target_departments: Optional[list[str]] = None
    policy_version: Optional[str] = Field(default=None, max_length=128)
    table_groups: Optional[list[str]] = None


class PgSyncTableConfigItem(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    source_table: Optional[str] = Field(default=None, min_length=1, max_length=128)
    date_field: Optional[str] = Field(default=None, min_length=1, max_length=128)
    fallback_date_field: Optional[str] = Field(default=None, max_length=128)
    enabled: Optional[bool] = None


class PgSyncTablesUpdate(BaseModel):
    items: list[PgSyncTableConfigItem] = Field(default_factory=list)


class SyncTemplateApplyRequest(BaseModel):
    template_id: Literal["hospital_standard", "single_department_focus", "multi_department_joint", "night_low_impact"]
    departments: Optional[list[str]] = None


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _infer_trigger_status(source: str, result: dict) -> str:
    if source == "pg":
        explicit_status = str(result.get("status") or "").strip().lower()
        if explicit_status in {"success", "partial", "failed", "rejected"}:
            return explicit_status
        table_rows = result.get("tables")
        if isinstance(table_rows, list) and table_rows:
            has_success = any(str(item.get("status")) == "success" for item in table_rows if isinstance(item, dict))
            has_failed = any(str(item.get("status")) == "failed" for item in table_rows if isinstance(item, dict))
            if has_success and has_failed:
                return "partial"
        return "success" if bool(result.get("success")) else "failed"

    if not bool(result.get("success")):
        return "failed"
    tier_results = result.get("results")
    if isinstance(tier_results, dict):
        has_error = False
        has_synced = False
        for value in tier_results.values():
            if not isinstance(value, dict):
                continue
            if value.get("error"):
                has_error = True
            if int(value.get("synced") or 0) > 0:
                has_synced = True
        if has_error and has_synced:
            return "partial"
        if has_error and not has_synced:
            return "failed"
    return "success"


def _infer_total_records(source: str, result: dict) -> int:
    if source == "pg":
        return int(result.get("total_records") or 0)
    tier_results = result.get("results")
    if not isinstance(tier_results, dict):
        return 0
    total = 0
    for value in tier_results.values():
        if isinstance(value, dict):
            total += int(value.get("synced") or 0)
    return total


def _is_rejected_running(result: dict) -> bool:
    if not isinstance(result, dict):
        return False
    if bool(result.get("success")):
        return False
    message = str(result.get("error") or result.get("message") or "")
    return "同步正在进行中" in message


def _resolve_effective_sync_date(source: str, sync_date: Optional[str]) -> str:
    if sync_date:
        return sync_date
    if source == "pg":
        return (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    return datetime.now(timezone.utc).date().isoformat()


def _build_idempotency_key(
    *,
    source: str,
    tier: str,
    sync_date: str,
    operator: str,
    scene: str = "",
    date_window: Optional[dict[str, str]] = None,
    target_departments: Optional[list[str]] = None,
    tables: Optional[list[str]] = None,
    table_groups: Optional[list[str]] = None,
    policy_version: str = "",
    auto_qc_after_sync: bool = False,
    auto_qc_workflow_token: str = "",
) -> str:
    fingerprint_payload = {
        "source": source,
        "tier": tier,
        "sync_date": sync_date,
        "scene": scene,
        "date_window": date_window or {},
        "target_departments": sorted([str(item) for item in (target_departments or []) if str(item).strip()]),
        "tables": sorted([str(item) for item in (tables or []) if str(item).strip()]),
        "table_groups": sorted([str(item) for item in (table_groups or []) if str(item).strip()]),
        "policy_version": str(policy_version or ""),
        "operator": operator,
    }
    if auto_qc_after_sync:
        fingerprint_payload["auto_qc_after_sync"] = True
        fingerprint_payload["auto_qc_workflow_token"] = str(auto_qc_workflow_token or "")
    payload = json.dumps(fingerprint_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"{source}:{tier}:{sync_date}:{operator}:{digest}"


def _build_preflight_fingerprint(
    *,
    source: str,
    tier: str,
    scene: str = "",
    date_window: Optional[dict[str, str]] = None,
    target_departments: Optional[list[str]] = None,
    tables: Optional[list[str]] = None,
    table_groups: Optional[list[str]] = None,
    policy_version: str = "",
) -> str:
    fingerprint_payload = {
        "source": source,
        "tier": tier,
        "scene": scene,
        "date_window": date_window or {},
        "target_departments": sorted([str(item) for item in (target_departments or []) if str(item).strip()]),
        "tables": sorted([str(item) for item in (tables or []) if str(item).strip()]),
        "table_groups": sorted([str(item) for item in (table_groups or []) if str(item).strip()]),
        "policy_version": str(policy_version or ""),
    }
    payload = json.dumps(fingerprint_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resolve_selected_tables(
    tables: Optional[list[str]],
    table_groups: Optional[list[str]],
) -> tuple[Optional[list[str]], list[str]]:
    direct_tables = [str(item or "").strip() for item in (tables or []) if str(item or "").strip()]
    selected: list[str] = []
    seen: set[str] = set()

    for item in direct_tables:
        if item in seen:
            continue
        seen.add(item)
        selected.append(item)

    missing_groups: list[str] = []
    if table_groups:
        from ..services.etl_sync import expand_table_groups

        group_tables, missing_groups = expand_table_groups(table_groups)
        for item in group_tables:
            key = str(item or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            selected.append(key)

    return (selected or None), missing_groups


def _resolve_auto_qc_table_groups(req: TriggerRequest) -> Optional[list[str]]:
    """一键质控始终使用受控资料集，避免旧同步开关造成证据缺失。"""

    if not req.auto_qc_after_sync:
        return req.table_groups
    if req.tables is not None or req.table_groups is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="一键同步并质控使用固定的泸县0609资料集，不可自定义同步表或分组",
        )
    return ["luxian_0609_formal"]


def _normalize_date_window_payload(raw: Optional[dict[str, str]]) -> Optional[dict[str, str]]:
    if not isinstance(raw, dict):
        return None
    start = str(raw.get("start") or raw.get("start_date") or "").strip()
    end = str(raw.get("end") or raw.get("end_date") or "").strip()
    if not start and not end:
        return None
    return {
        "start": start or None,
        "end": end or None,
    }


def _assert_auto_qc_date_window(
    req: TriggerRequest,
    date_window: Optional[dict[str, str]],
) -> None:
    """冻结一键同步的场景范围，避免终末流程隐式回退到全局日期策略。"""

    if not req.auto_qc_after_sync:
        return
    scene = str(req.scene or "").strip().lower()
    if scene == "running":
        if req.date_window is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="一键同步运行病历不可设置日期范围",
            )
        return
    if scene != "final":
        return
    start_value = str(date_window.get("start") or "").strip() if isinstance(date_window, dict) else ""
    end_value = str(date_window.get("end") or "").strip() if isinstance(date_window, dict) else ""
    if not start_value or not end_value:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "一键同步终末病历需要明确日期范围："
                "date_window 必须同时包含非空 start_date 和 end_date（兼容 start/end）"
            ),
        )
    if not (
        _AUTO_QC_FINAL_DATE_PATTERN.fullmatch(start_value)
        and _AUTO_QC_FINAL_DATE_PATTERN.fullmatch(end_value)
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="一键同步终末病历日期范围必须使用有效 YYYY-MM-DD 日期",
        )
    try:
        start_date = date.fromisoformat(start_value)
        end_date = date.fromisoformat(end_value)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="一键同步终末病历日期范围必须使用有效 YYYY-MM-DD 日期",
        ) from None
    if start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="一键同步终末病历开始日期不得晚于结束日期",
        )
    if (end_date - start_date).days > 30:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="一键同步终末病历日期范围最多 31 个自然日",
        )


def _normalize_target_departments(values: Optional[list[str]]) -> Optional[list[str]]:
    if not values:
        return None
    cleaned = [str(item or "").strip() for item in values if str(item or "").strip()]
    if not cleaned:
        return None
    dedup = list(dict.fromkeys(cleaned))
    if len(dedup) == 1 and dedup[0] == "*":
        return ["*"]
    if "*" in dedup:
        dedup = [item for item in dedup if item != "*"]
    return dedup or None


def _raise_mapped_service_error(exc: Exception) -> None:
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, ValueError):
        safe_msg = _sanitize_error_message(exc, default="同步请求参数无效")
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=safe_msg) from None
    if isinstance(exc, RuntimeError):
        logger.warning("sync service runtime error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="同步服务暂不可用，请稍后重试",
        ) from None
    if isinstance(exc, SAOperationalError) or (
        PGOperationalError and isinstance(exc, PGOperationalError)
    ):
        logger.warning("sync service operational error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="数据源连接不可用，请检查数据库配置或网络状态",
        ) from None
    logger.exception("sync service unexpected error: %s", exc)
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="同步服务处理失败，请稍后重试",
    ) from None


# ==================== 状态查询 ====================

@router.get("/status")
def get_sync_status(request: Request, _: dict = Depends(require_sync_read_access)):
    """获取同步状态（仅 PG）"""
    try:
        from ..services.etl_sync import get_sync_state

        return _ok(request, {
            "pg_sync": get_sync_state(),
        })
    except Exception as exc:
        _raise_mapped_service_error(exc)


@router.get("/statistics")
def get_statistics(request: Request, _: dict = Depends(require_sync_read_access)):
    """同步统计（PG 口径，保留旧字段形状）"""
    try:
        from ..services.etl_sync import get_sync_state

        sync_state = get_sync_state()
        is_running = bool(sync_state.get("is_running"))
        logs = sync_state.get("logs") if isinstance(sync_state.get("logs"), list) else []
        failed = sum(1 for item in logs if isinstance(item, dict) and str(item.get("status")) == "failed")
        partial = 1 if str(sync_state.get("last_sync_status")) == "partial" else 0
        pending = 1 if is_running else 0
        return _ok(
            request,
            {
                "PENDING": pending,
                "PARTIAL": partial,
                "SYNCED": int(sync_state.get("total_records_synced") or 0),
                "STALE": 0,
                "FAILED": failed,
            },
        )
    except Exception as exc:
        _raise_mapped_service_error(exc)


# ==================== PG 配置 ====================

@router.get("/config/pg")
def get_pg_config(request: Request, _: dict = Depends(require_sync_read_access)):
    """获取 PG 同步配置（密码脱敏）"""
    try:
        from ..services.etl_sync import load_db_config

        config = load_db_config()
        return _ok(request, _mask_pg_config(config))
    except Exception as exc:
        _raise_mapped_service_error(exc)


@router.put("/config/pg")
def update_pg_config(
    request: Request,
    update: PgConfigUpdate,
    current_user: dict = Depends(require_sync_write_access),
):
    """更新 PG 同步配置（仅 admin）"""
    try:
        from ..services.etl_sync import load_db_config, save_db_config, test_remote_connection

        current = load_db_config()
        incoming = update.model_dump(exclude_none=True)

        if "remote_host" in incoming:
            incoming["remote_host"] = validate_db_target_host(
                incoming["remote_host"],
                allowlist_env="SYNC_PG_HOST_ALLOWLIST",
            )

        if "remote_port" in incoming:
            incoming["remote_port"] = str(incoming["remote_port"])

        remote_password = incoming.get("remote_password")
        if remote_password is not None and remote_password.strip() in {"", "***"}:
            incoming.pop("remote_password", None)
            remote_password = None

        merged = {**current, **incoming}
        institute_id = str(merged.get("default_institute_id") or "").strip()
        if not institute_id or institute_id.upper() == "LOCAL-HOSPITAL":
            raise ValueError("请填写本院长期稳定的机构标识，不能使用系统占位值")
        merged["default_institute_id"] = institute_id
        save_db_config(merged, runtime_password=remote_password)
        conn_result = _sanitize_connection_result(test_remote_connection(), source_label="远端 PG")
        audit_event(
            request,
            action="sync.config.pg.update",
            resource="/api/v1/sync/config/pg",
            outcome="success" if bool(conn_result.get("connected")) else "degraded",
            current_user=current_user,
            details={
                "changed_fields": sorted(update.model_dump(exclude_none=True).keys()),
                "remote_host": merged.get("remote_host"),
                "remote_port": merged.get("remote_port"),
                "connection_ok": bool(conn_result.get("connected")),
            },
        )
        return _ok(
            request,
            {
                "config": _mask_pg_config(merged),
                "connection": conn_result,
            },
        )
    except Exception as exc:
        _raise_mapped_service_error(exc)


@router.get("/config/policy")
def get_sync_policy(request: Request, _: dict = Depends(require_sync_read_access)):
    """获取 PG 抽取策略（scope/日期窗口/调度/夜间窗口）。"""
    try:
        from ..services.sync_policy import load_sync_policy

        policy = load_sync_policy()
        return _ok(request, policy)
    except Exception as exc:
        _raise_mapped_service_error(exc)


@router.put("/config/policy")
def update_sync_policy(
    request: Request,
    update: SyncPolicyUpdate,
    current_user: dict = Depends(require_sync_write_access),
):
    """更新 PG 抽取策略（仅 admin）。"""
    try:
        from ..services.sync_policy import save_sync_policy

        payload = update.model_dump(exclude_none=True)
        keep_policy_version = bool(payload.pop("keep_policy_version", False))
        saved = save_sync_policy(payload, keep_policy_version=keep_policy_version)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_sanitize_error_message(exc, default="同步策略参数无效"),
        ) from None
    except Exception as exc:
        _raise_mapped_service_error(exc)

    audit_event(
        request,
        action="sync.config.policy.update",
        resource="/api/v1/sync/config/policy",
        outcome="success",
        current_user=current_user,
        details={
            "changed_fields": sorted(update.model_dump(exclude_none=True).keys()),
            "scope": saved.get("scope"),
            "policy_version": saved.get("policy_version"),
        },
    )
    return _ok(request, saved)


@router.get("/config/pg/tables")
def get_pg_sync_tables(request: Request, _: dict = Depends(require_sync_read_access)):
    """获取 PG 表直连同步配置（默认启用全部已配置表）"""
    try:
        from ..services.etl_sync import list_sync_tables

        items = list_sync_tables()
        return _ok(request, {"items": items, "total": len(items)})
    except Exception as exc:
        _raise_mapped_service_error(exc)


@router.get("/config/pg/table-groups")
def get_pg_sync_table_groups(request: Request, _: dict = Depends(require_sync_read_access)):
    """获取 PG 同步表分组（核心8/扩展分组/全量56）。"""
    try:
        from ..services.etl_sync import list_sync_table_groups

        items = list_sync_table_groups()
        return _ok(request, {"items": items, "total": len(items)})
    except Exception as exc:
        _raise_mapped_service_error(exc)


@router.put("/config/pg/tables")
def update_pg_sync_tables(
    request: Request,
    payload: PgSyncTablesUpdate,
    current_user: dict = Depends(require_sync_write_access),
):
    """更新 PG 表直连同步配置（仅 admin）"""
    try:
        from ..services.etl_sync import save_sync_tables_config

        updates = [item.model_dump(exclude_none=True) for item in payload.items]
        items = save_sync_tables_config(updates)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_sanitize_error_message(exc, default="同步表配置参数无效"),
        ) from None
    except Exception as exc:
        _raise_mapped_service_error(exc)

    audit_event(
        request,
        action="sync.config.pg.tables.update",
        resource="/api/v1/sync/config/pg/tables",
        outcome="success",
        current_user=current_user,
        details={
            "changed_count": len(updates),
            "changed_tables": sorted([str(item.get("name")) for item in updates if item.get("name")])[:50],
        },
    )
    return _ok(request, {"items": items, "total": len(items)})


# ==================== 连接测试 ====================

@router.post("/test-connection/pg-remote")
def test_pg_remote(request: Request, _: dict = Depends(require_sync_write_access)):
    """测试远端 PG 连接（仅 admin）"""
    try:
        from ..services.etl_sync import test_remote_connection

        return _ok(request, _sanitize_connection_result(test_remote_connection(), source_label="远端 PG"))
    except Exception as exc:
        _raise_mapped_service_error(exc)


@router.post("/test-connection/pg-local")
def test_pg_local(request: Request, _: dict = Depends(require_sync_write_access)):
    """测试本地 PG 连接（仅 admin）"""
    try:
        from ..services.etl_sync import test_local_connection

        return _ok(request, _sanitize_connection_result(test_local_connection(), source_label="本地 PG"))
    except Exception as exc:
        _raise_mapped_service_error(exc)


@router.post("/test-connection/all")
def test_all_connections(request: Request, _: dict = Depends(require_sync_write_access)):
    """测试全连接（远端 PG + 本地 PG）"""
    try:
        from ..services.etl_sync import test_local_connection, test_remote_connection

        pg_remote = _sanitize_connection_result(test_remote_connection(), source_label="远端 PG")
        pg_local = _sanitize_connection_result(test_local_connection(), source_label="本地 PG")
        all_connected = bool(pg_remote.get("connected")) and bool(pg_local.get("connected"))
        connected_count = int(bool(pg_remote.get("connected"))) + int(bool(pg_local.get("connected")))
        return _ok(request, {
            "all_connected": all_connected,
            "connected_count": connected_count,
            "total_sources": 2,
            "pg_remote": pg_remote,
            "pg_local": pg_local,
        })
    except Exception as exc:
        _raise_mapped_service_error(exc)


@router.get("/departments")
async def get_departments(request: Request, _: dict = Depends(require_sync_read_access)):
    """获取科室列表（仅源 PG 口径）。"""
    try:
        from ..services.etl_sync import list_remote_departments
        # 源PG连接超时不能阻塞Web事件循环；来源、权限和错误语义保持不变。
        result = await run_in_threadpool(list_remote_departments, limit=500)
        items = list(result.get("items") or [])
        return _ok(
            request,
            {
                "items": items,
                "total": len(items),
                "source": "pg",
                "meta": {
                    "schema": result.get("schema"),
                    "source_table": result.get("source_table"),
                    "source_column": result.get("source_column"),
                },
            },
        )
    except Exception as exc:
        _raise_mapped_service_error(exc)


# ==================== 试运行预检 ====================

@router.post("/preflight")
def run_preflight(
    request: Request,
    req: PreflightRequest,
    _: dict = Depends(require_sync_write_access),
):
    """
    试运行预检（不落库、不触发实际同步）
    """
    try:
        from ..services.etl_sync import (
            estimate_pg_sync_impact,
            test_local_connection,
            test_remote_connection,
            validate_pg_sync_plan,
        )

        local_result = _sanitize_connection_result(test_local_connection(), source_label="本地 PG")
        remote_result = _sanitize_connection_result(test_remote_connection(), source_label="远端 PG")
        blockers: list[str] = []
        warnings: list[str] = []

        if not local_result.get("connected"):
            blockers.append(f"本地 PG 未连通: {local_result.get('error', '连接失败')}")
        if not remote_result.get("connected"):
            blockers.append(f"远端 PG 未连通: {remote_result.get('error', '连接失败')}")

        if req.tables and len(req.tables) > 10:
            warnings.append("本次指定同步表数量较多，建议分批执行。")

        selected_tables, missing_groups = _resolve_selected_tables(req.tables, req.table_groups)
        if missing_groups:
            blockers.append(f"未知同步分组: {', '.join(missing_groups)}")

        execution_plan = validate_pg_sync_plan(tables=selected_tables, include_disabled=False)
        full_matrix_plan = validate_pg_sync_plan(tables=selected_tables, include_disabled=True)
        blockers.extend([str(item) for item in execution_plan.get("blockers", [])])
        warnings.extend([str(item) for item in execution_plan.get("warnings", [])])
        warnings.extend([str(item) for item in full_matrix_plan.get("warnings", [])])
        warnings = list(dict.fromkeys([w for w in warnings if str(w).strip()]))

        date_window_payload = _normalize_date_window_payload(req.date_window)
        target_departments = _normalize_target_departments(req.target_departments)
        policy_version = str(req.policy_version or "")
        scene = str(req.scene or "both")
        impact_meta: dict[str, object] = {
            "estimated_impact": 0,
            "estimate_basis": "eligible_visit_count",
            "date_window": date_window_payload or {},
            "target_departments": target_departments or ["*"],
        }
        if not blockers:
            try:
                impact_meta = estimate_pg_sync_impact(
                    scene=scene,
                    date_window=date_window_payload,
                    target_departments=target_departments,
                )
                warnings.extend(
                    str(item)
                    for item in (impact_meta.get("warnings") or [])
                    if str(item).strip()
                )
                if int(impact_meta.get("estimated_impact") or 0) <= 0:
                    blockers.append("当前日期范围和科室条件下未找到可同步病历，请调整范围或源库配置后重试")
                    warnings.append("候选病历数为 0，本次不会触发正式同步。")
            except Exception as exc:
                logger.warning(
                    "sync_preflight_scope_resolution_failed error_type=%s",
                    type(exc).__name__,
                )
                blockers.append("候选病历范围解析失败，请检查日期、科室和源库住院登记配置")
        preflight_fingerprint = _build_preflight_fingerprint(
            source=req.source,
            tier="all",
            scene=scene,
            date_window=date_window_payload,
            target_departments=target_departments,
            tables=selected_tables,
            table_groups=req.table_groups,
            policy_version=policy_version,
        )
        return _ok(request, {
            "source": "pg",
            "tier": "all",
            "mode": execution_plan.get("mode"),
            "remote_schema": execution_plan.get("remote_schema"),
            "executable": len(blockers) == 0,
            "blockers": blockers,
            "warnings": warnings,
            "estimated_impact": int(impact_meta.get("estimated_impact") or 0),
            "estimate_basis": str(impact_meta.get("estimate_basis") or "eligible_visit_count"),
            "risk_level": "low" if len(blockers) == 0 else "high",
            "preflight_fingerprint": preflight_fingerprint,
            "matrix_scope": {
                "execution": execution_plan.get("matrix_scope", "enabled"),
                "full": full_matrix_plan.get("matrix_scope", "all"),
            },
            "table_validations": full_matrix_plan.get("table_validations", []),
            "target_tables": full_matrix_plan.get("target_tables", []),
            "execution_table_validations": execution_plan.get("table_validations", []),
            "execution_target_tables": execution_plan.get("target_tables", []),
            "scene": scene,
            "date_window": impact_meta.get("date_window") or date_window_payload or {},
            "target_departments": impact_meta.get("target_departments") or target_departments or ["*"],
            "policy_version": policy_version,
            "table_groups": req.table_groups or [],
            "connections": {
                "pg_remote": remote_result,
                "pg_local": local_result,
            },
        })
    except Exception as exc:
        _raise_mapped_service_error(exc)


# ==================== 触发同步 ====================

@router.post("/trigger")
async def trigger_sync(
    request: Request,
    req: TriggerRequest,
    current_user: dict = Depends(require_sync_trigger_access),
    _: dict = Depends(require_product_activation),
):
    """手动触发数据同步；质控科仅可使用受限的一键同步并质控。"""
    _assert_auto_qc_scene(req)
    _assert_qc_manager_one_click_request(req, current_user)
    auto_qc_workflow_token = _resolve_auto_qc_workflow_token(req)
    enforce_rate_limit(
        request,
        bucket="sync_trigger",
        max_requests=5,
        window_seconds=60,
    )
    from ..services.sync_idempotency import (
        claim_sync_auto_qc_retry,
        complete_sync_trigger,
        reserve_sync_trigger,
    )

    effective_tier = "all"
    effective_sync_date = _resolve_effective_sync_date(req.source, req.sync_date)
    operator_email = str(current_user.get("email") or current_user.get("id") or "unknown").strip().lower()
    effective_table_groups = _resolve_auto_qc_table_groups(req)
    selected_tables, missing_groups = _resolve_selected_tables(
        req.tables,
        effective_table_groups,
    )
    if missing_groups:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"未知同步分组: {', '.join(missing_groups)}",
        )

    date_window_payload = _normalize_date_window_payload(req.date_window)
    _assert_auto_qc_date_window(req, date_window_payload)
    target_departments = _normalize_target_departments(req.target_departments)
    policy_version = str(req.policy_version or "").strip()
    scene = str(req.scene or "both")
    expected_preflight_fingerprint = _build_preflight_fingerprint(
        source=req.source,
        tier=effective_tier,
        scene=scene,
        date_window=date_window_payload,
        target_departments=target_departments,
        tables=selected_tables,
        table_groups=effective_table_groups,
        policy_version=policy_version,
    )
    supplied_preflight_fingerprint = str(req.preflight_fingerprint or "").strip()
    if supplied_preflight_fingerprint and supplied_preflight_fingerprint != expected_preflight_fingerprint:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="预检结果已过期：同步范围已变化，请重新试运行后再执行。",
        )
    idempotency_key = _build_idempotency_key(
        source=req.source,
        tier=effective_tier,
        sync_date=effective_sync_date,
        operator=operator_email,
        scene=scene,
        date_window=date_window_payload,
        target_departments=target_departments,
        tables=selected_tables,
        table_groups=effective_table_groups,
        policy_version=policy_version,
        auto_qc_after_sync=req.auto_qc_after_sync,
        auto_qc_workflow_token=auto_qc_workflow_token,
    )

    reservation = await asyncio.to_thread(
        reserve_sync_trigger,
        idempotency_key=idempotency_key,
        source=req.source,
        tier=effective_tier,
        sync_date=effective_sync_date,
        operator_email=operator_email,
    )
    if not reservation.created:
        reused_result = (
            dict(reservation.result) if isinstance(reservation.result, dict) else None
        )
        if isinstance(reused_result, dict) and isinstance(reused_result.get("warnings"), list):
            reused_result["warnings"] = list(reused_result["warnings"])
        if isinstance(reused_result, dict) and isinstance(reused_result.get("auto_qc"), dict):
            reused_result["auto_qc"] = dict(reused_result["auto_qc"])

        existing_auto_qc = (
            reused_result.get("auto_qc") if isinstance(reused_result, dict) else None
        )
        retry_scope = str(scene or "").strip().lower()
        retry_record_refs = (
            await asyncio.to_thread(claim_sync_auto_qc_retry, idempotency_key)
            if (
                bool(req.auto_qc_after_sync)
                and isinstance(existing_auto_qc, dict)
                and str(existing_auto_qc.get("status") or "").strip().lower()
                in {"enqueue_failed", "enqueueing"}
                and retry_scope in {"running", "final"}
            )
            else None
        )
        if retry_record_refs and isinstance(reused_result, dict):
            claimed_auto_qc = dict(existing_auto_qc)
            claimed_auto_qc["status"] = "enqueueing"
            claimed_auto_qc.pop("reason_code", None)
            reused_result["auto_qc"] = claimed_auto_qc
            try:
                reused_result["auto_qc"] = await _enqueue_qc_after_sync(
                    request=request,
                    current_user=current_user,
                    record_refs=retry_record_refs,
                    qc_scope=retry_scope,
                    explicit_request=True,
                )
                reused_result["auto_qc"].pop("claimed_at", None)
                reused_result.pop("_internal_synced_case_refs", None)
                warnings = reused_result.get("warnings")
                if isinstance(warnings, list):
                    reused_result["warnings"] = [
                        item for item in warnings
                        if item != _AUTO_QC_ENQUEUE_FAILED_WARNING
                    ]
                await asyncio.to_thread(
                    complete_sync_trigger,
                    idempotency_key=idempotency_key,
                    status=reservation.status,
                    result=reused_result,
                    error="",
                )
            except Exception as exc:
                logger.warning(
                    "retry_auto_%s_qc_enqueue_failed error_type=%s",
                    retry_scope,
                    type(exc).__name__,
                )
                reused_result["_internal_synced_case_refs"] = retry_record_refs
                reused_result["auto_qc"] = {
                    "status": "enqueue_failed",
                    "scene": retry_scope,
                    "reason_code": "enqueue_failed",
                    "eligible_records": 0,
                    "queued_records": 0,
                    "job_id": "",
                }
                warnings = reused_result.setdefault("warnings", [])
                if isinstance(warnings, list) and _AUTO_QC_ENQUEUE_FAILED_WARNING not in warnings:
                    warnings.append(_AUTO_QC_ENQUEUE_FAILED_WARNING)
                await asyncio.to_thread(
                    complete_sync_trigger,
                    idempotency_key=idempotency_key,
                    status=reservation.status,
                    result=reused_result,
                    error="",
                )
        elif (
            bool(req.auto_qc_after_sync)
            and isinstance(existing_auto_qc, dict)
            and str(existing_auto_qc.get("status") or "").strip().lower()
            in {"enqueue_failed", "enqueueing"}
            and retry_scope in {"running", "final"}
        ):
            refreshed_reservation = await asyncio.to_thread(
                reserve_sync_trigger,
                idempotency_key=idempotency_key,
                source=req.source,
                tier=effective_tier,
                sync_date=effective_sync_date,
                operator_email=operator_email,
            )
            if not refreshed_reservation.created:
                reservation = refreshed_reservation
                reused_result = (
                    dict(reservation.result)
                    if isinstance(reservation.result, dict)
                    else None
                )
                if isinstance(reused_result, dict) and isinstance(reused_result.get("warnings"), list):
                    reused_result["warnings"] = list(reused_result["warnings"])
                if isinstance(reused_result, dict) and isinstance(reused_result.get("auto_qc"), dict):
                    reused_result["auto_qc"] = dict(reused_result["auto_qc"])

        reused_success = reservation.status in {"success", "partial"}
        if isinstance(reused_result, dict) and "success" in reused_result:
            reused_success = bool(reused_result.get("success")) or reservation.status == "partial"
        reused_payload: dict[str, object] = {
            "run_id": reservation.run_id,
            "status": reservation.status,
            "success": reused_success,
            "idempotency_key": idempotency_key,
            "idempotent_reused": True,
        }
        if reused_result is not None:
            reused_payload["result"] = _public_sync_result(reused_result)
            if isinstance(reused_result.get("warnings"), list):
                reused_payload["warnings"] = reused_result.get("warnings")
            auto_qc_summary = reused_result.get("auto_qc")
            if isinstance(auto_qc_summary, dict):
                reused_payload["auto_qc"] = {
                    key: value
                    for key, value in auto_qc_summary.items()
                    if key != "claimed_at"
                }
            auto_terminal_summary = reused_result.get("auto_terminal_qc")
            if isinstance(auto_terminal_summary, dict):
                reused_payload["auto_terminal_qc"] = dict(auto_terminal_summary)
        elif reservation.result is not None:
            reused_payload["result"] = reservation.result
            if isinstance(reservation.result, dict):
                if isinstance(reservation.result.get("warnings"), list):
                    reused_payload["warnings"] = reservation.result.get("warnings")
                auto_qc_summary = reservation.result.get("auto_qc")
                if isinstance(auto_qc_summary, dict):
                    reused_payload["auto_qc"] = {
                        key: value
                        for key, value in auto_qc_summary.items()
                        if key != "claimed_at"
                    }
                auto_terminal_summary = reservation.result.get("auto_terminal_qc")
                if isinstance(auto_terminal_summary, dict):
                    reused_payload["auto_terminal_qc"] = dict(auto_terminal_summary)
        if reservation.error:
            reused_payload["error"] = _sanitize_error_message(reservation.error, default="同步执行失败，请稍后重试")
        audit_event(
            request,
            action="sync.trigger",
            resource="/api/v1/sync/trigger",
            outcome="reused",
            current_user=current_user,
            details={
                "source": req.source,
                "tier": effective_tier,
                "sync_date": effective_sync_date,
                "run_id": reservation.run_id,
                "idempotency_key": idempotency_key,
                "status": reservation.status,
            },
        )
        return _ok(request, reused_payload, message="检测到重复触发，返回已有任务")

    run_id = reservation.run_id
    started_at = datetime.now(timezone.utc)

    try:
        from ..services.etl_sync import run_sync
        result = await run_in_threadpool(
            run_sync,
            sync_date=effective_sync_date,
            tables=selected_tables,
            scene=scene,
            policy_version=policy_version,
            date_window=date_window_payload,
            target_departments=target_departments,
            run_id=run_id,
            include_internal_case_refs=True,
        )
    except Exception as exc:
        await asyncio.to_thread(
            complete_sync_trigger,
            idempotency_key=idempotency_key,
            status="failed",
            result=None,
            error=_sanitize_error_message(exc, default="同步执行失败，请稍后重试"),
        )
        _raise_mapped_service_error(exc)

    internal_case_refs: list[dict[str, str]] = []
    if isinstance(result, dict):
        raw_internal_refs = result.pop("_internal_synced_case_refs", [])
        if isinstance(raw_internal_refs, list):
            internal_case_refs = [
                dict(item) for item in raw_internal_refs if isinstance(item, dict)
            ]
    auto_terminal_qc: dict[str, object] | None = None
    auto_qc: dict[str, object] | None = None
    sync_result_status = (
        str(result.get("status") or "").strip().lower()
        if isinstance(result, dict)
        else ""
    )
    sync_result_scene = (
        str(result.get("scene") or scene).strip().lower()
        if isinstance(result, dict)
        else ""
    )
    if (
        isinstance(result, dict)
        and bool(req.auto_qc_after_sync)
        and sync_result_status == "success"
        and sync_result_scene in {"running", "final"}
    ):
        try:
            auto_qc = await _enqueue_qc_after_sync(
                request=request,
                current_user=current_user,
                record_refs=internal_case_refs,
                qc_scope=sync_result_scene,
                explicit_request=True,
            )
        except Exception as exc:
            logger.warning(
                "auto_%s_qc_enqueue_failed error_type=%s",
                sync_result_scene,
                type(exc).__name__,
            )
            auto_qc = {
                "status": "enqueue_failed",
                "scene": sync_result_scene,
                "reason_code": "enqueue_failed",
                "eligible_records": 0,
                "queued_records": 0,
                "job_id": "",
            }
            if internal_case_refs:
                result["_internal_synced_case_refs"] = internal_case_refs
            warnings = result.setdefault("warnings", [])
            if isinstance(warnings, list):
                warnings.append(_AUTO_QC_ENQUEUE_FAILED_WARNING)
    elif (
        isinstance(result, dict)
        and sync_result_status == "success"
        and sync_result_scene in {"final", "both"}
    ):
        try:
            auto_terminal_qc = await _enqueue_terminal_reevaluation_after_sync(
                request=request,
                current_user=current_user,
                record_refs=internal_case_refs,
            )
            auto_qc = {"scene": "final", **auto_terminal_qc}
        except Exception as exc:
            logger.warning(
                "auto_terminal_qc_enqueue_failed error_type=%s",
                type(exc).__name__,
            )
            auto_terminal_qc = {
                "status": "failed",
                "eligible_records": 0,
                "queued_records": 0,
                "job_id": "",
            }
            auto_qc = {
                "status": "enqueue_failed",
                "scene": "final",
                "reason_code": "enqueue_failed",
                "eligible_records": 0,
                "queued_records": 0,
                "job_id": "",
            }
            warnings = result.setdefault("warnings", [])
            if isinstance(warnings, list):
                warnings.append("资料同步已完成，但终末质控自动复评未创建，请稍后重试同步")
    elif (
        isinstance(result, dict)
        and bool(req.auto_qc_after_sync)
        and sync_result_status in {"partial", "failed"}
        and sync_result_scene in {"running", "final"}
    ):
        auto_qc = {
            "status": "not_created",
            "scene": sync_result_scene,
            "reason_code": f"sync_{sync_result_status}",
            "eligible_records": 0,
            "queued_records": 0,
            "job_id": "",
        }
        if sync_result_status == "partial":
            warnings = result.setdefault("warnings", [])
            if isinstance(warnings, list):
                warnings.append("本次同步部分完成，未自动创建质控任务；请补齐同步后再运行")
    if isinstance(result, dict) and auto_terminal_qc is not None:
        result["auto_terminal_qc"] = auto_terminal_qc
    if isinstance(result, dict) and auto_qc is not None:
        result["auto_qc"] = auto_qc

    finished_at = datetime.now(timezone.utc)
    status_name = _infer_trigger_status(req.source, result)
    total_records = _infer_total_records(req.source, result)

    try:
        if _is_rejected_running(result):
            await asyncio.to_thread(
                complete_sync_trigger,
                idempotency_key=idempotency_key,
                status="rejected",
                result=result if isinstance(result, dict) else None,
                error=str(result.get("error") or result.get("message") or "同步正在进行中"),
            )
            audit_event(
                request,
                action="sync.trigger",
                resource="/api/v1/sync/trigger",
                outcome="rejected_running",
                current_user=current_user,
                details={
                    "source": req.source,
                    "tier": effective_tier,
                    "sync_date": effective_sync_date,
                    "run_id": run_id,
                    "idempotency_key": idempotency_key,
                },
            )
            return _err(request, str(result.get("error") or "同步正在进行中"), code="SYNC_ALREADY_RUNNING")

        from ..services.sync_run_history import append_sync_run_record

        operator = {
            "id": current_user.get("id"),
            "email": current_user.get("email"),
            "roles": current_user.get("roles") or [],
        }
        await asyncio.to_thread(
            append_sync_run_record,
            {
                "id": run_id,
                "source": req.source,
                "tier": effective_tier,
                "tables": selected_tables or [],
                "table_groups": effective_table_groups or [],
                "scene": scene,
                "date_window": date_window_payload or {},
                "target_departments": target_departments or ["*"],
                "policy_version": policy_version,
                "status": status_name,
                "started_at": _utc_iso(started_at),
                "finished_at": _utc_iso(finished_at),
                "duration_ms": int((finished_at - started_at).total_seconds() * 1000),
                "total_records": total_records,
                "error": _sanitize_error_message(result.get("error"), default="同步执行失败") if (isinstance(result, dict) and result.get("error")) else None,
                "operator": operator,
            },
        )
        logger.info(
            "sync.trigger operator=%s source=%s tier=%s status=%s total_records=%s",
            current_user.get("email"),
            req.source,
            effective_tier,
            status_name,
            total_records,
        )
    except Exception as exc:
        logger.warning("写入同步历史失败: %s", exc)

    if (
        isinstance(result, dict)
        and bool(result.get("success")) is False
        and status_name != "partial"
    ):
        safe_sync_error = _sanitize_error_message(result.get("error"), default="同步执行失败")
        await asyncio.to_thread(
            complete_sync_trigger,
            idempotency_key=idempotency_key,
            status="failed",
            result=result,
            error=safe_sync_error,
        )
        audit_event(
            request,
            action="sync.trigger",
            resource="/api/v1/sync/trigger",
            outcome="failed",
            current_user=current_user,
            details={
                "source": req.source,
                "tier": effective_tier,
                "sync_date": effective_sync_date,
                "scene": scene,
                "run_id": run_id,
                "idempotency_key": idempotency_key,
                "status": status_name,
                "total_records": total_records,
                "error": safe_sync_error,
            },
        )
        return _err(
            request,
            safe_sync_error,
            code="SYNC_TRIGGER_FAILED",
            data=_public_sync_result(result),
        )

    await asyncio.to_thread(
        complete_sync_trigger,
        idempotency_key=idempotency_key,
        status=status_name,
        result=result if isinstance(result, dict) else None,
        error="",
    )
    payload = _public_sync_result(result) if isinstance(result, dict) else {"result": result}
    payload.setdefault("run_id", run_id)
    payload["idempotency_key"] = idempotency_key
    payload["idempotent_reused"] = False
    audit_event(
        request,
        action="sync.trigger",
        resource="/api/v1/sync/trigger",
        outcome=status_name,
        current_user=current_user,
        details={
            "source": req.source,
            "tier": effective_tier,
            "sync_date": effective_sync_date,
            "scene": scene,
            "run_id": run_id,
            "idempotency_key": idempotency_key,
            "status": status_name,
            "total_records": total_records,
        },
    )
    return _ok(request, payload)



# ==================== 只读映射视图（P0） ====================

@router.get("/mappings")
async def get_sync_mappings(request: Request, _: dict = Depends(require_sync_read_access)):
    """保留接口：当前返回空映射。"""
    return _ok(request, {"items": [], "total": 0})


@router.get("/runs")
def get_sync_runs(
    request: Request,
    source: Optional[Literal["pg"]] = Query(default=None),
    tier: Optional[Literal["tier1", "tier2", "tier3", "all"]] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: Optional[int] = Query(default=None, ge=1, le=500),
    limit: int = Query(default=50, ge=1, le=500),
    _: dict = Depends(require_sync_read_access),
):
    """获取同步运行历史（最近 N 次）"""
    from ..services.sync_run_history import list_sync_run_records

    kwargs = {
        "source": source,
        "tier": tier,
        "limit": limit,
    }
    if page != 1:
        kwargs["page"] = page
    if page_size is not None:
        kwargs["page_size"] = page_size

    return _ok(
        request,
        list_sync_run_records(**kwargs),
    )


@router.get("/templates")
def get_sync_templates(request: Request, _: dict = Depends(require_sync_read_access)):
    """获取同步模板目录"""
    from ..services.sync_templates import list_sync_templates

    return _ok(request, {"items": list_sync_templates()})


@router.post("/templates/apply")
def apply_sync_template(
    request: Request,
    req: SyncTemplateApplyRequest,
    current_user: dict = Depends(require_sync_write_access),
):
    """应用同步模板（仅 admin，PG 策略口径）。"""
    try:
        from ..services.sync_policy import save_sync_policy
        from ..services.sync_templates import list_sync_templates
    except Exception as exc:
        _raise_mapped_service_error(exc)

    template = next((item for item in list_sync_templates() if item.get("id") == req.template_id), None)
    if not template:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"未知模板: {req.template_id}")

    normalized_departments: list[str] = []
    for dep in req.departments or []:
        name = str(dep or "").strip()
        if name and name not in normalized_departments:
            normalized_departments.append(name)

    requires_departments = bool(template.get("requires_departments"))
    allow_multi_departments = bool(template.get("allow_multi_departments"))
    if requires_departments and not normalized_departments:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="该模板必须选择科室")
    if "*" in normalized_departments and len(normalized_departments) > 1:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="科室列表不允许同时包含 * 和具体科室")
    if not allow_multi_departments and len([d for d in normalized_departments if d != "*"]) > 1:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="该模板仅支持单科室")

    defaults = template.get("defaults") or {}
    payload: dict = {}

    target_departments = normalized_departments or defaults.get("target_departments") or ["*"]
    payload["target_departments"] = target_departments

    schedule_minutes = defaults.get("tier1_interval_minutes")
    if schedule_minutes:
        payload["schedule"] = {"mode": "interval", "minutes": int(schedule_minutes)}

    night_start = defaults.get("night_window_start")
    night_end = defaults.get("night_window_end")
    if night_start or night_end:
        payload["night_window"] = {
            "start": str(night_start or "22:00"),
            "end": str(night_end or "06:00"),
        }

    try:
        saved = save_sync_policy(payload, keep_policy_version=False)
    except Exception as exc:
        _raise_mapped_service_error(exc)
    audit_event(
        request,
        action="sync.template.apply",
        resource="/api/v1/sync/templates/apply",
        outcome="success",
        current_user=current_user,
        details={
            "template_id": req.template_id,
            "departments_count": len(req.departments or []),
            "scope": saved.get("scope"),
            "policy_version": saved.get("policy_version"),
        },
    )
    return _ok(request, {"template_id": req.template_id, "policy": saved})
