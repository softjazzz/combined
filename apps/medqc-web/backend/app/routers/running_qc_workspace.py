"""运行病历质控工作台 API（前缀 /api/v1/qc/running）。

严格遵循：
- 复用既有 daily_qc（daily_qc_plans / daily_qc_runs）与 running_qc_tracking；
- 严格 RBAC（doctor 仅限本人 DoctorCaseScope 且仅展示 S02 已确认问题；dept_qc/dept_director
  仅限本科室只读；qc_manager/admin/sync_admin/super_admin 按机构/全局授权；demo 遵守脱敏与禁止写调度配置）；
- 无默认入院日期截断，长期住院患者默认可见；bed_no 仅数据可信时返回；
- 高可信推定在院名单走隔离试评（is_trial=True），不伪装为权威在院确认，不写入终末评分/科室排名；
- 拦截 OUT / CONFLICT / LEAVING 病例，绝不对已出院/冲突病例执行运行质控。
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
import hashlib
import inspect
import json
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
import sqlalchemy as sa
from starlette.concurrency import run_in_threadpool

from ..core.demo_policy import (
    extract_normalized_roles,
    is_demo_business_full_access,
)
from ..core.response import get_trace_id, success_response
from ..core.roles import DEPARTMENT_READONLY_ROLES
from ..core.security import get_current_user
from ..core.settings import get_settings
from ..database import connection as db_conn
from ..services.case_identity import CaseRef
from ..services.daily_qc import service as daily_qc_service
from ..services.daily_qc.contracts import (
    DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME,
    DEFAULT_RUNNING_RULE_SET_KEY,
    DEFAULT_RUNNING_RUN_TIME,
    DEFAULT_RUNNING_TIMEZONE,
    FALLBACK_RUNNING_TERMINAL_ONLY_RULE_IDS,
    RUNNING_BATCH_MAX_RECORDS,
    default_running_schedule_definition,
    next_occurrence,
)
from ..services.daily_qc.store import PlanConflict, ScheduleStore
from ..services.discharge_time import HOSPITAL_TIMEZONE
from ..services.doctor_case_scope import DepartmentCaseScope, DoctorCaseScope
from ..services.luxian_0609.customer_renderer import (
    RULE_SET_VERSION as LUXIAN_0609_RULE_SET_VERSION,
    ensure_seven_state_fields,
)
from ..services.luxian_0609.phase_scope import partition_luxian_0609_rule_scope
from ..services.luxian_0609_rule_master import load_luxian_0609_rule_master
from ..services.qc_workspace.result_role_projection import (
    is_restricted_demo_account,
    is_restricted_result_viewer,
)
from ..services.running_qc import evaluate_trial, load_trial_case
from ..services.running_qc_analytics_store import RunningQCAnalyticsSnapshotStore
from ..services.running_qc_batch_policy import (
    project_official_batch_summary,
    resolve_daily_batch_selection,
)
from ..services.running_qc_manual_scope import (
    index_scheduled_scopes,
    project_manual_feedback,
    rule_feedback,
)
from ..services.running_qc_snapshot_reader import (
    RESTRICTED_EMPTY_VISIBILITY_NOTICE,
    SnapshotBatchMismatchError,
    SnapshotReadError,
    check_historical_document_snapshot,
    load_historical_batch_job_result_with_meta,
    load_historical_document_snapshot,
    project_snapshot_items_for_viewer,
    resolve_historical_job_lineage,
    try_load_historical_batch_job_result,
)
from ..services.running_qc_tracking import (
    CaseEvaluationContext,
    RunningQCTrackingService,
    build_daily_run_id,
    normalize_run_key,
    summarize_tracks_counts,
)
from ..services.running_qc_inpatient_adapter import (
    InpatientRosterAdapter,
    InpatientRosterAdapterError,
    get_active_inpatient_roster_adapter,
    get_effective_running_roster_reader,
    is_inpatient_roster_adapter_enabled,
    resolve_running_qc_source_id,
)
from ..services.ward_assistant.access import (
    resolve_request_clinical_source_id,
    resolve_ward_assistant_actor,
    resolve_ward_case_scope,
)


router = APIRouter(prefix="/api/v1/qc/running", tags=["running-qc-workspace"])
logger = logging.getLogger(__name__)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_SCHEDULE_WRITE_ROLES = frozenset({"admin", "sync_admin", "super_admin"})
_SCHEDULE_VIEW_ROLES = _SCHEDULE_WRITE_ROLES | frozenset({"qc_manager"})
_MANUAL_RUN_ROLES = frozenset(
    {"admin", "qc_manager", "sync_admin", "super_admin", "dept_director", "doctor"}
)
_BLOCKED_ROSTER_STATUSES = frozenset({"OUT", "CONFLICT", "LEAVING"})
_ELIGIBLE_ROSTER_STATUSES = frozenset({"VERIFIED", "HIGH"})
_TRIAL_NOTICE_TEXT = (
    "高可信推定在院（HIGH）病例仅执行隔离试评（is_trial=true），不写入终末质控正式评分与科室排名；"
    "已出院（OUT）、疑似离院（LEAVING）与状态冲突（CONFLICT）病例已自动拦截。"
)


def _safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _build_manual_recheck_message(
    *,
    status: str,
    accepted_count: int,
    completed_count: int,
    error_count: int,
    rejected_count: int,
    idempotent_replay: bool = False,
) -> str:
    """按权威执行状态生成手动运行质控反馈文案，失败绝不报成功，保留幂等重放语义。"""
    norm_status = _safe_str(status).lower()
    replay_prefix = "幂等重放（返回原执行结果）：" if idempotent_replay else ""
    reject_suffix = f"，另有 {rejected_count} 例已拦截" if rejected_count > 0 else ""

    if norm_status == "failed" or (completed_count <= 0 and error_count > 0):
        return (
            f"{replay_prefix}手动运行病历质控执行失败"
            f"（{completed_count}/{accepted_count} 例完成，{error_count} 例失败{reject_suffix}），"
            "未覆盖当日正式批次与既有问题"
        )
    if norm_status == "partial_failed" or (completed_count > 0 and error_count > 0):
        return (
            f"{replay_prefix}手动运行病历质控部分完成"
            f"（{completed_count}/{accepted_count} 例完成，{error_count} 例失败{reject_suffix}）"
        )
    if norm_status == "rejected" or (accepted_count <= 0 and rejected_count > 0):
        return f"{replay_prefix}手动运行病历质控已拒绝（{rejected_count} 例均被拦截，未执行质控）"
    if rejected_count > 0:
        return (
            f"{replay_prefix}手动运行病历质控已完成可执行病历"
            f"（{completed_count}/{accepted_count} 例完成，另有 {rejected_count} 例已拦截）"
        )
    return f"{replay_prefix}手动运行病历质控执行完成（{completed_count}/{accepted_count} 例完成）"


def _normalize_dept(value: Any) -> str:
    return (
        _safe_str(value)
        .replace("\u3000", " ")
        .replace("\t", " ")
        .replace("(", "（")
        .replace(")", "）")
    )


def _session_factory():
    factory = getattr(db_conn, "SessionLocal", None)
    if factory is None:
        raise HTTPException(status_code=503, detail="运行质控存储会话不可用")
    return factory


def _tracking_service(request: Request) -> RunningQCTrackingService:
    injected = getattr(request.app.state, "running_qc_tracking_service", None)
    if isinstance(injected, RunningQCTrackingService):
        return injected
    return RunningQCTrackingService(_session_factory())


def _snapshot_store(request: Request) -> RunningQCAnalyticsSnapshotStore:
    injected = getattr(request.app.state, "running_qc_snapshot_store", None)
    if isinstance(injected, RunningQCAnalyticsSnapshotStore):
        return injected
    return RunningQCAnalyticsSnapshotStore(_session_factory())


def _is_track_rectified_on_date(track: Mapping[str, Any], target_date: str) -> bool:
    """严格判定缺陷是否于指定业务日发生整改闭环，避免历史已整改跨日重复计入当日新整改。"""
    if _safe_str(track.get("track_status")).lower() != "rectified":
        return False
    target_d = _safe_str(target_date)[:10]
    if not target_d:
        return True
    rect_at = _safe_str(track.get("rectified_at"))
    if rect_at:
        return rect_at[:10] == target_d
    last_d = _safe_str(track.get("last_checked_date") or track.get("last_checked_at"))[:10]
    return bool(last_d and last_d == target_d)


def _is_track_rectified_on_or_before(track: Mapping[str, Any], target_date: str) -> bool:
    if _safe_str(track.get("track_status")).lower() != "rectified":
        return False
    target_d = _safe_str(target_date)[:10]
    if not target_d:
        return True
    rect_at = _safe_str(track.get("rectified_at"))
    if rect_at:
        return rect_at[:10] <= target_d
    last_d = _safe_str(track.get("last_checked_date") or track.get("last_checked_at"))[:10]
    return bool(last_d and last_d <= target_d)


def _parse_iso_dt_shanghai(value: Any) -> Optional[datetime]:
    raw = _safe_str(value)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_SHANGHAI)
        return dt.astimezone(_SHANGHAI)
    except ValueError:
        return None


def _schedule_store(request: Request) -> Optional[ScheduleStore]:
    injected = getattr(request.app.state, "daily_qc_store", None)
    if isinstance(injected, ScheduleStore):
        return injected
    try:
        return daily_qc_service.default_store()
    except Exception:
        return None


def _resolve_actor_and_scope(
    request: Request,
    current_user: Mapping[str, Any],
    *,
    require_manual_write: bool = False,
) -> tuple[dict[str, Any], DepartmentCaseScope | DoctorCaseScope | None, bool]:
    """fail-closed 解析运行质控访问身份、病例范围及是否受限视角（仅已确认 S02）。"""
    actor = resolve_ward_assistant_actor(
        current_user, require_write=require_manual_write
    )
    roles = set(actor["roles"])
    if require_manual_write and not (roles & _MANUAL_RUN_ROLES) and not actor["is_demo_full_access"]:
        raise HTTPException(status_code=403, detail="当前角色无权发起手动运行质控")

    case_scope = None
    if not actor["is_full_mgmt"]:
        # 严格 fail-closed：权威医生/科室范围解析失败或缺失直接拒绝，严禁按显示名兜底放行
        case_scope = resolve_ward_case_scope(
            request, current_user, actor, require_write=require_manual_write
        )

    restricted_viewer = is_restricted_result_viewer(current_user)
    return actor, case_scope, restricted_viewer


def _case_allowed_for_actor(
    record: Mapping[str, Any],
    *,
    actor: Mapping[str, Any],
    case_scope: DepartmentCaseScope | DoctorCaseScope | None,
) -> bool:
    iid = _safe_str(record.get("institute_id"))
    pid = _safe_str(record.get("patient_id"))
    vid = _safe_str(record.get("visit_id"))
    if not (iid and pid and vid):
        return False

    if not actor.get("is_global_institute") and actor.get("institute_id"):
        if iid != _safe_str(actor.get("institute_id")):
            return False

    if case_scope is None:
        return True

    if isinstance(case_scope, DoctorCaseScope):
        # 严格按服务端权威授权住院三键核验；空集合或未授权住院一律拒绝，禁止按医生姓名放行
        tri = (iid, pid, vid)
        return bool(case_scope.case_refs and tri in case_scope.case_refs)

    if isinstance(case_scope, DepartmentCaseScope):
        rec_dept = _normalize_dept(record.get("department"))
        return bool(
            iid == case_scope.institute_id
            and rec_dept
            and rec_dept == _normalize_dept(case_scope.normalized_department())
        )

    return False


def _resolve_running_source_id(
    request: Request,
    explicit_source_id: Optional[str] = None,
) -> str:
    """运行质控统一数据源解析：启用独立在院适配器时强制与出院 CDM 解耦隔离，保留兼容测试钩子。"""
    if get_active_inpatient_roster_adapter(request) is not None:
        return resolve_running_qc_source_id(request, explicit_source_id)
    return resolve_request_clinical_source_id(request, explicit_source_id)


def _read_roster_snapshot(
    request: Request,
    source_id: str,
    ref: Optional[CaseRef] = None,
    evaluation_cutoff: Optional[str] = None,
    *,
    raise_on_error: bool = False,
) -> Optional[Mapping[str, Any]]:
    reader = get_effective_running_roster_reader(request)
    is_inpatient_adapter = bool(
        isinstance(reader, InpatientRosterAdapter)
        or getattr(reader, "is_inpatient_roster_adapter", False)
    )
    inpatient_mode = is_inpatient_adapter or is_inpatient_roster_adapter_enabled()
    if reader is None:
        if inpatient_mode and raise_on_error:
            raise InpatientRosterAdapterError(
                "inpatient_roster_reader_unregistered",
                "独立在院数据源只读适配器尚未就绪，未回退出院库",
                status_code=503,
            )
        return None
    try:
        sig = inspect.signature(reader)
        params = list(sig.parameters.values())
        param_names = {p.name for p in params}
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        param_count = len(params)
    except Exception:
        param_names = set()
        has_var_kw = False
        param_count = 2

    try:
        extra_kw: dict[str, Any] = {}
        if evaluation_cutoff:
            if "evaluation_cutoff" in param_names or has_var_kw:
                extra_kw["evaluation_cutoff"] = evaluation_cutoff
            elif "as_of" in param_names:
                extra_kw["as_of"] = evaluation_cutoff
        if ref is not None:
            return reader(source_id, ref, **extra_kw) if extra_kw else reader(source_id, ref)
        if param_count <= 1 and not extra_kw:
            return reader(source_id)
        try:
            return reader(source_id, None, **extra_kw) if extra_kw else reader(source_id, None)
        except TypeError:
            return reader(source_id)
    except InpatientRosterAdapterError:
        logger.warning("独立在院数据源读取不可用 source_id=%s", source_id)
        if raise_on_error:
            raise
        return None
    except Exception:
        logger.warning("running_roster_reader 读取失败 source_id=%s", source_id, exc_info=True)
        if raise_on_error:
            raise
        return None


def _read_roster_snapshot_with_status(
    request: Request,
    source_id: str,
    ref: Optional[CaseRef] = None,
    evaluation_cutoff: Optional[str] = None,
    *,
    raise_on_error: bool = False,
) -> tuple[Optional[Mapping[str, Any]], dict[str, Any]]:
    reader = get_effective_running_roster_reader(request)
    is_inpatient_adapter = bool(
        isinstance(reader, InpatientRosterAdapter)
        or getattr(reader, "is_inpatient_roster_adapter", False)
    )
    inpatient_mode = is_inpatient_adapter or is_inpatient_roster_adapter_enabled()
    status_meta: dict[str, Any] = {
        "inpatient_adapter_mode": inpatient_mode,
        "inpatient_source_status": "unconfigured" if reader is None else "available",
        "source_unavailable": False,
        "source_error_code": None,
        "source_error_message": None,
        "inpatient_batch_id": None,
        "inpatient_observed_at": None,
        "inpatient_sha256": None,
    }
    try:
        snap = _read_roster_snapshot(
            request,
            source_id,
            ref,
            evaluation_cutoff,
            raise_on_error=True,
        )
    except InpatientRosterAdapterError as exc:
        status_meta["inpatient_source_status"] = (
            "no_frozen_snapshot"
            if exc.code == "inpatient_roster_no_frozen_snapshot"
            else "unavailable"
        )
        status_meta["source_unavailable"] = True
        status_meta["source_error_code"] = exc.code
        status_meta["source_error_message"] = exc.user_message
        if raise_on_error:
            raise
        return None, status_meta
    except Exception:
        if inpatient_mode:
            status_meta["inpatient_source_status"] = "unavailable"
            status_meta["source_unavailable"] = True
            status_meta["source_error_code"] = "inpatient_roster_read_failed"
            status_meta["source_error_message"] = "独立在院数据源读取失败，未回退出院库"
        if raise_on_error:
            raise
        return None, status_meta

    if isinstance(snap, Mapping):
        status_meta["inpatient_source_status"] = "available"
        status_meta["inpatient_batch_id"] = _safe_str(snap.get("batch_id")) or None
        status_meta["inpatient_observed_at"] = _safe_str(snap.get("observed_at")) or None
        status_meta["inpatient_sha256"] = _safe_str(snap.get("sha256")) or None
    elif inpatient_mode:
        status_meta["inpatient_source_status"] = "unavailable"
        status_meta["source_unavailable"] = True
        status_meta["source_error_code"] = "inpatient_roster_empty_response"
        status_meta["source_error_message"] = "独立在院数据源未返回有效封存快照，未回退出院库"
    return snap, status_meta


def _parse_datetime(raw: Any) -> Optional[datetime]:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=_SHANGHAI)
    text = _safe_str(raw)
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=_SHANGHAI)
    except ValueError:
        try:
            d = date.fromisoformat(text[:10])
            return datetime(d.year, d.month, d.day, tzinfo=_SHANGHAI)
        except ValueError:
            return None


def _compute_los_days(admission_raw: Any, cutoff_raw: Any) -> Optional[int]:
    adm_dt = _parse_datetime(admission_raw)
    if adm_dt is None:
        return None
    ref_dt = _parse_datetime(cutoff_raw) or datetime.now(_SHANGHAI)
    delta_days = (ref_dt.astimezone(_SHANGHAI).date() - adm_dt.astimezone(_SHANGHAI).date()).days
    return max(0, delta_days)


def _normalize_roster_row(
    row: Mapping[str, Any],
    *,
    source_id: str,
    as_of: str,
) -> dict[str, Any]:
    iid = _safe_str(row.get("institute_id"))
    pid = _safe_str(row.get("patient_id"))
    vid = _safe_str(row.get("visit_id"))
    status = _safe_str(row.get("status") or row.get("roster_status"), default="HIGH").upper()
    verified_inpatient = bool(row.get("verified_inpatient") is True or status == "VERIFIED")
    is_trial = bool(row.get("is_trial")) if "is_trial" in row else (not verified_inpatient)
    bed_reliable = bool(row.get("bed_reliable") is True)
    raw_bed = _safe_str(row.get("bed_no"))
    bed_no = raw_bed if (bed_reliable and raw_bed) else None
    adm_dt = _safe_str(row.get("admission_datetime") or row.get("admission_at"))
    adm_date = _safe_str(row.get("admission_date")) or (adm_dt[:10] if len(adm_dt) >= 10 else "")
    los_days = row.get("los_days")
    if los_days is None:
        los_days = _compute_los_days(adm_dt or adm_date, as_of)

    return {
        "record_key": f"{iid}|{pid}|{vid}",
        "institute_id": iid,
        "patient_id": pid,
        "visit_id": vid,
        "source_id": _safe_str(row.get("source_id"), default=source_id),
        "bed_no": bed_no,
        "bed_reliable": bed_reliable,
        "patient_name": _safe_str(row.get("patient_name"), default=f"患者{pid[-4:]}" if pid else ""),
        "sex": _safe_str(row.get("sex")),
        "age": row.get("age"),
        "inpat_no": _safe_str(row.get("inpat_no") or row.get("admission_no") or vid),
        "department": _safe_str(row.get("department") or row.get("dept_name")),
        "department_confidence": _safe_str(
            row.get("department_confidence"),
            default="high" if _safe_str(row.get("department") or row.get("dept_name")) else "unknown",
        ),
        "attending_doctor": _safe_str(row.get("attending_doctor") or row.get("doctor_name")),
        "admission_date": adm_date or None,
        "admission_datetime": adm_dt or None,
        "los_days": int(los_days) if isinstance(los_days, (int, float)) else None,
        "roster_status": status,
        "verified_inpatient": verified_inpatient,
        "is_trial": is_trial,
        "latest_qc_time": _safe_str(row.get("latest_qc_time")) or None,
        "evaluation_cutoff": _safe_str(row.get("evaluation_cutoff") or as_of) or None,
        "qc_status": _safe_str(row.get("qc_status"), default="not_run"),
        "current_issue_count": int(row.get("current_issue_count") or 0),
        "new_issue_count": int(row.get("new_issue_count") or 0),
        "persisting_issue_count": int(row.get("persisting_issue_count") or 0),
        "rectified_issue_count": int(row.get("rectified_issue_count") or 0),
        "cumulative_rectified_issue_count": int(
            row.get("cumulative_rectified_issue_count") or row.get("rectified_issue_count") or 0
        ),
        "unverifiable_issue_count": int(row.get("unverifiable_issue_count") or 0),
        "abnormal_count": int(row.get("abnormal_count") or 0),
        "data_gap_count": int(row.get("data_gap_rule_count") or row.get("data_gap_count") or 0),
        "manual_review_count": int(row.get("manual_review_rule_count") or row.get("manual_review_count") or 0),
        "technical_error_count": int(row.get("technical_error_rule_count") or row.get("technical_error_count") or 0),
        "abnormal_reason": _safe_str(row.get("abnormal_reason")) or None,
        "has_material_gap": bool(
            int(row.get("data_gap_rule_count") or row.get("data_gap_count") or 0) > 0
            or int(row.get("unverifiable_issue_count") or 0) > 0
        ),
        "is_clean_pass": False,
        "latest_job_id": _safe_str(row.get("latest_job_id")) or None,
        "latest_envelope_id": _safe_str(row.get("latest_envelope_id")) or None,
        "rule_ids_with_issues": list(row.get("rule_ids_with_issues") or []),
    }


def _load_cdm_inpatients(
    source_id: str,
    *,
    institute_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """兜底读取 CDM 在院病历（无默认入院日期截断，保障长期住院患者可见）。"""
    try:
        from ..services.qc_workspace.record_repository import RecordRepository

        repo = RecordRepository(session_factory=_session_factory())
        records = repo.collect_records(
            scope="running",
            department=None,
            doctor=None,
            date_field="admission",
            start_date=None,
            end_date=None,
            keyword=None,
            institute_id=institute_id,
        )
    except Exception:
        return []

    now_iso = datetime.now(_SHANGHAI).replace(microsecond=0).isoformat()
    results: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        iid = _safe_str(rec.get("institute_id"))
        pid = _safe_str(rec.get("patient_id"))
        vid = _safe_str(rec.get("visit_id") or rec.get("record_id"))
        if not (iid and pid and vid):
            continue
        verified = rec.get("qc_scene_reason") == "verified_inpatient_state"
        raw_status = "VERIFIED" if verified else "HIGH"
        if rec.get("qc_discharge_datetime") or rec.get("qc_scope") == "final":
            raw_status = "OUT"
        elif rec.get("qc_discharge_time_status") == "conflict":
            raw_status = "CONFLICT"
        bed_raw = _safe_str(rec.get("bed_no"))
        bed_reliable = bool(rec.get("bed_reliable") is True)
        adm_dt = _safe_str(rec.get("qc_admission_datetime") or rec.get("admission_datetime") or rec.get("admission_date"))
        results.append(
            _normalize_roster_row(
                {
                    "institute_id": iid,
                    "patient_id": pid,
                    "visit_id": vid,
                    "bed_no": bed_raw if bed_reliable else None,
                    "bed_reliable": bed_reliable,
                    "patient_name": _safe_str(rec.get("patient_name")),
                    "sex": _safe_str(rec.get("sex") or rec.get("gender")),
                    "age": rec.get("age"),
                    "inpat_no": _safe_str(rec.get("inpat_no") or rec.get("admission_no") or vid),
                    "department": _safe_str(rec.get("department") or rec.get("admission_dept_name")),
                    "department_confidence": "high" if _safe_str(rec.get("department") or rec.get("admission_dept_name")) else "unknown",
                    "attending_doctor": _safe_str(rec.get("attending_doctor") or rec.get("doctor")),
                    "admission_date": _safe_str(rec.get("admission_date")) or (adm_dt[:10] if len(adm_dt) >= 10 else ""),
                    "admission_datetime": adm_dt,
                    "roster_status": raw_status,
                    "verified_inpatient": verified,
                    "is_trial": not verified,
                },
                source_id=source_id,
                as_of=now_iso,
            )
        )
    return results


def _resolve_schedule_summary(
    request: Request,
    *,
    institute_id: Optional[str] = None,
    actor_id: Optional[str] = None,
    can_edit: bool = False,
    readonly_reason: Optional[str] = None,
) -> dict[str, Any]:
    store = _schedule_store(request)
    scheduler_enabled = bool(get_settings().QC_DAILY_SCHEDULER_ENABLED)
    default_resp = {
        "plan_id": None,
        "revision": 0,
        "enabled": False,
        "timezone": DEFAULT_RUNNING_TIMEZONE,
        "evaluation_cutoff_time": DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME,
        "run_time": DEFAULT_RUNNING_RUN_TIME,
        "next_due": None,
        "last_run_status": None,
        "last_job_id": None,
        "scheduler_enabled": scheduler_enabled,
        "can_edit": can_edit,
        "readonly_reason": None if can_edit else readonly_reason,
        "institute_id": institute_id or "",
        "rule_set_key": DEFAULT_RUNNING_RULE_SET_KEY,
        "max_records": RUNNING_BATCH_MAX_RECORDS,
    }
    if store is None:
        return default_resp
    try:
        row = store.find_running_plan(
            institute_id=institute_id or None,
            owner_id=actor_id,
            all_owners=True,
        )
    except Exception:
        return default_resp
    if row is None:
        return default_resp
    projected = daily_qc_service.project_plan(row)
    return {
        "plan_id": projected.get("id"),
        "revision": int(projected.get("revision") or 1),
        "enabled": bool(projected.get("enabled")),
        "timezone": _safe_str(projected.get("timezone"), default=DEFAULT_RUNNING_TIMEZONE),
        "evaluation_cutoff_time": _safe_str(
            projected.get("evaluation_cutoff_time"),
            default=DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME,
        ),
        "run_time": _safe_str(
            projected.get("run_time") or projected.get("time_of_day"),
            default=DEFAULT_RUNNING_RUN_TIME,
        ),
        "next_due": projected.get("next_run_at"),
        "last_run_status": projected.get("last_status"),
        "last_job_id": projected.get("last_job_id"),
        "scheduler_enabled": scheduler_enabled,
        "can_edit": can_edit,
        "readonly_reason": None if can_edit else readonly_reason,
        "institute_id": _safe_str(projected.get("institute_id")),
        "rule_set_key": _safe_str(
            projected.get("rule_set_key"), default=DEFAULT_RUNNING_RULE_SET_KEY
        ),
        "max_records": int(projected.get("max_records") or RUNNING_BATCH_MAX_RECORDS),
    }


def _build_merged_records_dataset(
    request: Request,
    *,
    source_id: str,
    qc_date: Optional[str],
    actor: Mapping[str, Any],
    case_scope: DepartmentCaseScope | DoctorCaseScope | None,
    restricted_viewer: bool,
    manual_scope_keys: Optional[set[tuple[str, str, str]]] = None,
) -> dict[str, Any]:
    """合并授权在院底册快照、每日运行账本与跨日追踪，输出一致的运行质控视图。"""
    tracking = _tracking_service(request)
    inst_filter = None if actor.get("is_global_institute") else (_safe_str(actor.get("institute_id")) or None)

    # R4-P1：先按机构、业务日期与正式任务类型（trigger_mode=scheduled）确定权威有效正式批次，
    # 再按已确定的目标日期拉取同日手动补充复查，彻底杜绝大量手动复查把凌晨正式批次挤出窗口。
    scheduled_runs = tracking.list_daily_runs(
        source_id=source_id,
        institute_id=inst_filter,
        trigger_mode="scheduled",
        limit=200,
    )
    runs_by_id: dict[str, dict[str, Any]] = {
        _safe_str(r.get("id")): r for r in scheduled_runs if _safe_str(r.get("id"))
    }
    if qc_date:
        exact_sched_runs = tracking.list_daily_runs(
            source_id=source_id,
            institute_id=inst_filter,
            qc_date=qc_date,
            trigger_mode="scheduled",
            limit=500,
        )
        for r in exact_sched_runs:
            rid = _safe_str(r.get("id"))
            if rid and rid not in runs_by_id:
                runs_by_id[rid] = r

    # 仅在全库尚无任何凌晨定时记录时（如纯手动试跑场景 T15），回退读取手动批次以支持日期发现
    if not runs_by_id:
        fallback_manual_recent = tracking.list_daily_runs(
            source_id=source_id,
            institute_id=inst_filter,
            qc_date=qc_date,
            trigger_mode="manual",
            limit=60,
        )
        for r in fallback_manual_recent:
            rid = _safe_str(r.get("id"))
            if rid and rid not in runs_by_id:
                runs_by_id[rid] = r

    prelim_selection = resolve_daily_batch_selection(
        list(runs_by_id.values()),
        source_id=source_id,
        institute_id=inst_filter,
        qc_date=qc_date,
    )
    resolved_target_date = qc_date or prelim_selection.qc_date
    if resolved_target_date:
        target_date_manual_runs = tracking.list_daily_runs(
            source_id=source_id,
            institute_id=inst_filter,
            qc_date=resolved_target_date,
            trigger_mode="manual",
            limit=500,
        )
        for r in target_date_manual_runs:
            rid = _safe_str(r.get("id"))
            if rid and rid not in runs_by_id:
                runs_by_id[rid] = r
    all_runs = list(runs_by_id.values())

    # A1：统一委托 running_qc_batch_policy（底层复用 running_qc_analytics.select_official_daily_batches）
    batch_selection = resolve_daily_batch_selection(
        all_runs,
        source_id=source_id,
        institute_id=inst_filter,
        qc_date=qc_date,
    )
    available_dates = list(batch_selection.available_dates)
    official_runs_by_institute = dict(batch_selection.official_runs_by_institute)
    selected_run: Optional[dict[str, Any]] = batch_selection.primary_official_run
    has_official_daily_batch = batch_selection.has_official_daily_batch
    manual_runs_for_date = list(batch_selection.all_manual_runs_for_date)

    is_restricted_scope = isinstance(case_scope, (DepartmentCaseScope, DoctorCaseScope))
    inpatient_adapter_active = (
        get_active_inpatient_roster_adapter(request) is not None
        or is_inpatient_roster_adapter_enabled()
    )
    roster_query_cutoff: Optional[str] = None
    if inpatient_adapter_active:
        target_roster_day = (
            qc_date
            or batch_selection.qc_date
            or datetime.now(_SHANGHAI).date().isoformat()
        )
        roster_query_cutoff = f"{target_roster_day}T00:00:00+08:00"

    if not qc_date and is_restricted_scope:
        try:
            roster_snapshot, roster_status_meta = _read_roster_snapshot_with_status(
                request,
                source_id,
                None,
                roster_query_cutoff,
                raise_on_error=True,
            )
        except InpatientRosterAdapterError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail="权威在院底册读取失败，已拒绝受限实时访问",
            ) from exc
        except Exception:
            raise HTTPException(
                status_code=503,
                detail="权威在院底册读取失败，已拒绝受限实时访问",
            )
        if not isinstance(roster_snapshot, Mapping):
            raise HTTPException(
                status_code=503,
                detail="权威在院底册不可用，已拒绝受限实时访问",
            )
    else:
        roster_snapshot, roster_status_meta = _read_roster_snapshot_with_status(
            request,
            source_id,
            None,
            roster_query_cutoff,
        )
    snapshot_as_of = _safe_str((roster_snapshot or {}).get("as_of"))
    snapshot_date = snapshot_as_of[:10] if len(snapshot_as_of) >= 10 else ""
    fallback_manual_run = manual_runs_for_date[0] if (not has_official_daily_batch and manual_runs_for_date) else None
    effective_qc_date = (
        qc_date
        or batch_selection.qc_date
        or (snapshot_date or None)
        or datetime.now(_SHANGHAI).date().isoformat()
    )
    anchor_meta_run = selected_run or fallback_manual_run
    evaluation_cutoff = (
        (anchor_meta_run.get("evaluation_cutoff") if anchor_meta_run else None)
        or (
            snapshot_as_of
            if snapshot_as_of and (not qc_date or snapshot_date == effective_qc_date)
            else None
        )
        or f"{effective_qc_date}T00:00:00+08:00"
    )
    data_cutoff_time = (
        (anchor_meta_run.get("data_cutoff_time") if anchor_meta_run else None)
        or (
            snapshot_as_of
            if snapshot_as_of and (not qc_date or snapshot_date == effective_qc_date)
            else None
        )
        or evaluation_cutoff
    )
    latest_anchor_date = (
        batch_selection.available_official_dates[0]
        if batch_selection.available_official_dates
        else (available_dates[0] if available_dates else None)
    )
    is_historical_date_query = bool(
        qc_date
        and (
            (latest_anchor_date and qc_date < latest_anchor_date)
            or (snapshot_date and qc_date < snapshot_date)
        )
    )
    has_matching_snapshot_date = bool(qc_date and snapshot_date and snapshot_date == qc_date)

    records_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    frozen_case_keys: set[tuple[str, str, str]] = set()
    frozen_run_by_case_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    cohort_changed_keys: set[tuple[str, str, str]] = set()

    # 1. 优先载入选定运行日各机构唯一正式批次的冻结病例快照（支持多机构同日各自保留 T14）
    if official_runs_by_institute:
        for inst_run in official_runs_by_institute.values():
            if not isinstance(inst_run.get("summary"), Mapping):
                continue
            run_qc_date = _safe_str(inst_run.get("qc_date"), default=effective_qc_date)
            run_id = _safe_str(inst_run.get("id")) or None
            run_batch_job_id = _safe_str(inst_run.get("batch_job_id")) or None
            run_cutoff = _safe_str(inst_run.get("evaluation_cutoff"), default=evaluation_cutoff)
            for raw_case in inst_run["summary"].get("case_snapshots") or []:
                if not isinstance(raw_case, Mapping):
                    continue
                item = _normalize_roster_row(
                    raw_case,
                    source_id=source_id,
                    as_of=run_cutoff,
                )
                item["qc_date"] = run_qc_date
                item["run_id"] = run_id
                item["is_official_batch"] = True
                if not item.get("latest_job_id") and run_batch_job_id:
                    item["latest_job_id"] = run_batch_job_id
                key = (item["institute_id"], item["patient_id"], item["visit_id"])
                if all(key):
                    records_by_key[key] = item
                    frozen_case_keys.add(key)
                    frozen_run_by_case_key[key] = inst_run
    elif qc_date and manual_runs_for_date:
        # T15：仅有手动复查无凌晨定时任务的日期，绝不伪装为正式日批（has_official_daily_batch=False），
        # 显式查询该日期时仅保留手动复查病历供核查，不混入未来日新入院病历。
        for m_run in manual_runs_for_date:
            if not isinstance(m_run.get("summary"), Mapping):
                continue
            run_qc_date = _safe_str(m_run.get("qc_date"), default=effective_qc_date)
            run_id = _safe_str(m_run.get("id")) or None
            run_batch_job_id = _safe_str(m_run.get("batch_job_id")) or None
            run_cutoff = _safe_str(m_run.get("evaluation_cutoff"), default=evaluation_cutoff)
            for raw_case in m_run["summary"].get("case_snapshots") or []:
                if not isinstance(raw_case, Mapping):
                    continue
                item = _normalize_roster_row(
                    raw_case,
                    source_id=source_id,
                    as_of=run_cutoff,
                )
                item["qc_date"] = run_qc_date
                item["run_id"] = run_id
                item["is_official_batch"] = False
                if not item.get("latest_job_id") and run_batch_job_id:
                    item["latest_job_id"] = run_batch_job_id
                key = (item["institute_id"], item["patient_id"], item["visit_id"])
                if all(key) and key not in records_by_key:
                    records_by_key[key] = item
                    frozen_case_keys.add(key)
                    frozen_run_by_case_key[key] = m_run

    # 2. 合并在线授权底册快照（历史日期查询或指定日期无对应批次且快照日期不匹配时，严禁混入其他日期患者）
    live_roster_active = isinstance(roster_snapshot, Mapping) and isinstance(
        roster_snapshot.get("rows"), Sequence
    )
    allow_live_roster_merge = live_roster_active and (
        not qc_date or has_matching_snapshot_date or selected_run is not None
    )
    live_roster_keys: set[tuple[str, str, str]] = set()
    if allow_live_roster_merge:
        cutoff_dt_bound: Optional[datetime] = None
        try:
            cutoff_dt_bound = datetime.fromisoformat(evaluation_cutoff.replace("Z", "+00:00"))
            if cutoff_dt_bound.tzinfo is None:
                cutoff_dt_bound = cutoff_dt_bound.replace(tzinfo=_SHANGHAI)
            cutoff_dt_bound = cutoff_dt_bound.astimezone(_SHANGHAI)
        except ValueError:
            cutoff_dt_bound = None
        has_frozen_run_cases = bool(records_by_key and (is_historical_date_query or bool(qc_date)))
        for raw_row in roster_snapshot["rows"]:
            if not isinstance(raw_row, Mapping):
                continue
            item = _normalize_roster_row(
                raw_row,
                source_id=source_id,
                as_of=evaluation_cutoff if is_historical_date_query else (snapshot_as_of or evaluation_cutoff),
            )
            key = (item["institute_id"], item["patient_id"], item["visit_id"])
            if not all(key):
                continue
            live_roster_keys.add(key)
            # 过滤在选定评价截面之后才入院的患者（杜绝历史日出现未来新入院患者）
            adm_raw = _safe_str(raw_row.get("admission_at") or raw_row.get("admission_datetime") or item.get("admission_datetime"))
            if cutoff_dt_bound is not None and adm_raw:
                try:
                    adm_dt = datetime.fromisoformat(adm_raw.replace("Z", "+00:00"))
                    if adm_dt.tzinfo is None:
                        adm_dt = adm_dt.replace(tzinfo=_SHANGHAI)
                    if adm_dt.astimezone(_SHANGHAI) > cutoff_dt_bound:
                        continue
                except ValueError:
                    pass
            if key not in records_by_key:
                if has_frozen_run_cases or (qc_date and not has_matching_snapshot_date):
                    continue
                records_by_key[key] = item
            else:
                existing = records_by_key[key]
                # 非历史日期查询（当前实时视图）时，必须以在线权威底册快照的当前归属与在院状态为准，
                # 严禁保留凌晨旧批次科室导致转科后原科室仍可越权读取新科室缺陷（归属不明时亦不得沿用旧科室）；
                # 当患者队列身份（试评 <-> 正式）发生变化时，清空旧队列残留计数与完成标记，交由下方同队列追踪重算。
                if not qc_date and not is_historical_date_query:
                    cohort_changed = bool(existing.get("is_trial")) != bool(item.get("is_trial"))
                    existing["department"] = item["department"]
                    existing["department_confidence"] = item["department_confidence"]
                    existing["attending_doctor"] = item["attending_doctor"]
                    existing["roster_status"] = item["roster_status"]
                    existing["verified_inpatient"] = item["verified_inpatient"]
                    existing["is_trial"] = item["is_trial"]
                    existing["bed_reliable"] = item["bed_reliable"]
                    existing["bed_no"] = item["bed_no"]
                    if cohort_changed:
                        cohort_changed_keys.add(key)
                        existing["qc_status"] = "not_run"
                        existing["new_issue_count"] = 0
                        existing["persisting_issue_count"] = 0
                        existing["rectified_issue_count"] = 0
                        existing["cumulative_rectified_issue_count"] = 0
                        existing["unverifiable_issue_count"] = 0
                        existing["current_issue_count"] = 0
                        existing["abnormal_count"] = 0
                        existing["data_gap_count"] = 0
                        existing["manual_review_count"] = 0
                        existing["technical_error_count"] = 0
                        existing["abnormal_reason"] = None
                        existing["has_material_gap"] = False
                        existing["is_clean_pass"] = False
                        existing["rule_ids_with_issues"] = []
                        existing["latest_qc_time"] = None
                        existing["latest_job_id"] = None
                        existing["latest_envelope_id"] = None
                    for meta_field in (
                        "patient_name",
                        "sex",
                        "age",
                        "inpat_no",
                        "admission_date",
                        "admission_datetime",
                        "los_days",
                    ):
                        if item.get(meta_field) not in (None, ""):
                            existing[meta_field] = item[meta_field]
                else:
                    for meta_field in (
                        "bed_no",
                        "bed_reliable",
                        "patient_name",
                        "sex",
                        "age",
                        "inpat_no",
                        "department",
                        "department_confidence",
                        "attending_doctor",
                        "admission_date",
                        "admission_datetime",
                        "los_days",
                    ):
                        if not existing.get(meta_field) and item.get(meta_field) is not None:
                            existing[meta_field] = item[meta_field]

    # 当前实时视图下，若在线权威底册已返回但某凌晨快照病例已不在其中（归属不明/已缺失），
    # 严禁继续沿用旧批次科室或医生归属对受限科室/医生放行
    if live_roster_active and not qc_date and not is_historical_date_query:
        for key in frozen_case_keys:
            if key not in live_roster_keys and key in records_by_key:
                records_by_key[key]["department"] = ""
                records_by_key[key]["department_confidence"] = "unknown"
                records_by_key[key]["attending_doctor"] = ""

    # 3. 启用独立在院适配器时，严禁静默回退出院 CDM（_load_cdm_inpatients）；
    # 仅在未启用独立在院适配器的兼容模式、且未指定具体历史/目标日期且既无运行快照又无在线底册时才兜底。
    if (
        not inpatient_adapter_active
        and not records_by_key
        and not qc_date
        and not is_historical_date_query
    ):
        for item in _load_cdm_inpatients(source_id, institute_id=inst_filter):
            key = (item["institute_id"], item["patient_id"], item["visit_id"])
            if all(key):
                records_by_key[key] = item

    # 4. 叠加跨日整改追踪计数（按三坐标精准关联；指定 qc_date 时绝不从其他日期追踪伪造当日名单）
    tracks = tracking.list_tracks_for_scope(
        source_id=source_id,
        institute_id=inst_filter,
    )
    has_live_or_frozen_roster = bool(records_by_key) or bool(
        isinstance(roster_snapshot, Mapping) and roster_snapshot.get("rows")
    )
    tracks_by_case: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for tr in tracks:
        key = (tr["institute_id"], tr["patient_id"], tr["visit_id"])
        tracks_by_case.setdefault(key, []).append(tr)
        if (
            key not in records_by_key
            and not qc_date
            and not has_live_or_frozen_roster
        ):
            records_by_key[key] = _normalize_roster_row(
                {
                    "institute_id": tr["institute_id"],
                    "patient_id": tr["patient_id"],
                    "visit_id": tr["visit_id"],
                    "department": tr.get("department"),
                    "attending_doctor": tr.get("attending_doctor"),
                    "roster_status": "HIGH" if tr.get("is_trial") else "VERIFIED",
                    "verified_inpatient": not bool(tr.get("is_trial")),
                    "is_trial": bool(tr.get("is_trial")),
                    "latest_qc_time": tr.get("last_checked_at"),
                    "evaluation_cutoff": evaluation_cutoff,
                    "qc_status": "completed",
                    "latest_job_id": tr.get("latest_job_id"),
                    "latest_envelope_id": tr.get("latest_envelope_id"),
                },
                source_id=source_id,
                as_of=evaluation_cutoff,
            )

    # A3：严格分离同日手动复查「最近尝试（含失败）」与「最近有效复查（仅 qc_status == completed）」
    # 失败尝试绝不覆盖前一次有效复查结果（T03/T08），部分失败批次逐病例判定（T16），且绝不改动当日正式冻结计数（T07）。
    same_day_latest_attempt_by_case: dict[
        tuple[str, str, str, bool], tuple[dict[str, Any], dict[str, Any]]
    ] = {}
    same_day_valid_recheck_by_case: dict[
        tuple[str, str, str, bool], tuple[dict[str, Any], dict[str, Any]]
    ] = {}
    for m_run in manual_runs_for_date:
        m_summary = m_run.get("summary") if isinstance(m_run.get("summary"), Mapping) else {}
        for raw_m_case in m_summary.get("case_snapshots") or []:
            if not isinstance(raw_m_case, Mapping):
                continue
            m_key = (
                _safe_str(raw_m_case.get("institute_id")),
                _safe_str(raw_m_case.get("patient_id")),
                _safe_str(raw_m_case.get("visit_id")),
                bool(raw_m_case.get("is_trial")),
            )
            if not all(m_key[:3]):
                continue
            if isinstance(case_scope, DepartmentCaseScope):
                m_dept = _safe_str(raw_m_case.get("department"))
                if not m_dept or _normalize_dept(m_dept) != _normalize_dept(
                    case_scope.normalized_department()
                ):
                    continue
            case_exec_st = _safe_str(
                raw_m_case.get("qc_status")
                or raw_m_case.get("qc_execution_status")
                or m_run.get("task_status"),
                default="failed",
            ).lower()
            if m_key not in same_day_latest_attempt_by_case:
                same_day_latest_attempt_by_case[m_key] = (dict(raw_m_case), m_run)
            if case_exec_st == "completed" and m_key not in same_day_valid_recheck_by_case:
                same_day_valid_recheck_by_case[m_key] = (dict(raw_m_case), m_run)

    authorized_records: list[dict[str, Any]] = []
    for key, rec in records_by_key.items():
        if not _case_allowed_for_actor(rec, actor=actor, case_scope=case_scope):
            continue
        case_official_run = official_runs_by_institute.get(key[0])
        case_official_finished_dt = (
            _parse_iso_dt_shanghai(
                case_official_run.get("finished_at") or case_official_run.get("updated_at")
            )
            if case_official_run is not None
            else None
        )
        same_cohort_tracks = [
            t
            for t in tracks_by_case.get(key, [])
            if bool(t.get("is_trial")) == bool(rec.get("is_trial"))
            and (
                not isinstance(case_scope, DepartmentCaseScope)
                or not _safe_str(t.get("department"))
                or _normalize_dept(t.get("department"))
                == _normalize_dept(case_scope.normalized_department())
            )
        ]

        # 每日冻结统计口径统一：只要选定质控日存在冻结快照（且队列身份未变），
        # 默认进入（qc_date=None）与显式指定同日（qc_date=effective_qc_date）均严格沿用该日冻结计数；
        # 同日手动复查结果统一在独立字段 latest_recheck_attempt / latest_valid_recheck 中展示，绝不篡改冻结主口径。
        preserve_frozen_counts = bool(
            key in frozen_case_keys
            and key not in cohort_changed_keys
            and (case_official_run is not None or key in frozen_run_by_case_key)
        )
        case_tracks = [] if preserve_frozen_counts else same_cohort_tracks
        if case_tracks:
            new_cnt = sum(1 for t in case_tracks if t["track_status"] == "new")
            persisting_cnt = sum(1 for t in case_tracks if t["track_status"] == "persisting")
            rectified_cnt = sum(
                1 for t in case_tracks if _is_track_rectified_on_date(t, effective_qc_date)
            )
            cumulative_rectified_cnt = sum(
                1 for t in case_tracks if _is_track_rectified_on_or_before(t, effective_qc_date)
            )
            unverifiable_cnt = sum(1 for t in case_tracks if t["track_status"] == "unverifiable")
            open_rule_ids = sorted(
                {
                    t["rule_id"]
                    for t in case_tracks
                    if t["track_status"] in {"new", "persisting"}
                }
            )
            rec["new_issue_count"] = new_cnt
            rec["persisting_issue_count"] = persisting_cnt
            rec["rectified_issue_count"] = rectified_cnt
            rec["cumulative_rectified_issue_count"] = max(rectified_cnt, cumulative_rectified_cnt)
            rec["unverifiable_issue_count"] = unverifiable_cnt
            rec["current_issue_count"] = new_cnt + persisting_cnt
            rec["rule_ids_with_issues"] = open_rule_ids
            if not rec.get("latest_qc_time"):
                rec["latest_qc_time"] = max(
                    (t.get("last_checked_at") or "" for t in case_tracks), default=""
                ) or None
            if not rec.get("latest_job_id"):
                rec["latest_job_id"] = next(
                    (t.get("latest_job_id") for t in case_tracks if t.get("latest_job_id")),
                    None,
                )
            if not rec.get("latest_envelope_id"):
                rec["latest_envelope_id"] = next(
                    (t.get("latest_envelope_id") for t in case_tracks if t.get("latest_envelope_id")),
                    None,
                )
            if rec.get("qc_status") == "not_run":
                rec["qc_status"] = "completed"
        elif same_cohort_tracks:
            cum_rect = sum(
                1
                for t in same_cohort_tracks
                if _is_track_rectified_on_or_before(t, effective_qc_date)
            )
            rec["cumulative_rectified_issue_count"] = max(
                int(rec.get("rectified_issue_count") or 0), cum_rect
            )

        # A3：构建 latest_recheck_attempt（最近复查尝试）与 latest_valid_recheck（最近有效复查结果）
        cohort_case_key = (key[0], key[1], key[2], bool(rec.get("is_trial")))
        attempt_pair = same_day_latest_attempt_by_case.get(cohort_case_key)
        valid_pair = same_day_valid_recheck_by_case.get(cohort_case_key)

        latest_recheck_attempt: Optional[dict[str, Any]] = None
        if attempt_pair is not None:
            att_snap, att_run = attempt_pair
            att_status = _safe_str(
                att_snap.get("qc_status")
                or att_snap.get("qc_execution_status")
                or att_run.get("task_status"),
                default="failed",
            ).lower()
            if att_status not in {"completed", "partial_failed", "failed"}:
                att_status = "failed"
            att_time = (
                _safe_str(att_snap.get("latest_qc_time"))
                or _safe_str(att_run.get("finished_at") or att_run.get("updated_at") or att_run.get("started_at"))
                or None
            )
            att_job_id = (
                _safe_str(att_snap.get("latest_job_id"))
                or _safe_str(att_run.get("batch_job_id"))
                or None
            )
            att_err = _safe_str(att_snap.get("error_reason") or att_snap.get("abnormal_reason")) or None
            att_label = (
                "最近手动复查失败"
                if att_status == "failed"
                else (
                    "最近手动复查部分失败"
                    if att_status == "partial_failed"
                    else "最近手动复查已完成"
                )
            )
            latest_recheck_attempt = {
                "status": att_status,
                "attempted_at": att_time,
                "job_id": att_job_id,
                "run_id": _safe_str(att_run.get("id")) or None,
                "completed_count": 1 if att_status == "completed" else 0,
                "error_reason": None if restricted_viewer else att_err,
                "evaluated_rule_ids": list(att_snap.get("evaluated_rule_ids") or []),
                "status_label": att_label,
            }

        latest_valid_recheck: Optional[dict[str, Any]] = None
        newer_same_day_tracks = (
            [
                t
                for t in same_cohort_tracks
                if _safe_str(t.get("last_checked_date") or t.get("last_checked_at"))[:10]
                == effective_qc_date[:10]
                and case_official_finished_dt is not None
                and (
                    (t_dt := _parse_iso_dt_shanghai(t.get("last_checked_at"))) is not None
                    and t_dt > case_official_finished_dt + timedelta(seconds=1)
                )
            ]
            if (preserve_frozen_counts and case_official_run is not None and not is_historical_date_query)
            else []
        )
        # 仅当本病例存在 qc_status == "completed" 的手动复查（或无失败尝试记录但追踪被有效更新）时，才写入 latest_valid_recheck
        if valid_pair is not None or (attempt_pair is None and newer_same_day_tracks):
            valid_snap, valid_run = valid_pair if valid_pair is not None else ({}, {})
            if valid_pair is not None:
                # R4-P1：历史手动复查结论严格取该复查批次冻结快照，绝不因后续定时重跑或跨日任务改写历史复查结果
                r_new = int(valid_snap.get("new_issue_count") or 0)
                r_pers = int(valid_snap.get("persisting_issue_count") or 0)
                r_rect = int(valid_snap.get("rectified_issue_count") or 0)
                r_unver = int(valid_snap.get("unverifiable_issue_count") or 0)
                r_open = int(valid_snap.get("current_issue_count") or (r_new + r_pers))
            else:
                r_new = sum(1 for t in same_cohort_tracks if t["track_status"] == "new")
                r_pers = sum(1 for t in same_cohort_tracks if t["track_status"] == "persisting")
                r_rect = sum(
                    1 for t in same_cohort_tracks if _is_track_rectified_on_date(t, effective_qc_date)
                )
                r_unver = sum(1 for t in same_cohort_tracks if t["track_status"] == "unverifiable")
                r_open = r_new + r_pers
            r_raw_abn = (
                int(valid_snap.get("abnormal_count") or 0)
                + int(valid_snap.get("data_gap_rule_count") or valid_snap.get("data_gap_count") or 0)
                + int(valid_snap.get("manual_review_rule_count") or valid_snap.get("manual_review_count") or 0)
                + int(valid_snap.get("technical_error_rule_count") or valid_snap.get("technical_error_count") or 0)
            )
            r_time = (
                _safe_str(valid_snap.get("latest_qc_time"))
                or _safe_str(valid_run.get("finished_at") or valid_run.get("updated_at"))
                or max((_safe_str(t.get("last_checked_at")) for t in newer_same_day_tracks), default="")
                or None
            )
            r_job_id = (
                _safe_str(valid_snap.get("latest_job_id"))
                or _safe_str(valid_run.get("batch_job_id"))
                or next((_safe_str(t.get("latest_job_id")) for t in newer_same_day_tracks if t.get("latest_job_id")), "")
                or None
            )
            # S04/S05/S07 绝不得推导为合规或已闭环
            has_unconfirmed = bool(r_unver > 0 or r_raw_abn > 0)
            if r_open == 0 and r_rect > 0 and not has_unconfirmed:
                r_label = "手动复查已整改（当前无未闭环）"
            elif r_rect > 0:
                r_label = f"手动复查已整改 {r_rect} 项 · 仍存 {r_open} 项"
            elif r_open == 0 and has_unconfirmed:
                r_label = "手动复查完成（存在待核/未证实项）"
            elif r_open == 0:
                r_label = "手动复查完成（未见未闭环问题）"
            else:
                r_label = f"手动复查最新未闭环 {r_open} 项"
            latest_valid_recheck = {
                **rule_feedback(valid_snap, restricted=restricted_viewer),
                "has_update": True,
                "status": "completed",
                "qc_date": effective_qc_date,
                "rechecked_at": r_time,
                "job_id": r_job_id,
                "run_id": _safe_str(valid_run.get("id")) or None,
                "current_issue_count": r_open,
                "new_issue_count": r_new,
                "persisting_issue_count": r_pers,
                "rectified_issue_count": r_rect,
                "unverifiable_issue_count": 0 if restricted_viewer else r_unver,
                "has_unconfirmed_items": has_unconfirmed,
                "status_label": r_label,
            }

        # 兼容字段 latest_recheck_status：有有效复查时镜像有效复查；仅有失败尝试时明确标注失败（has_update=False），绝不伪造已复核
        latest_recheck_status: Optional[dict[str, Any]] = None
        if latest_valid_recheck is not None:
            latest_recheck_status = {
                **latest_valid_recheck,
                "latest_attempt_status": (
                    latest_recheck_attempt["status"]
                    if latest_recheck_attempt is not None
                    else "completed"
                ),
            }
        elif latest_recheck_attempt is not None:
            latest_recheck_status = {
                "has_update": False,
                "status": latest_recheck_attempt["status"],
                "qc_date": effective_qc_date,
                "attempted_at": latest_recheck_attempt["attempted_at"],
                "rechecked_at": None,
                "job_id": latest_recheck_attempt["job_id"],
                "completed_count": 0,
                "error_reason": latest_recheck_attempt["error_reason"],
                "status_label": latest_recheck_attempt["status_label"],
            }

        # 独立展示当前实时整改追踪状态（不覆盖当日冻结批次结论，也不改写历史复查冻结结论）
        current_tracking_status: Optional[dict[str, Any]] = None
        if same_cohort_tracks:
            live_new = sum(1 for t in same_cohort_tracks if t["track_status"] == "new")
            live_pers = sum(1 for t in same_cohort_tracks if t["track_status"] == "persisting")
            live_rect = sum(
                1 for t in same_cohort_tracks if _is_track_rectified_on_date(t, effective_qc_date)
            )
            live_unver = sum(1 for t in same_cohort_tracks if t["track_status"] == "unverifiable")
            live_open = live_new + live_pers
            live_checked_at = max(
                (_safe_str(t.get("last_checked_at")) for t in same_cohort_tracks),
                default="",
            ) or None
            if live_open == 0 and live_rect > 0 and live_unver == 0:
                live_label = "当前已整改（无未闭环问题）"
            elif live_rect > 0:
                live_label = f"当前已整改 {live_rect} 项 · 仍存 {live_open} 项"
            elif live_open == 0 and live_unver > 0:
                live_label = "当前存在待核/未证实项"
            elif live_open == 0:
                live_label = "当前无未闭环问题"
            else:
                live_label = f"当前未闭环 {live_open} 项"
            current_tracking_status = {
                "current_issue_count": live_open,
                "new_issue_count": live_new,
                "persisting_issue_count": live_pers,
                "rectified_issue_count": live_rect,
                "unverifiable_issue_count": 0 if restricted_viewer else live_unver,
                "last_checked_at": live_checked_at,
                "status_label": live_label,
            }

        rec["latest_recheck_attempt"] = latest_recheck_attempt
        rec["latest_valid_recheck"] = latest_valid_recheck
        rec["latest_recheck_status"] = latest_recheck_status
        rec["current_tracking_status"] = current_tracking_status

        # 执行状态、资料完整性与临床缺陷分离判定（必须在受限视角清零工程计数前计算）：
        # 仅完整执行、无确定问题且无资料待核/异常的病历才允许认定为正常无问题（is_clean_pass=True）
        raw_qc_status = _safe_str(rec.get("qc_status"), default="not_run").lower()
        raw_data_gap_cnt = int(rec.get("data_gap_count") or 0)
        raw_unverifiable_cnt = int(rec.get("unverifiable_issue_count") or 0)
        raw_abnormal_cnt = int(rec.get("abnormal_count") or 0)
        has_material_gap = bool(
            raw_data_gap_cnt > 0
            or raw_unverifiable_cnt > 0
            or (raw_qc_status == "completed" and raw_abnormal_cnt > 0)
        )
        is_clean_pass = bool(
            raw_qc_status == "completed"
            and int(rec.get("current_issue_count") or 0) == 0
            and not has_material_gap
            and raw_abnormal_cnt == 0
            and raw_unverifiable_cnt == 0
        )
        rec["has_material_gap"] = has_material_gap
        rec["is_clean_pass"] = is_clean_pass

        if restricted_viewer:
            rec["unverifiable_issue_count"] = 0
            rec["abnormal_count"] = 0
            rec["data_gap_count"] = 0
            rec["manual_review_count"] = 0
            rec["technical_error_count"] = 0
            rec["abnormal_reason"] = None

        if rec["bed_reliable"] is not True:
            rec["bed_no"] = None

        authorized_records.append(rec)

    if effective_qc_date and effective_qc_date not in available_dates:
        available_dates.insert(0, effective_qc_date)

    return {
        "qc_date": effective_qc_date,
        "evaluation_cutoff": evaluation_cutoff,
        "data_cutoff_time": data_cutoff_time,
        "selected_run": selected_run,
        "has_official_daily_batch": has_official_daily_batch,
        "official_runs_by_institute": official_runs_by_institute,
        "latest_scheduled_attempt": batch_selection.latest_scheduled_attempt,
        "has_failed_scheduled_retry": batch_selection.has_failed_scheduled_retry,
        "manual_runs_for_date": manual_runs_for_date,
        "frozen_case_keys": frozen_case_keys,
        "frozen_run_by_case_key": frozen_run_by_case_key,
        "available_dates": available_dates,
        "available_official_dates": list(batch_selection.available_official_dates),
        "records": authorized_records,
        "source_id": source_id,
        "source_unavailable": bool(roster_status_meta.get("source_unavailable")),
        "inpatient_source_status": roster_status_meta.get("inpatient_source_status"),
        "source_error_code": roster_status_meta.get("source_error_code"),
        "source_error_message": roster_status_meta.get("source_error_message"),
        "inpatient_batch_id": roster_status_meta.get("inpatient_batch_id"),
        "inpatient_observed_at": roster_status_meta.get("inpatient_observed_at"),
        "_manual_scope_index": (
            index_scheduled_scopes(scheduled_runs, source_id, manual_scope_keys) if manual_scope_keys else {}
        ),
    }


@router.get("/overview")
async def get_running_qc_overview(
    request: Request,
    source_id: Optional[str] = Query(default=None, max_length=64),
    qc_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    department: Optional[str] = Query(default=None, max_length=128),
    doctor: Optional[str] = Query(default=None, max_length=128),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    resolved_source = _resolve_running_source_id(request, source_id)
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=False
    )
    if isinstance(case_scope, DoctorCaseScope):
        case_scope.require_filters(department=department, doctor=doctor)
    elif isinstance(case_scope, DepartmentCaseScope) and department:
        if _normalize_dept(department) != _normalize_dept(case_scope.normalized_department()):
            raise HTTPException(status_code=403, detail="无权查看其他科室运行质控数据")

    dataset = await run_in_threadpool(
        _build_merged_records_dataset,
        request,
        source_id=resolved_source,
        qc_date=qc_date,
        actor=actor,
        case_scope=case_scope,
        restricted_viewer=restricted_viewer,
    )
    records = dataset["records"]
    if department:
        norm_d = _normalize_dept(department)
        records = [r for r in records if _normalize_dept(r.get("department")) == norm_d]
    if doctor:
        norm_doc = _safe_str(doctor)
        records = [r for r in records if _safe_str(r.get("attending_doctor")) == norm_doc]

    selected_run = dataset["selected_run"]
    enrolled = [
        r for r in records if _safe_str(r.get("roster_status")).upper() not in _BLOCKED_ROSTER_STATUSES
    ]
    confirmed_issue_cases = sum(1 for r in enrolled if int(r.get("current_issue_count") or 0) > 0)
    new_issues = sum(int(r.get("new_issue_count") or 0) for r in enrolled)
    persisting_issues = sum(int(r.get("persisting_issue_count") or 0) for r in enrolled)
    rectified_issues = sum(int(r.get("rectified_issue_count") or 0) for r in enrolled)
    cumulative_rectified_issues = sum(
        int(r.get("cumulative_rectified_issue_count") or r.get("rectified_issue_count") or 0)
        for r in enrolled
    )
    completed_cases = sum(1 for r in enrolled if _safe_str(r.get("qc_status")).lower() == "completed")
    partial_completed_cases = sum(
        1 for r in enrolled if _safe_str(r.get("qc_status")).lower() == "partial_failed"
    )
    failed_cases = sum(1 for r in enrolled if _safe_str(r.get("qc_status")).lower() == "failed")
    material_gap_cases = sum(1 for r in enrolled if bool(r.get("has_material_gap")))
    clean_cases = sum(1 for r in enrolled if bool(r.get("is_clean_pass")))
    unverifiable_issues = (
        0
        if restricted_viewer
        else sum(int(r.get("unverifiable_issue_count") or 0) for r in enrolled)
    )
    uncompleted_or_abnormal = (
        0
        if restricted_viewer
        else sum(
            int(r.get("abnormal_count") or 0)
            + (1 if r.get("qc_status") in {"failed", "partial_failed", "not_run"} else 0)
            for r in enrolled
        )
    )

    warnings: list[str] = []
    has_official_daily_batch = bool(dataset.get("has_official_daily_batch"))
    has_failed_scheduled_retry = bool(dataset.get("has_failed_scheduled_retry"))
    latest_scheduled_attempt = dataset.get("latest_scheduled_attempt")
    official_runs_by_inst = dataset.get("official_runs_by_institute") or {}
    if selected_run and isinstance(selected_run.get("data_warnings"), list):
        warnings.extend(str(w) for w in selected_run["data_warnings"] if w)
    if not has_official_daily_batch and dataset.get("manual_runs_for_date"):
        manual_only_msg = "当日凌晨自动质控未执行，仅有手动补充复查记录，不作为每日正式统计批次。"
        if manual_only_msg not in warnings:
            warnings.append(manual_only_msg)
    if has_failed_scheduled_retry:
        retry_msg = "当日最新一次定时重试失败，已保留原有效正式批次结果用于展示与统计。"
        if retry_msg not in warnings:
            warnings.append(retry_msg)
    if any(r.get("is_trial") for r in enrolled):
        trial_msg = "当前包含高可信推定在院（HIGH）试评病历，仅用于隔离试评，不计入正式质控评分与科室排名。"
        if trial_msg not in warnings:
            warnings.append(trial_msg)
    if any(not r.get("bed_reliable") for r in enrolled):
        bed_msg = "部分在院病历床号尚未具备可靠同步来源，已按空值展示，不展示猜测床号。"
        if bed_msg not in warnings:
            warnings.append(bed_msg)
    source_unavailable = bool(dataset.get("source_unavailable"))
    source_error_message = (
        "独立在院数据源暂不可用，当前未回退出院库，运行质控指标暂不可用。"
        if (source_unavailable and restricted_viewer)
        else dataset.get("source_error_message")
    )
    if source_unavailable:
        unavail_msg = _safe_str(
            source_error_message,
            default="独立在院数据源暂不可用，当前未回退出院库，运行质控指标暂不可用。",
        )
        if unavail_msg not in warnings:
            warnings.insert(0, unavail_msg)
    if restricted_viewer:
        warnings = [
            w
            for w in warnings
            if ("试评" in w or "床号" in w or "未执行" in w or "定时重试失败" in w or "数据源" in w or "在院底册" in w)
        ]

    roles = set(actor["roles"])
    demo_restricted = is_restricted_demo_account(current_user)
    can_edit_schedule = bool(roles & _SCHEDULE_WRITE_ROLES) and not demo_restricted
    readonly_reason = (
        None
        if can_edit_schedule
        else (
            "演示账号禁止修改凌晨定时调度配置"
            if demo_restricted
            else "仅系统管理员可修改凌晨定时调度配置，当前角色为只读视图"
        )
    )
    schedule_info = _resolve_schedule_summary(
        request,
        institute_id=None if actor.get("is_global_institute") else actor.get("institute_id"),
        actor_id=actor.get("actor_id"),
        can_edit=can_edit_schedule,
        readonly_reason=readonly_reason,
    )

    latest_qc_time = (
        (selected_run.get("finished_at") or selected_run.get("updated_at") if selected_run else None)
        or max((r.get("latest_qc_time") or "" for r in enrolled), default="")
        or None
    )
    # A3：仅真实完成（qc_status == "completed"）的复查病例计入 completed_cases / updated_cases，
    # 失败复查单独计入 failed_cases（T08: completed_cases=0, updated_cases=0, failed_cases=1）。
    valid_rechecked_enrolled = [
        r for r in enrolled if isinstance(r.get("latest_valid_recheck"), Mapping)
    ]
    failed_attempt_enrolled = [
        r
        for r in enrolled
        if isinstance(r.get("latest_recheck_attempt"), Mapping)
        and _safe_str(r["latest_recheck_attempt"].get("status")).lower() == "failed"
    ]
    any_attempt_enrolled = [
        r for r in enrolled if isinstance(r.get("latest_recheck_attempt"), Mapping)
    ]
    latest_valid_recheck_at = (
        max(
            (
                _safe_str((r.get("latest_valid_recheck") or {}).get("rechecked_at"))
                for r in valid_rechecked_enrolled
            ),
            default="",
        )
        or None
    )
    latest_attempt_at = (
        max(
            (
                _safe_str((r.get("latest_recheck_attempt") or {}).get("attempted_at"))
                for r in any_attempt_enrolled
            ),
            default="",
        )
        or latest_valid_recheck_at
    )
    latest_attempt_status: Optional[str] = None
    if any_attempt_enrolled:
        top_statuses = {
            _safe_str((r.get("latest_recheck_attempt") or {}).get("status")).lower()
            for r in any_attempt_enrolled
            if not latest_attempt_at
            or _safe_str((r.get("latest_recheck_attempt") or {}).get("attempted_at")) == latest_attempt_at
        }
        if top_statuses == {"completed"}:
            latest_attempt_status = "completed"
        elif top_statuses == {"failed"}:
            latest_attempt_status = "failed"
        elif top_statuses:
            latest_attempt_status = "partial_failed"
    elif valid_rechecked_enrolled:
        latest_attempt_status = "completed"

    latest_recheck_summary = {
        "completed_cases": len(valid_rechecked_enrolled),
        "updated_cases": len(valid_rechecked_enrolled),
        "failed_cases": len(failed_attempt_enrolled),
        "rectified_cases": sum(
            1
            for r in valid_rechecked_enrolled
            if int((r.get("latest_valid_recheck") or {}).get("rectified_issue_count") or 0) > 0
        ),
        "resolved_to_zero_cases": sum(
            1
            for r in valid_rechecked_enrolled
            if int(r.get("current_issue_count") or 0) > 0
            and int((r.get("latest_valid_recheck") or {}).get("current_issue_count") or 0) == 0
            and not bool((r.get("latest_valid_recheck") or {}).get("has_unconfirmed_items"))
        ),
        "latest_attempt_status": latest_attempt_status,
        "latest_attempt_at": latest_attempt_at,
        "latest_valid_recheck_at": latest_valid_recheck_at,
        "latest_recheck_at": latest_valid_recheck_at,
    }

    official_batch_summary = project_official_batch_summary(selected_run)
    official_batches_list = [
        proj
        for run in official_runs_by_inst.values()
        if (proj := project_official_batch_summary(run)) is not None
    ]
    if has_official_daily_batch and selected_run is not None:
        overview_task_status = _safe_str(selected_run.get("task_status"), default="completed")
        overview_trigger_mode = _safe_str(selected_run.get("trigger_mode"), default="scheduled")
    elif source_unavailable:
        overview_task_status = "source_unavailable"
        overview_trigger_mode = "scheduled"
    elif dataset.get("manual_runs_for_date"):
        overview_task_status = "not_run"
        overview_trigger_mode = "manual_only"
    else:
        overview_task_status = (
            "completed" if any(r.get("qc_status") == "completed" for r in enrolled) else "idle"
        )
        overview_trigger_mode = "scheduled"

    data = {
        "qc_date": dataset["qc_date"],
        "source_id": resolved_source,
        "source_unavailable": source_unavailable,
        "inpatient_source_status": dataset.get("inpatient_source_status"),
        "source_error_code": None if restricted_viewer else dataset.get("source_error_code"),
        "source_error_message": source_error_message,
        "inpatient_batch_id": dataset.get("inpatient_batch_id"),
        "inpatient_observed_at": dataset.get("inpatient_observed_at"),
        "latest_qc_time": latest_qc_time,
        "evaluation_cutoff": dataset["evaluation_cutoff"],
        "task_status": overview_task_status,
        "trigger_mode": overview_trigger_mode,
        "has_official_daily_batch": has_official_daily_batch,
        "official_batch": official_batch_summary,
        "official_batches": official_batches_list,
        "latest_scheduled_attempt": (
            {
                **latest_scheduled_attempt,
                "error_summary": None if restricted_viewer else latest_scheduled_attempt.get("error_summary"),
            }
            if isinstance(latest_scheduled_attempt, Mapping)
            else None
        ),
        "has_failed_scheduled_retry": has_failed_scheduled_retry,
        "data_cutoff_time": dataset["data_cutoff_time"],
        "data_warnings": warnings,
        "trial_only_notice": _TRIAL_NOTICE_TEXT,
        "counts": {
            "enrolled_cases": len(enrolled),
            "completed_cases": completed_cases,
            "partial_completed_cases": 0 if restricted_viewer else partial_completed_cases,
            "failed_cases": 0 if restricted_viewer else failed_cases,
            "material_gap_cases": material_gap_cases,
            "clean_cases": clean_cases,
            "confirmed_issue_cases": confirmed_issue_cases,
            "new_issues": new_issues,
            "persisting_issues": persisting_issues,
            "rectified_issues": rectified_issues,
            "cumulative_rectified_issues": cumulative_rectified_issues,
            "unverifiable_issues": unverifiable_issues,
            "uncompleted_or_abnormal": uncompleted_or_abnormal,
        },
        "latest_recheck_summary": latest_recheck_summary,
        "schedule": {
            "enabled": schedule_info["enabled"],
            "timezone": schedule_info["timezone"],
            "evaluation_cutoff_time": schedule_info["evaluation_cutoff_time"],
            "run_time": schedule_info["run_time"],
            "next_due": schedule_info["next_due"],
            "last_run_status": schedule_info["last_run_status"],
            "can_edit": schedule_info["can_edit"],
            "readonly_reason": schedule_info["readonly_reason"],
        },
    }
    return success_response(
        data=data,
        message="获取运行病历质控概览成功",
        trace_id=get_trace_id(request),
    )


@router.get("/records")
async def list_running_qc_records(
    request: Request,
    source_id: Optional[str] = Query(default=None, max_length=64),
    qc_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    department: Optional[str] = Query(default=None, max_length=128),
    doctor: Optional[str] = Query(default=None, max_length=128),
    keyword: Optional[str] = Query(default=None, max_length=128),
    issue_status: Optional[str] = Query(default=None, max_length=32),
    rule_id: Optional[str] = Query(default=None, max_length=64),
    roster_status: Optional[str] = Query(default=None, max_length=32),
    admission_start: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    admission_end: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    min_los_days: Optional[int] = Query(default=None, ge=0, le=3650),
    max_los_days: Optional[int] = Query(default=None, ge=0, le=3650),
    page: int = Query(default=1, ge=1, le=10000),
    page_size: int = Query(default=20, ge=1, le=200),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    resolved_source = _resolve_running_source_id(request, source_id)
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=False
    )
    if isinstance(case_scope, DoctorCaseScope):
        case_scope.require_filters(department=department, doctor=doctor)
    elif isinstance(case_scope, DepartmentCaseScope) and department:
        if _normalize_dept(department) != _normalize_dept(case_scope.normalized_department()):
            raise HTTPException(status_code=403, detail="无权查看其他科室运行质控病历")

    dataset = await run_in_threadpool(
        _build_merged_records_dataset,
        request,
        source_id=resolved_source,
        qc_date=qc_date,
        actor=actor,
        case_scope=case_scope,
        restricted_viewer=restricted_viewer,
    )
    all_records = dataset["records"]
    departments = sorted({_safe_str(r.get("department")) for r in all_records if _safe_str(r.get("department"))})
    doctors = sorted({_safe_str(r.get("attending_doctor")) for r in all_records if _safe_str(r.get("attending_doctor"))})

    filtered = list(all_records)
    if department:
        norm_d = _normalize_dept(department)
        filtered = [r for r in filtered if _normalize_dept(r.get("department")) == norm_d]
    if doctor:
        norm_doc = _safe_str(doctor)
        filtered = [r for r in filtered if _safe_str(r.get("attending_doctor")) == norm_doc]
    if keyword:
        kw = keyword.strip().lower()
        filtered = [
            r
            for r in filtered
            if kw in _safe_str(r.get("patient_name")).lower()
            or kw in _safe_str(r.get("inpat_no")).lower()
            or kw in _safe_str(r.get("visit_id")).lower()
            or kw in _safe_str(r.get("patient_id")).lower()
            or (r.get("bed_reliable") and kw in _safe_str(r.get("bed_no")).lower())
        ]
    if roster_status:
        rs = roster_status.strip().upper()
        filtered = [r for r in filtered if _safe_str(r.get("roster_status")).upper() == rs]
    if rule_id:
        rid = rule_id.strip().upper()
        filtered = [
            r
            for r in filtered
            if rid in {str(x).upper() for x in (r.get("rule_ids_with_issues") or [])}
        ]
    if issue_status and issue_status.strip().lower() not in {"", "all"}:
        st = issue_status.strip().lower()
        if st in {"has_issues", "confirmed_issues", "open"}:
            filtered = [r for r in filtered if int(r.get("current_issue_count") or 0) > 0]
        elif st == "new":
            filtered = [r for r in filtered if int(r.get("new_issue_count") or 0) > 0]
        elif st == "persisting":
            filtered = [r for r in filtered if int(r.get("persisting_issue_count") or 0) > 0]
        elif st == "rectified":
            filtered = [r for r in filtered if int(r.get("rectified_issue_count") or 0) > 0]
        elif st == "unverifiable":
            filtered = (
                []
                if restricted_viewer
                else [r for r in filtered if int(r.get("unverifiable_issue_count") or 0) > 0]
            )
        elif st in {"incomplete", "failed", "failed_or_partial"}:
            filtered = [
                r
                for r in filtered
                if _safe_str(r.get("qc_status")).lower() in {"failed", "partial_failed", "not_run", "blocked"}
            ]
        elif st == "material_gap":
            filtered = [r for r in filtered if bool(r.get("has_material_gap"))]
        elif st in {"no_issues", "compliant", "clean"}:
            filtered = [r for r in filtered if bool(r.get("is_clean_pass"))]
    # 入院日期/住院天数仅作用户显式传入时的可选筛选，绝不施加默认截断
    if admission_start:
        filtered = [
            r for r in filtered if (r.get("admission_date") or "") >= admission_start
        ]
    if admission_end:
        filtered = [
            r
            for r in filtered
            if r.get("admission_date") and r["admission_date"] <= admission_end
        ]
    if min_los_days is not None:
        filtered = [
            r
            for r in filtered
            if r.get("los_days") is not None and int(r["los_days"]) >= min_los_days
        ]
    if max_los_days is not None:
        filtered = [
            r
            for r in filtered
            if r.get("los_days") is not None and int(r["los_days"]) <= max_los_days
        ]

    filtered.sort(
        key=lambda r: (
            -int(r.get("current_issue_count") or 0),
            -int(r.get("new_issue_count") or 0),
            -int(r.get("persisting_issue_count") or 0),
            -(int(r.get("los_days") or 0)),
            _safe_str(r.get("visit_id")),
        )
    )
    total = len(filtered)
    offset = (page - 1) * page_size
    page_items = filtered[offset : offset + page_size]

    latest_available_date = (
        dataset["available_official_dates"][0]
        if dataset.get("available_official_dates")
        else (dataset["available_dates"][0] if dataset.get("available_dates") else dataset["qc_date"])
    )
    is_historical_list_view = bool(
        dataset.get("qc_date")
        and latest_available_date
        and _safe_str(dataset.get("qc_date"))[:10] < _safe_str(latest_available_date)[:10]
    )
    latest_sched_attempt = dataset.get("latest_scheduled_attempt")

    return success_response(
        data={
            "items": page_items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "source_id": resolved_source,
            "source_unavailable": bool(dataset.get("source_unavailable")),
            "inpatient_source_status": dataset.get("inpatient_source_status"),
            "source_error_code": None if restricted_viewer else dataset.get("source_error_code"),
            "source_error_message": (
                "独立在院数据源暂不可用，当前未回退出院库。"
                if (dataset.get("source_unavailable") and restricted_viewer)
                else dataset.get("source_error_message")
            ),
            "inpatient_batch_id": dataset.get("inpatient_batch_id"),
            "inpatient_observed_at": dataset.get("inpatient_observed_at"),
            "qc_date": dataset["qc_date"],
            "latest_qc_date": latest_available_date,
            "is_historical_view": is_historical_list_view,
            "has_official_daily_batch": bool(dataset.get("has_official_daily_batch")),
            "has_failed_scheduled_retry": bool(dataset.get("has_failed_scheduled_retry")),
            "latest_scheduled_attempt": (
                {
                    **latest_sched_attempt,
                    "error_summary": None if restricted_viewer else latest_sched_attempt.get("error_summary"),
                }
                if isinstance(latest_sched_attempt, Mapping)
                else None
            ),
            "evaluation_cutoff": dataset["evaluation_cutoff"],
            "data_cutoff_time": dataset["data_cutoff_time"],
            "available_dates": dataset["available_dates"],
            "departments": departments,
            "doctors": doctors,
        },
        message="获取运行病历质控列表成功",
        trace_id=get_trace_id(request),
    )


@router.get("/records/{visit_id}/tracking")
async def get_running_qc_record_tracking(
    request: Request,
    visit_id: str,
    institute_id: Optional[str] = Query(default=None, max_length=128),
    patient_id: Optional[str] = Query(default=None, max_length=128),
    source_id: Optional[str] = Query(default=None, max_length=64),
    qc_date: Optional[str] = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    resolved_source = _resolve_running_source_id(request, source_id)
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=False
    )
    is_scoped_viewer = isinstance(case_scope, (DepartmentCaseScope, DoctorCaseScope))

    dataset = await run_in_threadpool(
        _build_merged_records_dataset,
        request,
        source_id=resolved_source,
        qc_date=qc_date,
        actor=actor,
        case_scope=case_scope,
        restricted_viewer=restricted_viewer,
    )
    matches = [
        r
        for r in dataset["records"]
        if r["visit_id"] == visit_id
        and (not institute_id or r["institute_id"] == institute_id)
        and (not patient_id or r["patient_id"] == patient_id)
    ]

    # 显式指定了历史/目标 qc_date 但当日缺少该病历的冻结快照时：
    # 受限科室/医生继续 fail-closed 拒绝回退；管理角色可明确提示“历史快照缺失”，严禁用最新结果冒充。
    if not matches and qc_date and not is_scoped_viewer:
        live_dataset = await run_in_threadpool(
            _build_merged_records_dataset,
            request,
            source_id=resolved_source,
            qc_date=None,
            actor=actor,
            case_scope=case_scope,
            restricted_viewer=restricted_viewer,
        )
        live_matches = [
            r
            for r in live_dataset["records"]
            if r["visit_id"] == visit_id
            and (not institute_id or r["institute_id"] == institute_id)
            and (not patient_id or r["patient_id"] == patient_id)
        ]
        if len(live_matches) == 1:
            live_case = live_matches[0]
            iid_m, pid_m, vid_m = (
                live_case["institute_id"],
                live_case["patient_id"],
                live_case["visit_id"],
            )
            tracking_m = _tracking_service(request)
            sched_runs_m = await run_in_threadpool(
                tracking_m.list_daily_runs,
                source_id=resolved_source,
                institute_id=iid_m,
                trigger_mode="scheduled",
                limit=60,
            )
            manual_runs_m = await run_in_threadpool(
                tracking_m.list_daily_runs,
                source_id=resolved_source,
                institute_id=iid_m,
                trigger_mode="manual",
                limit=30,
            )
            seen_m_ids: set[str] = set()
            all_runs_m: list[dict[str, Any]] = []
            for r in (*sched_runs_m, *manual_runs_m):
                rid = _safe_str(r.get("id"))
                if rid and rid not in seen_m_ids:
                    seen_m_ids.add(rid)
                    all_runs_m.append(r)
            hist_runs_m: list[dict[str, Any]] = []
            for run in all_runs_m:
                case_snaps = (run.get("summary") or {}).get("case_snapshots") or []
                case_snap = next(
                    (
                        c
                        for c in case_snaps
                        if isinstance(c, Mapping)
                        and _safe_str(c.get("institute_id")) == iid_m
                        and _safe_str(c.get("patient_id")) == pid_m
                        and _safe_str(c.get("visit_id")) == vid_m
                    ),
                    None,
                )
                if case_snap is None:
                    continue
                hist_runs_m.append(
                    {
                        "run_id": run["id"],
                        "qc_date": run["qc_date"],
                        "evaluation_cutoff": run["evaluation_cutoff"],
                        "completed_at": run.get("finished_at") or run.get("updated_at"),
                        "trigger_mode": run["trigger_mode"],
                        "task_status": run["task_status"],
                        "status": run["task_status"],
                        "job_id": case_snap.get("latest_job_id") or run.get("batch_job_id"),
                        "roster_status": case_snap.get("roster_status") or live_case["roster_status"],
                        "is_trial": bool(case_snap.get("is_trial", live_case["is_trial"])),
                        "current_issue_count": int(case_snap.get("current_issue_count") or 0),
                        "new_issue_count": int(case_snap.get("new_issue_count") or 0),
                        "persisting_issue_count": int(case_snap.get("persisting_issue_count") or 0),
                        "rectified_issue_count": int(case_snap.get("rectified_issue_count") or 0),
                        "unverifiable_issue_count": (
                            0 if restricted_viewer else int(case_snap.get("unverifiable_issue_count") or 0)
                        ),
                        "is_selected_date": run["qc_date"] == qc_date,
                        "period_relation": "before" if run["qc_date"] < qc_date else "after",
                    }
                )
            latest_d = max((r["qc_date"] for r in hist_runs_m), default=live_dataset.get("qc_date"))
            return success_response(
                data={
                    "case_ref": {
                        "institute_id": iid_m,
                        "patient_id": pid_m,
                        "visit_id": vid_m,
                    },
                    "roster_status": live_case["roster_status"],
                    "is_trial": bool(live_case["is_trial"]),
                    "selected_qc_date": qc_date,
                    "latest_qc_date": latest_d,
                    "is_historical_view": bool(latest_d and qc_date < latest_d),
                    "snapshot_available": False,
                    "snapshot_notice": f"所选质控日（{qc_date}）缺少该病历的冻结快照，无法回看当日历史追踪状态，已禁止以最新结果替代。",
                    "summary": {
                        "current_open": 0,
                        "new_count": 0,
                        "persisting_count": 0,
                        "rectified_count": 0,
                        "unverifiable_count": 0,
                    },
                    "tracks": [],
                    "subsequent_tracks": [],
                    "history_runs": hist_runs_m,
                },
                message="所选质控日缺少冻结快照",
                trace_id=get_trace_id(request),
            )

    if not matches:
        # 严格校验权限，不暴露其他机构/医生病例存在性
        raise HTTPException(status_code=404, detail="未找到可访问的运行病历追踪记录")
    if len(matches) > 1:
        raise HTTPException(
            status_code=422,
            detail="存在多条同住院号病历，请传入完整 institute_id 与 patient_id",
        )
    case_row = matches[0]
    iid, pid, vid = case_row["institute_id"], case_row["patient_id"], case_row["visit_id"]
    selected_run = (
        (dataset.get("official_runs_by_institute") or {}).get(iid)
        or (dataset.get("frozen_run_by_case_key") or {}).get((iid, pid, vid))
        or dataset.get("selected_run")
    )
    has_frozen_case_on_selected_date = bool(
        selected_run is not None
        and (iid, pid, vid) in (dataset.get("frozen_case_keys") or set())
    )

    # 实时查询（未指定历史冻结日）仍按单例权威快照复核当前归属权限；
    # 显式指定历史冻结日且命中该日冻结批次时，按当日冻结归属校验（不以今日转科/离院否定历史回看）。
    if not (qc_date and has_frozen_case_on_selected_date):
        try:
            live_single_snap = await run_in_threadpool(
                lambda: _read_roster_snapshot(
                    request,
                    resolved_source,
                    CaseRef(iid, pid, vid),
                    raise_on_error=is_scoped_viewer,
                )
            )
        except Exception:
            if is_scoped_viewer:
                raise HTTPException(
                    status_code=503,
                    detail="权威在院归属复核暂不可用，已拒绝受限实时访问",
                )
            live_single_snap = None
        if is_scoped_viewer and not isinstance(live_single_snap, Mapping):
            raise HTTPException(
                status_code=503,
                detail="权威在院归属复核失败，已拒绝受限实时访问",
            )
        if isinstance(live_single_snap, Mapping):
            live_single_matches = [
                r
                for r in (live_single_snap.get("rows") or [])
                if isinstance(r, Mapping)
                and _safe_str(r.get("institute_id")) == iid
                and _safe_str(r.get("patient_id")) == pid
                and _safe_str(r.get("visit_id")) == vid
            ]
            if len(live_single_matches) == 1:
                live_case_rec = _normalize_roster_row(
                    live_single_matches[0],
                    source_id=resolved_source,
                    as_of=_safe_str(live_single_snap.get("as_of"), default=dataset["evaluation_cutoff"]),
                )
                if not _case_allowed_for_actor(live_case_rec, actor=actor, case_scope=case_scope):
                    raise HTTPException(status_code=404, detail="未找到可访问的运行病历追踪记录")
                case_row = {
                    **case_row,
                    "department": live_case_rec["department"],
                    "attending_doctor": live_case_rec["attending_doctor"],
                    "roster_status": live_case_rec["roster_status"],
                    "verified_inpatient": live_case_rec["verified_inpatient"],
                    "is_trial": live_case_rec["is_trial"],
                }
            elif is_scoped_viewer:
                raise HTTPException(status_code=404, detail="未找到可访问的运行病历追踪记录")

    tracking = _tracking_service(request)

    tracks = await run_in_threadpool(
        tracking.list_case_tracks,
        source_id=resolved_source,
        institute_id=iid,
        patient_id=pid,
        visit_id=vid,
        is_trial=bool(case_row["is_trial"]),
    )
    if isinstance(case_scope, DepartmentCaseScope):
        # 科室角色严禁读取归属其他科室的追踪问题及历史事件引文；
        # 逐历史事件按发生时科室过滤，历史归属无证据时隐藏受限引文与摘要
        allowed_dept = _normalize_dept(case_scope.normalized_department())
        dept_filtered_tracks: list[dict[str, Any]] = []
        for t in tracks:
            t_dept = _safe_str(t.get("department"))
            if t_dept and _normalize_dept(t_dept) != allowed_dept:
                continue
            raw_hist = t.get("history") if isinstance(t.get("history"), list) else []
            dept_hist: list[dict[str, Any]] = []
            for h in raw_hist:
                if not isinstance(h, Mapping):
                    continue
                h_dept = _safe_str(h.get("department"))
                if h_dept:
                    if _normalize_dept(h_dept) != allowed_dept:
                        continue
                    dept_hist.append(dict(h))
                else:
                    # 历史事件无明确科室归属证据时隐藏受限原文与摘要，防止跨科转入后泄露前科引文
                    sanitized_h = dict(h)
                    sanitized_h["summary_text"] = ""
                    sanitized_h["evidence_excerpt"] = ""
                    sanitized_h["source_document"] = ""
                    sanitized_h["remediation_suggestion"] = ""
                    dept_hist.append(sanitized_h)
            t_copy = {**t, "history": dept_hist}
            if not t_dept:
                t_copy["summary_text"] = ""
                t_copy["issue_summary"] = ""
                ev_orig = t.get("evidence") if isinstance(t.get("evidence"), Mapping) else {}
                t_copy["evidence"] = {
                    **ev_orig,
                    "evidence_excerpt": "",
                    "source_document": "",
                    "remediation_suggestion": "",
                }
            dept_filtered_tracks.append(t_copy)
        tracks = dept_filtered_tracks
    if restricted_viewer:
        # 医生/受限演示账号仅查看已确认问题（顶层与嵌套历史统一隐藏 S04-S07、unverifiable 及内部原因码）；
        # 严格保持原始判定字段，禁止在历史字段缺失时根据 track_status 自行推导 eval_status 或业务状态码。
        sanitized_tracks: list[dict[str, Any]] = []
        for t in tracks:
            if t.get("track_status") not in {"new", "persisting", "rectified"}:
                continue
            raw_hist = t.get("history") if isinstance(t.get("history"), list) else []
            safe_hist: list[dict[str, Any]] = []
            for h in raw_hist:
                if not isinstance(h, Mapping):
                    continue
                h_state = _safe_str(h.get("track_status")).lower()
                h_bcode = _safe_str(h.get("business_status_code")).upper()
                h_eval = _safe_str(h.get("eval_status")).lower()
                if h_state not in {"new", "persisting", "rectified"}:
                    continue
                if h_bcode not in {"S01", "S02"}:
                    continue
                safe_hist.append(
                    {
                        "qc_date": _safe_str(h.get("qc_date")),
                        "checked_at": _safe_str(h.get("checked_at")),
                        "run_id": h.get("run_id"),
                        "job_id": h.get("job_id"),
                        "eval_status": h_eval,
                        "business_status_code": h_bcode,
                        "reason_code": "",
                        "track_status": h_state,
                        "summary_text": _safe_str(h.get("summary_text")),
                        "source_document": _safe_str(h.get("source_document")),
                        "evidence_excerpt": _safe_str(h.get("evidence_excerpt")),
                        "historical_timeliness_defect": bool(h.get("historical_timeliness_defect")),
                        "missing_doc_resolved": bool(h.get("missing_doc_resolved")),
                    }
                )
            safe_bcode = _safe_str(t.get("last_business_code")).upper()
            if safe_bcode not in {"S01", "S02"}:
                continue
            safe_eval = _safe_str(t.get("last_eval_status") or t.get("latest_result_status")).lower()
            sanitized_tracks.append(
                {
                    **t,
                    "last_eval_status": safe_eval,
                    "latest_result_status": safe_eval,
                    "last_business_code": safe_bcode,
                    "last_reason_code": "",
                    "unverifiable_reason": None,
                    "evidence": {
                        "source_document": (t.get("evidence") or {}).get("source_document", ""),
                        "evidence_excerpt": (t.get("evidence") or {}).get("evidence_excerpt", ""),
                    },
                    "history": safe_hist,
                }
            )
        tracks = sanitized_tracks

    recent_sched_case_runs = await run_in_threadpool(
        tracking.list_daily_runs,
        source_id=resolved_source,
        institute_id=iid,
        trigger_mode="scheduled",
        limit=120,
    )
    recent_manual_case_runs = await run_in_threadpool(
        tracking.list_daily_runs,
        source_id=resolved_source,
        institute_id=iid,
        trigger_mode="manual",
        limit=60,
    )
    case_runs_by_id = {
        _safe_str(r.get("id")): r
        for r in (*recent_sched_case_runs, *recent_manual_case_runs)
        if _safe_str(r.get("id"))
    }
    if qc_date:
        for trig in ("scheduled", "manual"):
            exact_case_runs = await run_in_threadpool(
                tracking.list_daily_runs,
                source_id=resolved_source,
                institute_id=iid,
                qc_date=qc_date,
                trigger_mode=trig,
                limit=100,
            )
            for r in exact_case_runs:
                rid = _safe_str(r.get("id"))
                if rid and rid not in case_runs_by_id:
                    case_runs_by_id[rid] = r
    all_runs = list(case_runs_by_id.values())
    history_runs: list[dict[str, Any]] = []
    for run in all_runs:
        case_snaps = (run.get("summary") or {}).get("case_snapshots") or []
        case_snap = next(
            (
                c
                for c in case_snaps
                if isinstance(c, Mapping)
                and _safe_str(c.get("institute_id")) == iid
                and _safe_str(c.get("patient_id")) == pid
                and _safe_str(c.get("visit_id")) == vid
            ),
            None,
        )
        if case_snap is None:
            continue
        if isinstance(case_scope, DepartmentCaseScope):
            snap_dept = _safe_str(case_snap.get("department"))
            if not snap_dept or _normalize_dept(snap_dept) != _normalize_dept(
                case_scope.normalized_department()
            ):
                continue
        history_runs.append(
            {
                "run_id": run["id"],
                "qc_date": run["qc_date"],
                "evaluation_cutoff": run["evaluation_cutoff"],
                "completed_at": run.get("finished_at") or run.get("updated_at"),
                "trigger_mode": run["trigger_mode"],
                "task_status": run["task_status"],
                "status": run["task_status"],
                "job_id": case_snap.get("latest_job_id") or run.get("batch_job_id"),
                "roster_status": case_snap.get("roster_status") or case_row["roster_status"],
                "is_trial": bool(case_snap.get("is_trial", case_row["is_trial"])),
                "current_issue_count": int(case_snap.get("current_issue_count") or 0),
                "new_issue_count": int(case_snap.get("new_issue_count") or 0),
                "persisting_issue_count": int(case_snap.get("persisting_issue_count") or 0),
                "rectified_issue_count": int(case_snap.get("rectified_issue_count") or 0),
                "unverifiable_issue_count": (
                    0 if restricted_viewer else int(case_snap.get("unverifiable_issue_count") or 0)
                ),
            }
        )

    latest_qc_date = (
        max((_safe_str(r.get("qc_date"))[:10] for r in history_runs if r.get("qc_date")), default="")
        or (dataset["available_dates"][0] if dataset.get("available_dates") else "")
        or _safe_str(dataset.get("qc_date"))
        or None
    )
    selected_qc_date = qc_date or _safe_str(dataset.get("qc_date")) or latest_qc_date
    is_historical_view = bool(
        qc_date and latest_qc_date and qc_date[:10] < latest_qc_date[:10]
    )

    for hr in history_runs:
        hr_date = _safe_str(hr.get("qc_date"))[:10]
        hr["is_selected_date"] = bool(selected_qc_date and hr_date == selected_qc_date[:10])
        if selected_qc_date:
            hr["period_relation"] = (
                "selected"
                if hr_date == selected_qc_date[:10]
                else ("before" if hr_date < selected_qc_date[:10] else "after")
            )
        else:
            hr["period_relation"] = "selected"

    snapshot_available = True
    snapshot_notice: Optional[str] = None
    as_of_tracks: list[dict[str, Any]] = list(tracks)
    subsequent_tracks: list[dict[str, Any]] = []

    if is_historical_view and selected_qc_date:
        target_d = selected_qc_date[:10]
        as_of_tracks = []
        if not has_frozen_case_on_selected_date or selected_run is None:
            snapshot_available = False
            snapshot_notice = (
                f"所选质控日（{target_d}）缺少该病历的冻结快照，无法回看当日历史追踪状态，已禁止以最新结果替代。"
            )
        else:
            snap_store = _snapshot_store(request)
            stored_case_rows = await run_in_threadpool(
                snap_store.list_case_snapshots,
                run_ids=[selected_run["id"]],
                source_id=resolved_source,
                institute_id=iid,
            )
            has_071_case_snap = any(
                _safe_str(c.get("institute_id")) == iid
                and _safe_str(c.get("patient_id")) == pid
                and _safe_str(c.get("visit_id")) == vid
                for c in stored_case_rows
            )
            if has_071_case_snap:
                stored_issue_rows = await run_in_threadpool(
                    snap_store.list_issue_snapshots,
                    run_ids=[selected_run["id"]],
                    source_id=resolved_source,
                    institute_id=iid,
                )
                incomplete_071_evidence = False
                for row in stored_issue_rows:
                    if (
                        _safe_str(row.get("institute_id")) != iid
                        or _safe_str(row.get("patient_id")) != pid
                        or _safe_str(row.get("visit_id")) != vid
                        or bool(row.get("is_trial")) != bool(case_row["is_trial"])
                    ):
                        continue
                    if isinstance(case_scope, DepartmentCaseScope):
                        r_dept = _safe_str(row.get("department"))
                        if not r_dept or _normalize_dept(r_dept) != _normalize_dept(
                            case_scope.normalized_department()
                        ):
                            continue
                    raw_state = _safe_str(row.get("issue_state")).lower()
                    eval_st = _safe_str(row.get("eval_status")).lower()
                    bcode = _safe_str(row.get("business_status_code")).upper()
                    if not raw_state or not eval_st:
                        incomplete_071_evidence = True
                        break
                    norm_state = "new" if raw_state == "recurred" else raw_state
                    if restricted_viewer:
                        if norm_state not in {"new", "persisting", "rectified"} or bcode not in {"S01", "S02"}:
                            continue
                    as_of_tracks.append(
                        {
                            "id": _safe_str(row.get("track_id") or row.get("id")),
                            "track_id": _safe_str(row.get("track_id") or row.get("id")),
                            "rule_id": _safe_str(row.get("rule_id")).upper(),
                            "rule_name": _safe_str(row.get("rule_name")),
                            "issue_object_key": _safe_str(row.get("issue_object_key"), default="case_singleton"),
                            "issue_summary": _safe_str(row.get("summary_text")),
                            "summary_text": _safe_str(row.get("summary_text")),
                            "status": norm_state,
                            "track_status": norm_state,
                            "last_eval_status": eval_st,
                            "latest_result_status": eval_st,
                            "last_business_code": bcode,
                            "last_reason_code": "" if restricted_viewer else _safe_str(row.get("reason_code")),
                            "first_seen_date": _safe_str(row.get("first_seen_date"), default=target_d)[:10],
                            "first_seen_at": _safe_str(row.get("first_seen_at"), default=selected_run.get("evaluation_cutoff") or ""),
                            "last_checked_date": target_d,
                            "last_checked_at": _safe_str(selected_run.get("finished_at") or selected_run.get("evaluation_cutoff")),
                            "rectified_at": row.get("rectified_at"),
                            "consecutive_days": int(row.get("consecutive_days") or 1),
                            "deduction_counted_once": True,
                            "historical_timeliness_defect": bool(row.get("historical_timeliness_defect")),
                            "missing_doc_resolved": bool(row.get("missing_doc_resolved")),
                            "unverifiable_reason": None if restricted_viewer else (_safe_str(row.get("unverifiable_cause")) or None),
                            "source_document": _safe_str(row.get("source_document")),
                            "evidence": {
                                "source_document": _safe_str(row.get("source_document")),
                                "evidence_excerpt": _safe_str(row.get("evidence_excerpt")),
                                **(
                                    {}
                                    if restricted_viewer
                                    else {"remediation_suggestion": _safe_str(row.get("remediation_suggestion"))}
                                ),
                            },
                            "history": [],
                        }
                    )
                if incomplete_071_evidence:
                    snapshot_available = False
                    snapshot_notice = (
                        f"所选质控日（{target_d}）历史快照缺少原始判定字段，无法完整还原，已禁止重新推导判定。"
                    )
                    as_of_tracks = []
            else:
                # 缺少 071 冻结明细快照时，仅允许读取当日（qc_date == target_d）真实落库的历史事件，
                # 严禁借用当前追踪行字段（**t）或使用早于 target_d 的事件/默认状态重新推导历史结论；
                # 只要历史证据缺失或与当日冻结汇总不一致，立即标注不可还原。
                incomplete_history_evidence = False
                for t in tracks:
                    exact_day_hist = [
                        h
                        for h in (t.get("history") or [])
                        if isinstance(h, Mapping) and _safe_str(h.get("qc_date"))[:10] == target_d
                    ]
                    if not exact_day_hist:
                        continue
                    exact_day_hist.sort(key=lambda h: _safe_str(h.get("checked_at")))
                    latest_h = exact_day_hist[-1]
                    h_state = _safe_str(latest_h.get("track_status")).lower()
                    h_eval = _safe_str(latest_h.get("eval_status")).lower()
                    h_bcode = _safe_str(latest_h.get("business_status_code")).upper()
                    if not h_state or not h_eval:
                        incomplete_history_evidence = True
                        break
                    if restricted_viewer and (
                        h_state not in {"new", "persisting", "rectified"}
                        or h_bcode not in {"S01", "S02"}
                    ):
                        continue
                    as_of_tracks.append(
                        {
                            "id": _safe_str(t.get("id") or t.get("track_id")),
                            "track_id": _safe_str(t.get("track_id") or t.get("id")),
                            "rule_id": _safe_str(t.get("rule_id")).upper(),
                            "rule_name": _safe_str(t.get("rule_name")),
                            "issue_object_key": _safe_str(t.get("issue_object_key"), default="case_singleton"),
                            "status": h_state,
                            "track_status": h_state,
                            "last_eval_status": h_eval,
                            "latest_result_status": h_eval,
                            "last_business_code": h_bcode,
                            "last_reason_code": "" if restricted_viewer else _safe_str(latest_h.get("reason_code")),
                            "first_seen_date": _safe_str(t.get("first_seen_date"))[:10]
                            if _safe_str(t.get("first_seen_date"))[:10] <= target_d
                            else target_d,
                            "first_seen_at": _safe_str(t.get("first_seen_at"))
                            if _safe_str(t.get("first_seen_date"))[:10] <= target_d
                            else _safe_str(latest_h.get("checked_at")),
                            "last_checked_date": target_d,
                            "last_checked_at": _safe_str(latest_h.get("checked_at")),
                            "rectified_at": _safe_str(latest_h.get("checked_at")) if h_state == "rectified" else None,
                            "deduction_counted_once": True,
                            "historical_timeliness_defect": bool(latest_h.get("historical_timeliness_defect")),
                            "missing_doc_resolved": bool(latest_h.get("missing_doc_resolved")),
                            "unverifiable_reason": None,
                            "issue_summary": _safe_str(latest_h.get("summary_text")),
                            "summary_text": _safe_str(latest_h.get("summary_text")),
                            "source_document": _safe_str(latest_h.get("source_document")),
                            "evidence": {
                                "source_document": _safe_str(latest_h.get("source_document")),
                                "evidence_excerpt": _safe_str(latest_h.get("evidence_excerpt")),
                            },
                            "history": exact_day_hist,
                        }
                    )

                expected_open = int(case_row.get("current_issue_count") or 0)
                expected_rectified = int(case_row.get("rectified_issue_count") or 0)
                expected_unver = 0 if restricted_viewer else int(case_row.get("unverifiable_issue_count") or 0)
                actual_open = sum(1 for x in as_of_tracks if x.get("track_status") in {"new", "persisting"})
                actual_rectified = sum(1 for x in as_of_tracks if x.get("track_status") == "rectified")
                actual_unver = sum(1 for x in as_of_tracks if x.get("track_status") == "unverifiable")
                if (
                    incomplete_history_evidence
                    or actual_open != expected_open
                    or actual_rectified != expected_rectified
                    or actual_unver != expected_unver
                ):
                    snapshot_available = False
                    snapshot_notice = (
                        f"所选质控日（{target_d}）缺少完整历史问题快照，无法还原当日明细，已禁止借用当前状态或重新推导判定。"
                    )
                    as_of_tracks = []

        # 单独归集 target_d 之后的后续变化（明确分区、带时间标识，绝不计入当日汇总）
        as_of_by_key = {
            (_safe_str(x.get("rule_id")).upper(), _safe_str(x.get("issue_object_key"), default="case_singleton")): x
            for x in as_of_tracks
        }
        for t in tracks:
            first_d = _safe_str(t.get("first_seen_date") or t.get("first_seen_at"))[:10]
            last_d = _safe_str(t.get("last_checked_date") or t.get("last_checked_at"))[:10]
            rect_d = _safe_str(t.get("rectified_at"))[:10]
            t_key = (_safe_str(t.get("rule_id")).upper(), _safe_str(t.get("issue_object_key"), default="case_singleton"))
            t_state = _safe_str(t.get("track_status") or t.get("status")).lower()
            if first_d and first_d > target_d:
                subsequent_tracks.append(
                    {
                        **t,
                        "status": t_state,
                        "change_type": "newly_discovered_after",
                        "change_label": f"{first_d} 首次发现（晚于所选日 {target_d}）",
                    }
                )
            elif last_d and last_d > target_d:
                prev_item = as_of_by_key.get(t_key)
                prev_state = _safe_str((prev_item or {}).get("track_status")).lower()
                if t_state == "rectified" and rect_d and rect_d > target_d:
                    subsequent_tracks.append(
                        {
                            **t,
                            "status": t_state,
                            "change_type": "rectified_after",
                            "change_label": f"{rect_d} 后续已整改（截至 {last_d}）",
                        }
                    )
                elif prev_state and (prev_state != t_state or t_state in {"persisting", "unverifiable"}):
                    subsequent_tracks.append(
                        {
                            **t,
                            "status": t_state,
                            "change_type": "updated_after",
                            "change_label": f"截至 {last_d} 持续存在" if t_state == "persisting" else f"截至 {last_d} 状态更新",
                        }
                    )

    counts = summarize_tracks_counts(as_of_tracks)

    return success_response(
        data={
            "case_ref": {
                "institute_id": iid,
                "patient_id": pid,
                "visit_id": vid,
            },
            "roster_status": case_row["roster_status"],
            "is_trial": bool(case_row["is_trial"]),
            "selected_qc_date": selected_qc_date,
            "latest_qc_date": latest_qc_date,
            "is_historical_view": is_historical_view,
            "snapshot_available": snapshot_available,
            "snapshot_notice": snapshot_notice,
            "summary": {
                "current_open": counts["current_open"],
                "new_count": counts["new_count"],
                "persisting_count": counts["persisting_count"],
                "rectified_count": counts["rectified_count"],
                "unverifiable_count": 0 if restricted_viewer else counts["unverifiable_count"],
            },
            "tracks": as_of_tracks,
            "subsequent_tracks": subsequent_tracks,
            "history_runs": history_runs,
        },
        message="获取跨日整改追踪成功",
        trace_id=get_trace_id(request),
    )


def _workspace_service(request: Optional[Request] = None) -> Any:
    if request is not None:
        injected = getattr(request.app.state, "custom_qc_workspace_service", None)
        if injected is not None:
            return injected
    return None


def _try_load_historical_batch_job_result(
    *,
    job_id: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    current_user: Mapping[str, Any],
    workspace: Any = None,
    target_job: Optional[Mapping[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """委托 running_qc_snapshot_reader 按精确历史尝试（get_batch_job_attempt）读取单病历结果。"""
    return try_load_historical_batch_job_result(
        job_id=job_id,
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=visit_id,
        current_user=current_user,
        workspace=workspace,
        target_job=target_job,
    )


_default_try_load_historical_batch_job_result = _try_load_historical_batch_job_result


def _check_historical_document_snapshot_exists(
    *,
    job_id: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    fallback_job_id: Optional[str] = None,
) -> bool:
    """委托 running_qc_snapshot_reader 经 case_material_snapshot.load_reference 独立核验历史原文快照。"""
    exists, _meta, _resolved = check_historical_document_snapshot(
        job_id=job_id,
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=visit_id,
        fallback_job_id=fallback_job_id,
    )
    return exists


def _enforce_snapshot_institute_access(
    *,
    actor: Mapping[str, Any],
    institute_id: Optional[str],
) -> None:
    if (
        institute_id
        and not actor.get("is_global_institute")
        and actor.get("institute_id")
        and _safe_str(institute_id) != _safe_str(actor.get("institute_id"))
    ):
        raise HTTPException(status_code=403, detail="无权访问其他机构的历史质控快照")


def _validate_explicit_job_id_when_case_missing(
    *,
    dataset: Mapping[str, Any],
    requested_job_id: Optional[str],
    institute_id: Optional[str],
    workspace: Any,
) -> None:
    req_jid = _safe_str(requested_job_id)
    if not req_jid:
        return
    official_by_inst = dataset.get("official_runs_by_institute") or {}
    candidate_runs: list[Mapping[str, Any]] = []
    if institute_id and _safe_str(institute_id) in official_by_inst:
        candidate_runs.append(official_by_inst[_safe_str(institute_id)])
    else:
        candidate_runs.extend(official_by_inst.values())
    if not candidate_runs:
        raise HTTPException(
            status_code=422,
            detail=f"所选质控日无正式冻结批次，请求的批次编号（{req_jid}）不匹配",
        )
    for run in candidate_runs:
        try:
            resolve_historical_job_lineage(
                official_run=run,
                case_row=None,
                identity=("", "", ""),
                requested_job_id=req_jid,
                workspace=workspace,
            )
            return
        except SnapshotBatchMismatchError:
            continue
        except SnapshotReadError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    raise HTTPException(
        status_code=422,
        detail=f"请求的批次编号（{req_jid}）与所选质控日正式冻结批次不匹配，已拒绝跨日读取",
    )


@router.get("/records/{visit_id}/snapshot-result")
async def get_running_qc_record_snapshot_result(
    request: Request,
    visit_id: str,
    qc_date: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
    institute_id: Optional[str] = Query(default=None, max_length=128),
    patient_id: Optional[str] = Query(default=None, max_length=128),
    source_id: Optional[str] = Query(default=None, max_length=64),
    job_id: Optional[str] = Query(default=None, max_length=128),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """按指定质控日读取运行病历当日冻结快照结果与原文快照可用性；绝不静默返回其他日期或最新结果。"""
    resolved_source = _resolve_running_source_id(request, source_id)
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=False
    )
    _enforce_snapshot_institute_access(actor=actor, institute_id=institute_id)
    is_scoped_viewer = isinstance(case_scope, (DepartmentCaseScope, DoctorCaseScope))
    workspace = _workspace_service(request)

    dataset = await run_in_threadpool(
        _build_merged_records_dataset,
        request,
        source_id=resolved_source,
        qc_date=qc_date,
        actor=actor,
        case_scope=case_scope,
        restricted_viewer=restricted_viewer,
    )
    latest_qc_date = (
        dataset["available_official_dates"][0]
        if dataset.get("available_official_dates")
        else (dataset["available_dates"][0] if dataset.get("available_dates") else dataset.get("qc_date"))
    )
    is_historical_view = bool(
        latest_qc_date and qc_date[:10] < _safe_str(latest_qc_date)[:10]
    )

    matches = [
        r
        for r in dataset["records"]
        if r["visit_id"] == visit_id
        and (not institute_id or r["institute_id"] == institute_id)
        and (not patient_id or r["patient_id"] == patient_id)
    ]

    if not matches:
        if is_scoped_viewer:
            raise HTTPException(status_code=404, detail="未找到可访问的运行病历历史快照")
        await run_in_threadpool(
            _validate_explicit_job_id_when_case_missing,
            dataset=dataset,
            requested_job_id=job_id,
            institute_id=institute_id,
            workspace=workspace,
        )
        return success_response(
            data={
                "case_ref": {
                    "institute_id": _safe_str(institute_id),
                    "patient_id": _safe_str(patient_id),
                    "visit_id": visit_id,
                },
                "qc_date": qc_date,
                "latest_qc_date": latest_qc_date,
                "is_historical_view": is_historical_view,
                "snapshot_available": False,
                "snapshot_mode": "unavailable",
                "snapshot_notice": f"所选质控日（{qc_date}）缺少该病历的冻结快照，当日快照不可回看，已禁止展示其他日期或最新结果。",
                "has_document_snapshot": False,
                "document_snapshot_captured_at": None,
                "document_snapshot_notice": f"所选质控日（{qc_date}）未保存当日病历原文快照，当日快照不可回看，已禁止静默展示当前最新病历。",
                "visibility_notice": None,
                "job_id": _safe_str(job_id) or None,
                "root_job_id": None,
                "material_job_id": None,
                "record_ref": None,
                "evaluation_cutoff": dataset.get("evaluation_cutoff"),
                "completed_at": None,
                "qc_execution_status": "not_run",
                "read_only": True,
                "summary": {
                    "current_issue_count": 0,
                    "new_issue_count": 0,
                    "persisting_issue_count": 0,
                    "rectified_issue_count": 0,
                    "unverifiable_issue_count": 0,
                },
                "items": [],
                "result_payload": None,
            },
            message="当日快照不可回看",
            trace_id=get_trace_id(request),
        )

    if len(matches) > 1:
        raise HTTPException(
            status_code=422,
            detail="存在多条同住院号病历，请传入完整 institute_id 与 patient_id",
        )

    case_row = matches[0]
    iid, pid, vid = case_row["institute_id"], case_row["patient_id"], case_row["visit_id"]
    selected_run = (
        (dataset.get("official_runs_by_institute") or {}).get(iid)
        or (dataset.get("frozen_run_by_case_key") or {}).get((iid, pid, vid))
        or dataset.get("selected_run")
    )
    has_frozen_case = bool(
        selected_run is not None
        and (iid, pid, vid) in (dataset.get("frozen_case_keys") or set())
    )

    # T11/T18/T19：严格按服务端确定的 qc_date 正式冻结批次及其合法根/分片血缘校验 job_id，错配即 422 拒绝
    try:
        lineage = await run_in_threadpool(
            resolve_historical_job_lineage,
            official_run=selected_run if has_frozen_case else None,
            case_row=case_row if has_frozen_case else None,
            identity=(iid, pid, vid),
            requested_job_id=job_id,
            workspace=workspace,
        )
    except SnapshotBatchMismatchError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SnapshotReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    target_job_id = lineage.target_shard_job_id or lineage.authoritative_job_id or ""
    completed_at = (
        _safe_str((selected_run or {}).get("finished_at") or (selected_run or {}).get("updated_at"))
        or _safe_str(case_row.get("latest_qc_time"))
        or None
    )
    summary_counts = {
        "current_issue_count": int(case_row.get("current_issue_count") or 0),
        "new_issue_count": int(case_row.get("new_issue_count") or 0),
        "persisting_issue_count": int(case_row.get("persisting_issue_count") or 0),
        "rectified_issue_count": int(case_row.get("rectified_issue_count") or 0),
        "unverifiable_issue_count": (
            0 if restricted_viewer else int(case_row.get("unverifiable_issue_count") or 0)
        ),
    }

    async def _probe_doc_snapshot() -> tuple[bool, Optional[dict[str, Any]], Optional[str]]:
        if not (lineage.material_job_id or target_job_id):
            return False, None, None
        try:
            return await run_in_threadpool(
                check_historical_document_snapshot,
                job_id=lineage.material_job_id or target_job_id,
                fallback_job_id=target_job_id,
                institute_id=iid,
                patient_id=pid,
                visit_id=vid,
            )
        except SnapshotReadError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    if not has_frozen_case or selected_run is None:
        has_doc_snap, doc_ref_meta, resolved_mat_job_id = await _probe_doc_snapshot()
        return success_response(
            data={
                "case_ref": {"institute_id": iid, "patient_id": pid, "visit_id": vid},
                "qc_date": qc_date,
                "latest_qc_date": latest_qc_date,
                "is_historical_view": is_historical_view,
                "snapshot_available": False,
                "snapshot_mode": "unavailable",
                "snapshot_notice": f"所选质控日（{qc_date}）缺少该病历的冻结快照，当日快照不可回看，已禁止展示其他日期或最新结果。",
                "result_degraded": False,
                "degraded_reason": None,
                "has_document_snapshot": has_doc_snap,
                "document_snapshot_captured_at": (doc_ref_meta or {}).get("captured_at"),
                "document_snapshot_notice": (
                    None
                    if has_doc_snap
                    else f"所选质控日（{qc_date}）未保存当日病历原文快照，当日快照不可回看，已禁止静默展示当前最新病历。"
                ),
                "visibility_notice": None,
                "job_id": lineage.authoritative_job_id,
                "root_job_id": lineage.root_job_id,
                "material_job_id": resolved_mat_job_id or lineage.material_job_id,
                "record_ref": None,
                "evaluation_cutoff": dataset.get("evaluation_cutoff"),
                "completed_at": completed_at,
                "qc_execution_status": _safe_str(case_row.get("qc_status"), default="not_run"),
                "read_only": True,
                "summary": summary_counts,
                "items": [],
                "result_payload": None,
            },
            message="当日快照不可回看",
            trace_id=get_trace_id(request),
        )

    # 1. 优先按精确历史尝试（get_batch_job_attempt + 分片定位）读取完整单病历结果快照（T18/T19）
    batch_degradation: Optional[dict[str, Any]] = None
    try:
        if _try_load_historical_batch_job_result is _default_try_load_historical_batch_job_result:
            batch_saved_payload, batch_degradation = await run_in_threadpool(
                load_historical_batch_job_result_with_meta,
                job_id=target_job_id,
                institute_id=iid,
                patient_id=pid,
                visit_id=vid,
                current_user=current_user,
                workspace=workspace,
                target_job=lineage.target_job,
            )
        else:
            batch_saved_payload = await run_in_threadpool(
                _try_load_historical_batch_job_result,
                job_id=target_job_id,
                institute_id=iid,
                patient_id=pid,
                visit_id=vid,
                current_user=current_user,
                workspace=workspace,
                target_job=lineage.target_job,
            )
    except SnapshotReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if batch_saved_payload is not None:
        has_doc_snap, doc_ref_meta, resolved_mat_job_id = await _probe_doc_snapshot()

        projected_items = list(batch_saved_payload.get("items") or [])
        visibility_notice = (
            RESTRICTED_EMPTY_VISIBILITY_NOTICE
            if (restricted_viewer and not projected_items)
            else None
        )
        return success_response(
            data={
                "case_ref": {"institute_id": iid, "patient_id": pid, "visit_id": vid},
                "qc_date": qc_date,
                "latest_qc_date": latest_qc_date,
                "is_historical_view": is_historical_view,
                "snapshot_available": True,
                "snapshot_mode": "batch_job_saved",
                "snapshot_notice": None,
                "result_degraded": False,
                "degraded_reason": None,
                "has_document_snapshot": has_doc_snap,
                "document_snapshot_captured_at": (doc_ref_meta or {}).get("captured_at"),
                "document_snapshot_notice": (
                    None
                    if has_doc_snap
                    else f"所选质控日（{qc_date} · 批次 {lineage.authoritative_job_id or target_job_id}）未保存当日病历原文快照，当日病历快照不可回看，已禁止静默展示当前最新病历。"
                ),
                "visibility_notice": visibility_notice,
                "job_id": lineage.authoritative_job_id or target_job_id,
                "root_job_id": lineage.root_job_id,
                "material_job_id": resolved_mat_job_id or lineage.material_job_id,
                "record_ref": _safe_str(batch_saved_payload.get("record_ref")) or None,
                "evaluation_cutoff": selected_run.get("evaluation_cutoff") or dataset.get("evaluation_cutoff"),
                "completed_at": batch_saved_payload.get("completed_at") or completed_at,
                "qc_execution_status": _safe_str(case_row.get("qc_status"), default="completed"),
                "read_only": True,
                "summary": summary_counts,
                "items": projected_items,
                "result_payload": batch_saved_payload,
            },
            message="获取历史质控日批次快照成功",
            trace_id=get_trace_id(request),
        )

    # 2. 次选读取 071 每日冻结病例与问题快照（独立核验原文快照 T12/T20，统一走权威角色投影 T13）
    exec_status = _safe_str(case_row.get("qc_status"), default="not_run").lower()
    if exec_status in {"failed", "not_run", "blocked"}:
        # 即使当日质控执行失败，仍须独立核验当日冻结病历原文快照是否已保存，禁止误报无历史原文
        has_doc_snap, doc_ref_meta, resolved_mat_job_id = await _probe_doc_snapshot()
        return success_response(
            data={
                "case_ref": {"institute_id": iid, "patient_id": pid, "visit_id": vid},
                "qc_date": qc_date,
                "latest_qc_date": latest_qc_date,
                "is_historical_view": is_historical_view,
                "snapshot_available": False,
                "snapshot_mode": "unavailable",
                "snapshot_notice": f"该病历在所选质控日（{qc_date}）未完成质控执行，当日结果快照不可回看，已禁止展示其他日期或最新结果。",
                "result_degraded": False,
                "degraded_reason": None,
                "has_document_snapshot": has_doc_snap,
                "document_snapshot_captured_at": (doc_ref_meta or {}).get("captured_at"),
                "document_snapshot_notice": (
                    None
                    if has_doc_snap
                    else f"所选质控日（{qc_date}）未保存当日病历原文快照，当日快照不可回看，已禁止静默展示当前最新病历。"
                ),
                "visibility_notice": None,
                "job_id": lineage.authoritative_job_id,
                "root_job_id": lineage.root_job_id,
                "material_job_id": resolved_mat_job_id or lineage.material_job_id,
                "record_ref": None,
                "evaluation_cutoff": selected_run.get("evaluation_cutoff") or dataset.get("evaluation_cutoff"),
                "completed_at": completed_at,
                "qc_execution_status": exec_status,
                "read_only": True,
                "summary": summary_counts,
                "items": [],
                "result_payload": None,
            },
            message="当日快照不可回看",
            trace_id=get_trace_id(request),
        )

    snap_store = _snapshot_store(request)
    stored_case_rows = await run_in_threadpool(
        snap_store.list_case_snapshots,
        run_ids=[selected_run["id"]],
        source_id=resolved_source,
        institute_id=iid,
    )
    matched_071_case = next(
        (
            c
            for c in stored_case_rows
            if _safe_str(c.get("institute_id")) == iid
            and _safe_str(c.get("patient_id")) == pid
            and _safe_str(c.get("visit_id")) == vid
            and bool(c.get("is_trial")) == bool(case_row["is_trial"])
        ),
        None,
    )

    raw_outcomes: list[Mapping[str, Any]] = []
    if matched_071_case is not None and isinstance(matched_071_case.get("rule_outcomes"), list):
        raw_outcomes = [r for r in matched_071_case["rule_outcomes"] if isinstance(r, Mapping)]
    elif isinstance(selected_run.get("summary"), Mapping):
        for raw_c in selected_run["summary"].get("case_snapshots") or []:
            if (
                isinstance(raw_c, Mapping)
                and _safe_str(raw_c.get("institute_id")) == iid
                and _safe_str(raw_c.get("patient_id")) == pid
                and _safe_str(raw_c.get("visit_id")) == vid
                and isinstance(raw_c.get("rule_outcomes"), list)
            ):
                raw_outcomes = [r for r in raw_c["rule_outcomes"] if isinstance(r, Mapping)]
                break

    if not raw_outcomes:
        has_doc_snap, doc_ref_meta, resolved_mat_job_id = await _probe_doc_snapshot()
        return success_response(
            data={
                "case_ref": {"institute_id": iid, "patient_id": pid, "visit_id": vid},
                "qc_date": qc_date,
                "latest_qc_date": latest_qc_date,
                "is_historical_view": is_historical_view,
                "snapshot_available": False,
                "snapshot_mode": "unavailable",
                "snapshot_notice": f"所选质控日（{qc_date}）未保存逐条规则冻结快照，当日快照不可回看，已禁止展示其他日期或最新结果。",
                "result_degraded": bool(batch_degradation and batch_degradation.get("degraded")),
                "degraded_reason": (
                    None
                    if restricted_viewer
                    else (batch_degradation.get("reason_code") if batch_degradation else None)
                ),
                "has_document_snapshot": has_doc_snap,
                "document_snapshot_captured_at": (doc_ref_meta or {}).get("captured_at"),
                "document_snapshot_notice": (
                    None
                    if has_doc_snap
                    else f"所选质控日（{qc_date}）未保存当日病历原文快照，当日快照不可回看，已禁止静默展示当前最新病历。"
                ),
                "visibility_notice": None,
                "job_id": lineage.authoritative_job_id,
                "root_job_id": lineage.root_job_id,
                "material_job_id": resolved_mat_job_id or lineage.material_job_id,
                "record_ref": None,
                "evaluation_cutoff": selected_run.get("evaluation_cutoff") or dataset.get("evaluation_cutoff"),
                "completed_at": completed_at,
                "qc_execution_status": exec_status,
                "read_only": True,
                "summary": summary_counts,
                "items": [],
                "result_payload": None,
            },
            message="当日快照不可回看",
            trace_id=get_trace_id(request),
        )

    stored_issue_rows = (
        await run_in_threadpool(
            snap_store.list_issue_snapshots,
            run_ids=[selected_run["id"]],
            source_id=resolved_source,
            institute_id=iid,
        )
        if matched_071_case is not None
        else []
    )
    issues_by_rule: dict[str, list[dict[str, Any]]] = {}
    for row in stored_issue_rows:
        if (
            _safe_str(row.get("institute_id")) != iid
            or _safe_str(row.get("patient_id")) != pid
            or _safe_str(row.get("visit_id")) != vid
            or bool(row.get("is_trial")) != bool(case_row["is_trial"])
        ):
            continue
        if isinstance(case_scope, DepartmentCaseScope):
            r_dept = _safe_str(row.get("department"))
            if not r_dept or _normalize_dept(r_dept) != _normalize_dept(
                case_scope.normalized_department()
            ):
                continue
        rid = _safe_str(row.get("rule_id")).upper()
        if rid:
            issues_by_rule.setdefault(rid, []).append(dict(row))

    raw_frozen_items: list[dict[str, Any]] = []
    for outcome in raw_outcomes:
        rid = _safe_str(outcome.get("rule_id")).upper()
        bcode = _safe_str(outcome.get("business_status_code")).upper()
        raw_status = _safe_str(outcome.get("status")).lower()
        if not rid or (not bcode and not raw_status):
            continue
        matched_issues = issues_by_rule.get(rid, [])
        primary_issue = matched_issues[0] if matched_issues else None
        raw_frozen_items.append(
            {
                "rule_id": rid,
                "rule_name": _safe_str(outcome.get("rule_name"), default=rid),
                "source_document": _safe_str(
                    outcome.get("source_document")
                    or (primary_issue or {}).get("source_document")
                ),
                "status": raw_status,
                "business_status_code": bcode,
                "issue_state": _safe_str((primary_issue or {}).get("issue_state")) or None,
                "summary_text": _safe_str((primary_issue or {}).get("summary_text")),
                "evidence_excerpt": _safe_str((primary_issue or {}).get("evidence_excerpt")),
                "remediation_suggestion": _safe_str((primary_issue or {}).get("remediation_suggestion")),
                "first_seen_date": _safe_str((primary_issue or {}).get("first_seen_date")) or None,
                "rectified_at": (primary_issue or {}).get("rectified_at"),
            }
        )

    # A5/T13：071 冻结快照统一走权威 result_role_projection 角色投影，绝不向普通医生泄露 S01/S03 或工程诊断
    frozen_items, visibility_notice = project_snapshot_items_for_viewer(
        raw_frozen_items,
        current_user=current_user,
    )

    # A4/T12 & T20：071 冻结快照分支同样独立核验 case_material_snapshot 原文快照可用性
    has_doc_snap, doc_ref_meta, resolved_mat_job_id = await _probe_doc_snapshot()

    is_degraded_fallback = bool(batch_degradation and batch_degradation.get("degraded"))
    degraded_reason_code = (
        _safe_str(batch_degradation.get("reason_code"))
        if is_degraded_fallback and isinstance(batch_degradation, Mapping)
        else ""
    )
    degraded_snapshot_notice: Optional[str] = None
    if is_degraded_fallback:
        if restricted_viewer:
            degraded_snapshot_notice = (
                f"所选质控日（{qc_date}）完整批次结果快照读取异常，已降级展示当日冻结日报事实，仅供参考。"
            )
        else:
            reason_suffix = f"（{degraded_reason_code}）" if degraded_reason_code else ""
            degraded_snapshot_notice = (
                f"所选质控日（{qc_date} · 批次 {lineage.authoritative_job_id or target_job_id}）"
                f"完整批次结果快照读取异常{reason_suffix}，已降级展示当日 071 冻结日报事实。"
            )

    return success_response(
        data={
            "case_ref": {"institute_id": iid, "patient_id": pid, "visit_id": vid},
            "qc_date": qc_date,
            "latest_qc_date": latest_qc_date,
            "is_historical_view": is_historical_view,
            "snapshot_available": True,
            "snapshot_mode": "frozen_daily_snapshot",
            "snapshot_notice": degraded_snapshot_notice,
            "result_degraded": is_degraded_fallback,
            "degraded_reason": (
                None if restricted_viewer else (degraded_reason_code or None)
            ),
            "has_document_snapshot": has_doc_snap,
            "document_snapshot_captured_at": (doc_ref_meta or {}).get("captured_at"),
            "document_snapshot_notice": (
                None
                if has_doc_snap
                else (
                    f"所选质控日（{qc_date} · 批次 {lineage.authoritative_job_id or selected_run['id']}）未保存当日病历原文快照，"
                    "当日病历快照不可回看，已禁止静默展示当前最新病历。"
                )
            ),
            "visibility_notice": visibility_notice,
            "job_id": lineage.authoritative_job_id or None,
            "root_job_id": lineage.root_job_id,
            "material_job_id": resolved_mat_job_id or lineage.material_job_id,
            "record_ref": None,
            "evaluation_cutoff": selected_run.get("evaluation_cutoff") or dataset.get("evaluation_cutoff"),
            "completed_at": completed_at,
            "qc_execution_status": exec_status,
            "read_only": True,
            "summary": summary_counts,
            "items": frozen_items,
            "result_payload": None,
        },
        message="获取历史质控日冻结快照成功",
        trace_id=get_trace_id(request),
    )


@router.get("/records/{visit_id}/snapshot-documents")
async def get_running_qc_record_snapshot_documents(
    request: Request,
    visit_id: str,
    qc_date: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$"),
    institute_id: Optional[str] = Query(default=None, max_length=128),
    patient_id: Optional[str] = Query(default=None, max_length=128),
    source_id: Optional[str] = Query(default=None, max_length=64),
    job_id: Optional[str] = Query(default=None, max_length=128),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """按指定质控日读取当日冻结保存的历史病历原文快照（A4 / T12 / T19 / T20，绝不回退 current）。"""
    resolved_source = _resolve_running_source_id(request, source_id)
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=False
    )
    _enforce_snapshot_institute_access(actor=actor, institute_id=institute_id)
    is_scoped_viewer = isinstance(case_scope, (DepartmentCaseScope, DoctorCaseScope))
    workspace = _workspace_service(request)

    dataset = await run_in_threadpool(
        _build_merged_records_dataset,
        request,
        source_id=resolved_source,
        qc_date=qc_date,
        actor=actor,
        case_scope=case_scope,
        restricted_viewer=restricted_viewer,
    )
    latest_qc_date = (
        dataset["available_official_dates"][0]
        if dataset.get("available_official_dates")
        else (dataset["available_dates"][0] if dataset.get("available_dates") else dataset.get("qc_date"))
    )
    is_historical_view = bool(
        latest_qc_date and qc_date[:10] < _safe_str(latest_qc_date)[:10]
    )

    matches = [
        r
        for r in dataset["records"]
        if r["visit_id"] == visit_id
        and (not institute_id or r["institute_id"] == institute_id)
        and (not patient_id or r["patient_id"] == patient_id)
    ]

    if not matches:
        if is_scoped_viewer:
            raise HTTPException(status_code=404, detail="未找到可访问的运行病历历史原文快照")
        await run_in_threadpool(
            _validate_explicit_job_id_when_case_missing,
            dataset=dataset,
            requested_job_id=job_id,
            institute_id=institute_id,
            workspace=workspace,
        )
        return success_response(
            data={
                "case_ref": {
                    "institute_id": _safe_str(institute_id),
                    "patient_id": _safe_str(patient_id),
                    "visit_id": visit_id,
                },
                "qc_date": qc_date,
                "latest_qc_date": latest_qc_date,
                "is_historical_view": is_historical_view,
                "job_id": _safe_str(job_id) or None,
                "root_job_id": None,
                "material_job_id": None,
                "evaluation_cutoff": dataset.get("evaluation_cutoff"),
                "captured_at": None,
                "fingerprint": None,
                "snapshot_available": False,
                "source_view": "historical_snapshot",
                "read_only": True,
                "document_snapshot_notice": f"所选质控日（{qc_date}）未保存当日病历原文快照，当日快照不可回看，已禁止静默展示当前最新病历。",
                "documents": [],
            },
            message="当日病历原文快照不可回看",
            trace_id=get_trace_id(request),
        )

    if len(matches) > 1:
        raise HTTPException(
            status_code=422,
            detail="存在多条同住院号病历，请传入完整 institute_id 与 patient_id",
        )

    case_row = matches[0]
    iid, pid, vid = case_row["institute_id"], case_row["patient_id"], case_row["visit_id"]
    selected_run = (
        (dataset.get("official_runs_by_institute") or {}).get(iid)
        or (dataset.get("frozen_run_by_case_key") or {}).get((iid, pid, vid))
        or dataset.get("selected_run")
    )
    has_frozen_case = bool(
        selected_run is not None
        and (iid, pid, vid) in (dataset.get("frozen_case_keys") or set())
    )

    try:
        lineage = await run_in_threadpool(
            resolve_historical_job_lineage,
            official_run=selected_run if has_frozen_case else None,
            case_row=case_row if has_frozen_case else None,
            identity=(iid, pid, vid),
            requested_job_id=job_id,
            workspace=workspace,
        )
    except SnapshotBatchMismatchError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SnapshotReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if not has_frozen_case or selected_run is None:
        return success_response(
            data={
                "case_ref": {"institute_id": iid, "patient_id": pid, "visit_id": vid},
                "qc_date": qc_date,
                "latest_qc_date": latest_qc_date,
                "is_historical_view": is_historical_view,
                "job_id": lineage.authoritative_job_id,
                "root_job_id": lineage.root_job_id,
                "material_job_id": lineage.material_job_id,
                "evaluation_cutoff": dataset.get("evaluation_cutoff"),
                "captured_at": None,
                "fingerprint": None,
                "snapshot_available": False,
                "source_view": "historical_snapshot",
                "read_only": True,
                "document_snapshot_notice": f"所选质控日（{qc_date}）缺少冻结批次，当日病历原文快照不可回看，已禁止静默展示当前最新病历。",
                "documents": [],
            },
            message="当日病历原文快照不可回看",
            trace_id=get_trace_id(request),
        )

    try:
        loaded = await run_in_threadpool(
            load_historical_document_snapshot,
            job_id=lineage.material_job_id or lineage.target_shard_job_id or "",
            fallback_job_id=lineage.target_shard_job_id,
            institute_id=iid,
            patient_id=pid,
            visit_id=vid,
        )
    except SnapshotReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if loaded is None:
        return success_response(
            data={
                "case_ref": {"institute_id": iid, "patient_id": pid, "visit_id": vid},
                "qc_date": qc_date,
                "latest_qc_date": latest_qc_date,
                "is_historical_view": is_historical_view,
                "job_id": lineage.authoritative_job_id,
                "root_job_id": lineage.root_job_id,
                "material_job_id": lineage.material_job_id,
                "evaluation_cutoff": selected_run.get("evaluation_cutoff") or dataset.get("evaluation_cutoff"),
                "captured_at": None,
                "fingerprint": None,
                "snapshot_available": False,
                "source_view": "historical_snapshot",
                "read_only": True,
                "document_snapshot_notice": (
                    f"所选质控日（{qc_date} · 批次 {lineage.authoritative_job_id or selected_run['id']}）未保存当日病历原文快照，"
                    "当日病历快照不可回看，已禁止静默展示当前最新病历。"
                ),
                "documents": [],
            },
            message="当日病历原文快照不可回看",
            trace_id=get_trace_id(request),
        )

    return success_response(
        data={
            "case_ref": {"institute_id": iid, "patient_id": pid, "visit_id": vid},
            "qc_date": qc_date,
            "latest_qc_date": latest_qc_date,
            "is_historical_view": is_historical_view,
            "job_id": lineage.authoritative_job_id,
            "root_job_id": lineage.root_job_id,
            "material_job_id": loaded["material_job_id"],
            "evaluation_cutoff": selected_run.get("evaluation_cutoff") or dataset.get("evaluation_cutoff"),
            "captured_at": loaded["captured_at"],
            "fingerprint": loaded["fingerprint"],
            "snapshot_available": True,
            "source_view": "historical_snapshot",
            "read_only": True,
            "document_snapshot_notice": None,
            "documents": loaded["documents"],
        },
        message="获取历史质控日病历原文快照成功",
        trace_id=get_trace_id(request),
    )


class ManualRecordRefInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    institute_id: str = Field(min_length=1, max_length=128)
    patient_id: str = Field(min_length=1, max_length=128)
    visit_id: str = Field(min_length=1, max_length=128)


class ManualRunningQCRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: Optional[str] = Field(default=None, max_length=64)
    request_id: Optional[str] = Field(default=None, min_length=1, max_length=128)
    record_refs: List[ManualRecordRefInput] = Field(min_length=1, max_length=200)
    rule_ids: Optional[List[str]] = Field(default=None, max_length=100)
    evaluation_cutoff: Optional[str] = Field(default=None, max_length=32)


def _filter_running_rules_for_manual(rule_ids: Optional[Sequence[str]]) -> tuple[list[str], list[str]]:
    """自动剔除 E 组 6 条终末专属规则与 28 条暂停规则。"""
    try:
        from ..services.running_qc_rules import (
            RUNNING_TERMINAL_ONLY_RULE_IDS,
            filter_running_executable_rule_ids,
        )

        terminal_only = frozenset(str(r).strip().upper() for r in RUNNING_TERMINAL_ONLY_RULE_IDS)
        if rule_ids:
            cleaned = [str(r).strip().upper() for r in rule_ids if str(r).strip()]
            blocked = [r for r in cleaned if r in terminal_only]
            return list(filter_running_executable_rule_ids(cleaned)), blocked
        return [], []
    except Exception:
        terminal_only = FALLBACK_RUNNING_TERMINAL_ONLY_RULE_IDS
        if not rule_ids:
            return [], []
        cleaned = [str(r).strip().upper() for r in rule_ids if str(r).strip()]
        blocked = [r for r in cleaned if r in terminal_only]
        non_terminal = [r for r in cleaned if r not in terminal_only]
        active, _paused = partition_luxian_0609_rule_scope(non_terminal) if non_terminal else ((), ())
        return list(active), blocked


async def _evaluate_single_running_case(
    case: Any,
    *,
    rule_ids: Optional[Sequence[str]],
    llm_client: Any,
    settings: Any,
    cache: Any = None,
) -> list[dict[str, Any]]:
    """优先调用 @rules-engine 的 evaluate_running_case，兼容降级到 evaluate_trial。"""
    from ..services import running_qc as running_qc_mod

    evaluate_fn = getattr(running_qc_mod, "evaluate_running_case", None)
    if callable(evaluate_fn):
        raw_result = await evaluate_fn(
            case,
            rule_ids=tuple(rule_ids) if rule_ids else None,
            llm_client=llm_client,
            settings=settings,
            cache=cache,
        )
        if isinstance(raw_result, Mapping):
            items = raw_result.get("results") or raw_result.get("items") or []
            return [dict(item) for item in items if isinstance(item, Mapping)]
        if isinstance(raw_result, Sequence):
            return [dict(item) for item in raw_result if isinstance(item, Mapping)]
        return []

    # 兼容预研版 evaluate_trial（在 rules-engine 合并前提供可用适配）
    checks = await evaluate_trial(case, llm_client=llm_client, settings=settings)
    items: list[dict[str, Any]] = []
    for chk in checks:
        if not isinstance(chk, Mapping):
            continue
        phase = _safe_str(chk.get("phase"))
        code = _safe_str(chk.get("code"))
        if phase == "evaluated" and code:
            status = (
                "non_compliant"
                if code == "S02"
                else "compliant"
                if code == "S01"
                else "not_applicable"
                if code == "S03"
                else "data_gap"
                if code == "S04"
                else "uncertain"
                if code == "S05"
                else "not_executed"
            )
            items.append(
                {
                    "rule_id": chk.get("rule_id"),
                    "status": status,
                    "business_status_code": code,
                    "business_status_label": chk.get("label", ""),
                }
            )
        elif phase == "not_due":
            items.append(
                {
                    "rule_id": chk.get("rule_id"),
                    "status": "not_executed",
                    "business_status_code": "S06",
                    "reason_code": "evaluation_window_not_mature",
                }
            )
        elif phase in {"need_coverage", "need_clock", "need_document"}:
            items.append(
                {
                    "rule_id": chk.get("rule_id"),
                    "status": "data_gap",
                    "business_status_code": "S04",
                    "reason_code": phase,
                }
            )
    return items


@router.post("/jobs/manual")
async def create_manual_running_qc_job(
    request: Request,
    payload: ManualRunningQCRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    resolved_source = _resolve_running_source_id(request, payload.source_id)
    inpatient_adapter_active = (
        get_active_inpatient_roster_adapter(request) is not None
        or is_inpatient_roster_adapter_enabled()
    )
    actor, case_scope, restricted_viewer = _resolve_actor_and_scope(
        request, current_user, require_manual_write=True
    )

    requested_rule_ids_explicit = bool(
        payload.rule_ids is not None
        and any(str(r).strip() for r in payload.rule_ids)
    )
    filtered_rule_ids, blocked_terminal_rules = _filter_running_rules_for_manual(payload.rule_ids)
    if blocked_terminal_rules:
        raise HTTPException(
            status_code=422,
            detail=f"运行病历质控不支持终末专属规则（E组）：{', '.join(blocked_terminal_rules)}",
        )
    if requested_rule_ids_explicit and not filtered_rule_ids:
        raise HTTPException(
            status_code=422,
            detail="所选规则均不在运行病历适用可执行范围内（已被阻断或暂停），已拒绝执行",
        )

    dataset = await run_in_threadpool(
        _build_merged_records_dataset,
        request,
        source_id=resolved_source,
        qc_date=None,
        actor=actor,
        case_scope=case_scope,
        restricted_viewer=restricted_viewer,
        manual_scope_keys={
            (ref.institute_id.strip(), ref.patient_id.strip(), ref.visit_id.strip()) for ref in payload.record_refs
        },
    )
    records_by_tri = {
        (r["institute_id"], r["patient_id"], r["visit_id"]): r
        for r in dataset["records"]
    }

    tracking = _tracking_service(request)
    llm_client = getattr(request.app.state, "running_qc_llm_client", None)
    if llm_client is None:
        try:
            from .qc_sichuan import get_qc_service

            qc_svc = await get_qc_service()
            llm_client = getattr(qc_svc, "adjudicator_client", None)
        except Exception:
            llm_client = None
    cache = getattr(request.app.state, "running_qc_cache", None)
    settings = get_settings()

    requested_cutoff_dt: Optional[datetime] = None
    if payload.evaluation_cutoff is not None and _safe_str(payload.evaluation_cutoff):
        requested_cutoff_dt = _parse_datetime(payload.evaluation_cutoff)
        if requested_cutoff_dt is None:
            raise HTTPException(
                status_code=422,
                detail="evaluation_cutoff 格式无效，请使用完整 ISO-8601 时间戳",
            )

    run_uuid = str(uuid4())
    norm_request_id = _safe_str(payload.request_id) or None
    now_shanghai = datetime.now(_SHANGHAI).replace(microsecond=0)
    if inpatient_adapter_active and not payload.evaluation_cutoff:
        default_cutoff = (
            _safe_str(dataset.get("evaluation_cutoff"))
            or f"{now_shanghai.date().isoformat()}T00:00:00+08:00"
        )
    else:
        default_cutoff = payload.evaluation_cutoff or now_shanghai.isoformat()
    effective_query_cutoff = payload.evaluation_cutoff or (default_cutoff if inpatient_adapter_active else None)
    qc_date = default_cutoff[:10]

    blocked_cases: list[dict[str, Any]] = []
    executed_cases: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    seen_refs: set[tuple[str, str, str]] = set()
    # 重放按原请求核验全部病例，不能因当前已出院而丢掉已落账组。
    prepared_cases: list[
        tuple[tuple[str, str], CaseRef, dict[str, Any], str, Optional[Mapping[str, Any]]]
    ] = []
    replay_scope_verified = True
    for ref_in in payload.record_refs:
        ref = CaseRef(ref_in.institute_id.strip(), ref_in.patient_id.strip(), ref_in.visit_id.strip())
        tri = tuple(ref)
        if tri in seen_refs:
            continue
        seen_refs.add(tri)

        # 权限核验：检查是否在授权数据集内或显式授权
        rec = records_by_tri.get(tri)
        if rec is None:
            # 尝试直接按底册读取单份，仍必须通过角色/机构/医生范围核验
            try:
                single_snap = await run_in_threadpool(
                    _read_roster_snapshot,
                    request,
                    resolved_source,
                    ref,
                    effective_query_cutoff,
                    raise_on_error=inpatient_adapter_active,
                )
            except InpatientRosterAdapterError as exc:
                raise HTTPException(
                    status_code=exc.status_code,
                    detail=(
                        "独立在院数据源暂不可用，请稍后重试"
                        if restricted_viewer
                        else exc.user_message
                    ),
                ) from exc
            matched_row = None
            if isinstance(single_snap, Mapping):
                for row in single_snap.get("rows") or []:
                    if (
                        isinstance(row, Mapping)
                        and _safe_str(row.get("institute_id")) == ref.institute_id
                        and _safe_str(row.get("patient_id")) == ref.patient_id
                        and _safe_str(row.get("visit_id")) == ref.visit_id
                    ):
                        matched_row = row
                        break
            if matched_row is None:
                raise HTTPException(status_code=404, detail=f"未找到病历 {ref.visit_id} 或无访问权限")
            rec = _normalize_roster_row(
                matched_row,
                source_id=resolved_source,
                as_of=_safe_str(single_snap.get("as_of"), default=default_cutoff),
            )
            if not _case_allowed_for_actor(rec, actor=actor, case_scope=case_scope):
                raise HTTPException(status_code=403, detail=f"无权对病历 {ref.visit_id} 执行运行质控")

        roster_status = _safe_str(rec.get("roster_status"), default="HIGH").upper()
        # 评价与写入前整批预检：校验单例快照来源、显式截面及最终实时归属权限（防转科后原科室越权执行）
        try:
            pre_snap = await run_in_threadpool(
                _read_roster_snapshot,
                request,
                resolved_source,
                ref,
                effective_query_cutoff,
                raise_on_error=inpatient_adapter_active,
            )
        except InpatientRosterAdapterError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=(
                    "独立在院数据源暂不可用，请稍后重试"
                    if restricted_viewer
                    else exc.user_message
                ),
            ) from exc
        effective_rec = rec
        effective_roster_status = roster_status
        snapshot_cutoff = default_cutoff
        if isinstance(pre_snap, Mapping):
            snapshot_cutoff = _safe_str(pre_snap.get("as_of"), default=default_cutoff)
            snap_source = _safe_str(pre_snap.get("source_id"))
            if snap_source and snap_source != resolved_source:
                raise HTTPException(
                    status_code=422,
                    detail=f"权威底册快照数据源（{snap_source}）与请求数据源（{resolved_source}）不一致，已拒绝执行",
                )
            if requested_cutoff_dt is not None and _safe_str(pre_snap.get("as_of")):
                snap_as_of_dt = _parse_datetime(pre_snap.get("as_of"))
                if (
                    snap_as_of_dt is None
                    or snap_as_of_dt.astimezone(timezone.utc)
                    != requested_cutoff_dt.astimezone(timezone.utc)
                ):
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"请求评价截止时刻（{payload.evaluation_cutoff}）与权威底册快照截面"
                            f"（{_safe_str(pre_snap.get('as_of'))}）不一致，已拒绝跨日执行与入账"
                        ),
                    )
            single_matches = [
                r
                for r in (pre_snap.get("rows") or [])
                if isinstance(r, Mapping)
                and _safe_str(r.get("institute_id")) == ref.institute_id
                and _safe_str(r.get("patient_id")) == ref.patient_id
                and _safe_str(r.get("visit_id")) == ref.visit_id
            ]
            if not snap_source or _parse_datetime(pre_snap.get("as_of")) is None:
                replay_scope_verified = False
            if len(single_matches) == 1:
                live_rec = _normalize_roster_row(
                    single_matches[0],
                    source_id=resolved_source,
                    as_of=_safe_str(pre_snap.get("as_of"), default=default_cutoff),
                )
                # 严格按最终用于评价的单例快照归属复核角色/科室/医生权限，禁止沿用陈旧名单科室放行
                if not _case_allowed_for_actor(live_rec, actor=actor, case_scope=case_scope):
                    raise HTTPException(
                        status_code=403,
                        detail=f"病历 {ref.visit_id} 当前归属与授权范围不一致（可能已转科或权限变更），已拒绝执行",
                    )
                live_status = _safe_str(live_rec.get("roster_status"), default=roster_status).upper()
                merged_rec = dict(rec)
                for attr_field in (
                    "bed_no",
                    "bed_reliable",
                    "patient_name",
                    "sex",
                    "age",
                    "inpat_no",
                    "department",
                    "department_confidence",
                    "attending_doctor",
                    "admission_date",
                    "admission_datetime",
                    "los_days",
                ):
                    if live_rec.get(attr_field) not in (None, ""):
                        merged_rec[attr_field] = live_rec[attr_field]
                merged_rec["department"] = live_rec["department"]
                merged_rec["attending_doctor"] = live_rec["attending_doctor"]
                merged_rec["roster_status"] = live_status
                merged_rec["verified_inpatient"] = live_rec["verified_inpatient"]
                merged_rec["is_trial"] = live_rec["is_trial"]
                effective_rec = merged_rec
                # 名单与单例快照有任一方不准入时，不得新执行。
                if roster_status in _ELIGIBLE_ROSTER_STATUSES:
                    effective_roster_status = live_status
            else:
                replay_scope_verified = False
        else:
            replay_scope_verified = False
        group_key = (ref.institute_id, snapshot_cutoff[:10])
        prepared_cases.append((group_key, ref, effective_rec, effective_roster_status, pre_snap))

    actor_id_for_key = _safe_str(actor.get("actor_id"), default="anonymous")
    canonical_request_fingerprint = hashlib.sha256(
        json.dumps(
            {
                "source_id": resolved_source,
                "actor_id": actor_id_for_key,
                "record_refs": sorted(
                    (
                        ref_in.institute_id.strip(),
                        ref_in.patient_id.strip(),
                        ref_in.visit_id.strip(),
                    )
                    for ref_in in payload.record_refs
                ),
                "rule_ids": sorted(filtered_rule_ids) if requested_rule_ids_explicit else [],
                "explicit_rules": requested_rule_ids_explicit,
                "evaluation_cutoff": _safe_str(payload.evaluation_cutoff),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    def _build_manual_run_key(inst_id: str, group_date: str) -> str:
        if norm_request_id:
            # 绑定操作主体 actor_id + 来源 + 机构 + 业务日，并统一规范化至 <=128 字符，
            # 确保响应 run_id 与落库 070/071 run_id 在长 request_id 场景下完全一致（R4-P0）
            return normalize_run_key(
                f"manual:{resolved_source}:{inst_id}:{group_date}"
                f":u:{actor_id_for_key}:req:{norm_request_id}"
            )
        return normalize_run_key(f"manual:{resolved_source}:{inst_id}:{group_date}:{run_uuid}")

    def _assert_replay_owner_and_fingerprint(existing_run: Mapping[str, Any]) -> None:
        ex_owner = _safe_str(existing_run.get("created_by"))
        if ex_owner and ex_owner != actor_id_for_key:
            raise HTTPException(
                status_code=409,
                detail="相同 request_id 归属于其他操作主体，已拒绝幂等重放",
            )
        ex_summary = existing_run.get("summary") if isinstance(existing_run.get("summary"), Mapping) else {}
        stored_fp = _safe_str(ex_summary.get("request_fingerprint"))
        if stored_fp != canonical_request_fingerprint:
            raise HTTPException(
                status_code=409,
                detail="相同 request_id 对应的病例、规则或评价截止时间与原请求不一致，已拒绝幂等重放",
            )

    def _check_existing_run(existing_run: Mapping[str, Any], group: tuple[str, str]) -> None:
        # 预检找到的旧组和事务内并发命中的旧组必须使用同一套授权检查。
        _assert_replay_owner_and_fingerprint(existing_run)
        if not replay_scope_verified:
            raise HTTPException(status_code=403, detail="无法核实全部病历的当前归属，已拒绝复用历史结果")
        if (
            existing_run.get("source_id") != resolved_source
            or (existing_run.get("institute_id"), existing_run.get("qc_date")) != group
        ):
            raise HTTPException(status_code=409, detail="原复查记录与当前数据源、机构或业务日不一致")

    def _extract_single_replay_payload(
        existing_run: Mapping[str, Any],
        *,
        apply_redaction: bool = True,
    ) -> dict[str, Any]:
        _assert_replay_owner_and_fingerprint(existing_run)
        ex_summary = existing_run.get("summary") if isinstance(existing_run.get("summary"), Mapping) else {}
        stored_resp = ex_summary.get("manual_response")
        ex_snaps = [c for c in (ex_summary.get("case_snapshots") or []) if isinstance(c, Mapping)]
        if isinstance(stored_resp, Mapping):
            replayed = dict(stored_resp)
            replayed["idempotent_replay"] = True
            raw_executed = list(replayed.get("executed_cases") or [])
            raw_errors = list(replayed.get("errors") or [])
            raw_blocked = list(replayed.get("blocked_cases") or [])
            raw_rejected = list(replayed.get("rejected") or [])
            replayed_status = _safe_str(
                replayed.get("status") or existing_run.get("task_status"),
                default="completed",
            )
            replayed_completed = (
                int(replayed["completed_count"])
                if replayed.get("completed_count") is not None
                else len(raw_executed)
            )
            replayed_errors = (
                int(replayed["error_count"])
                if replayed.get("error_count") is not None
                else len(raw_errors)
            )
            replayed_accepted = (
                int(replayed["accepted_count"])
                if replayed.get("accepted_count") is not None
                else (replayed_completed + replayed_errors)
            )
            replayed_rejected = (
                int(replayed["rejected_count"])
                if replayed.get("rejected_count") is not None
                else len(raw_blocked)
            )
            replayed["run_id"] = _safe_str(replayed.get("run_id") or existing_run.get("id"))
            replayed["run_key"] = _safe_str(replayed.get("run_key") or existing_run.get("run_key"))
            replayed["status"] = replayed_status
            replayed["accepted_count"] = replayed_accepted
            replayed["completed_count"] = replayed_completed
            replayed["executed_count"] = replayed_completed
            replayed["error_count"] = replayed_errors
            replayed["rejected_count"] = replayed_rejected
            replayed["blocked_count"] = replayed_rejected
            replayed["executed_cases"] = raw_executed
            replayed["results"] = raw_executed
            replayed["blocked_cases"] = raw_blocked
            replayed["rejected"] = raw_rejected
            replayed["errors"] = [] if (apply_redaction and restricted_viewer) else raw_errors
            replayed["message"] = _build_manual_recheck_message(
                status=replayed_status,
                accepted_count=replayed_accepted,
                completed_count=replayed_completed,
                error_count=replayed_errors,
                rejected_count=replayed_rejected,
                idempotent_replay=True,
            )
            return replayed
        ex_completed = [c for c in ex_snaps if _safe_str(c.get("qc_status")).lower() == "completed"]
        ex_failed = [c for c in ex_snaps if _safe_str(c.get("qc_status")).lower() != "completed"]
        ex_job_id = _safe_str(existing_run.get("batch_job_id")) or f"manual-running-{_safe_str(existing_run.get('id'))[:12]}"
        ex_status = _safe_str(existing_run.get("task_status"), default="completed")
        return {
            "request_id": norm_request_id,
            "run_id": _safe_str(existing_run.get("id")),
            "run_key": _safe_str(existing_run.get("run_key")),
            "job_id": ex_job_id,
            "root_job_id": _safe_str(ex_summary.get("root_job_id")) or ex_job_id,
            "idempotent_replay": True,
            "status": ex_status,
            "trigger_mode": "manual",
            "is_trial": bool(existing_run.get("is_trial")),
            "evaluation_cutoff": _safe_str(existing_run.get("evaluation_cutoff"), default=default_cutoff),
            "accepted_count": len(ex_snaps),
            "completed_count": len(ex_completed),
            "rejected_count": 0,
            "rejected": [],
            "results": [],
            "executed_count": len(ex_completed),
            "blocked_count": 0,
            "error_count": len(ex_failed),
            "executed_cases": [],
            "blocked_cases": [],
            "errors": [],
            "message": _build_manual_recheck_message(
                status=ex_status,
                accepted_count=len(ex_snaps),
                completed_count=len(ex_completed),
                error_count=len(ex_failed),
                rejected_count=0,
                idempotent_replay=True,
            ),
        }

    def _merge_replay_responses(
        existing_runs: Sequence[Mapping[str, Any]],
        *,
        idempotent_replay: bool = True,
    ) -> dict[str, Any]:
        # 严格先按已落账分组去重并以权威落账状态与计数汇总，最后再按权限脱敏 errors 明细
        raw_parts = [_extract_single_replay_payload(r, apply_redaction=False) for r in existing_runs]
        dedup_parts: list[dict[str, Any]] = []
        seen_group_keys: set[str] = set()
        for part in raw_parts:
            gkey = _safe_str(part.get("run_id")) or _safe_str(part.get("run_key")) or f"idx:{len(dedup_parts)}"
            if gkey in seen_group_keys:
                continue
            seen_group_keys.add(gkey)
            dedup_parts.append(part)

        if len(dedup_parts) == 1:
            single = dict(dedup_parts[0])
            single["idempotent_replay"] = idempotent_replay
            single["errors"] = [] if restricted_viewer else list(single.get("errors") or [])
            single["message"] = _build_manual_recheck_message(
                status=_safe_str(single.get("status"), default="completed"),
                accepted_count=int(single.get("accepted_count") or 0),
                completed_count=int(single.get("completed_count") or 0),
                error_count=int(single.get("error_count") or 0),
                rejected_count=int(single.get("rejected_count") or 0),
                idempotent_replay=idempotent_replay,
            )
            return single

        merged_executed: list[dict[str, Any]] = []
        merged_errors: list[dict[str, Any]] = []
        merged_blocked: list[dict[str, Any]] = []
        merged_rejected: list[dict[str, Any]] = []
        seen_exec_keys: set[tuple[str, str, str]] = set()
        seen_err_keys: set[tuple[str, str, str, str]] = set()
        seen_blocked_keys: set[tuple[str, str, str]] = set()

        merged_completed = 0
        merged_error_count = 0
        merged_accepted = 0
        part_statuses: list[str] = []

        for part in dedup_parts:
            p_completed = int(part.get("completed_count") or 0)
            p_errors = int(part.get("error_count") or 0)
            p_accepted = int(
                part["accepted_count"]
                if part.get("accepted_count") is not None
                else (p_completed + p_errors)
            )
            merged_completed += p_completed
            merged_error_count += p_errors
            merged_accepted += max(p_accepted, p_completed + p_errors)
            part_statuses.append(_safe_str(part.get("status"), default="completed").lower())

            for ex_item in part.get("executed_cases") or []:
                ref_d = ex_item.get("record_ref") if isinstance(ex_item, Mapping) else {}
                ek = (
                    _safe_str((ref_d or {}).get("institute_id")),
                    _safe_str((ref_d or {}).get("patient_id")),
                    _safe_str((ref_d or {}).get("visit_id")),
                )
                if not any(ek) or ek not in seen_exec_keys:
                    if any(ek):
                        seen_exec_keys.add(ek)
                    merged_executed.append(ex_item)
            for err_item in part.get("errors") or []:
                ref_d = err_item.get("record_ref") if isinstance(err_item, Mapping) else {}
                rk = (
                    _safe_str((ref_d or {}).get("institute_id")),
                    _safe_str((ref_d or {}).get("patient_id")),
                    _safe_str((ref_d or {}).get("visit_id")),
                    _safe_str(err_item.get("error")) if isinstance(err_item, Mapping) else "",
                )
                if not any(rk) or rk not in seen_err_keys:
                    if any(rk):
                        seen_err_keys.add(rk)
                    merged_errors.append(err_item)
            for b in part.get("blocked_cases") or []:
                ref_d = b.get("record_ref") if isinstance(b, Mapping) else {}
                bk = (
                    _safe_str((ref_d or {}).get("institute_id")),
                    _safe_str((ref_d or {}).get("patient_id")),
                    _safe_str((ref_d or {}).get("visit_id")),
                )
                if bk not in seen_blocked_keys:
                    seen_blocked_keys.add(bk)
                    merged_blocked.append(b)
            for rj in part.get("rejected") or []:
                if rj not in merged_rejected:
                    merged_rejected.append(rj)

        merged_accepted = max(merged_accepted, merged_completed + merged_error_count)
        merged_rejected_count = max(
            len(merged_blocked),
            max((int(p.get("rejected_count") or 0) for p in dedup_parts), default=0),
        )
        if merged_error_count > 0 or any(st in {"failed", "partial_failed"} for st in part_statuses):
            merged_status = "partial_failed" if merged_completed > 0 else "failed"
        else:
            merged_status = "completed"

        merged_message = _build_manual_recheck_message(
            status=merged_status,
            accepted_count=merged_accepted,
            completed_count=merged_completed,
            error_count=merged_error_count,
            rejected_count=merged_rejected_count,
            idempotent_replay=idempotent_replay,
        )
        head = dedup_parts[0]
        return {
            **head,
            "idempotent_replay": idempotent_replay,
            "status": merged_status,
            "is_trial": any(bool(p.get("is_trial")) for p in dedup_parts),
            "evaluation_cutoff": (
                merged_executed[0]["evaluation_cutoff"]
                if merged_executed and isinstance(merged_executed[0], Mapping) and merged_executed[0].get("evaluation_cutoff")
                else _safe_str(head.get("evaluation_cutoff"), default=default_cutoff)
            ),
            "accepted_count": merged_accepted,
            "completed_count": merged_completed,
            "rejected_count": merged_rejected_count,
            "rejected": merged_rejected,
            "results": merged_executed,
            "executed_count": merged_completed,
            "blocked_count": merged_rejected_count,
            "error_count": merged_error_count,
            "executed_cases": merged_executed,
            "blocked_cases": merged_blocked,
            "errors": [] if restricted_viewer else merged_errors,
            "message": merged_message,
        }

    # A2：request_id 幂等去重预检（校验主体与负载指纹；全组已落账直接合并重放，部分分组已落账时保留原组并仅补跑未落账分组）
    candidate_groups = list(dict.fromkeys(case[0] for case in prepared_cases))
    pre_existing_runs_by_group: dict[tuple[str, str], dict[str, Any]] = {}
    if norm_request_id and candidate_groups:
        for c_inst, c_date in candidate_groups:
            ex_run = await run_in_threadpool(
                tracking.get_daily_run_by_run_key,
                _build_manual_run_key(c_inst, c_date),
            )
            if ex_run is not None:
                _check_existing_run(ex_run, (c_inst, c_date))
                pre_existing_runs_by_group[(c_inst, c_date)] = ex_run
        if pre_existing_runs_by_group and len(pre_existing_runs_by_group) == len(candidate_groups):
            replay_payload = _merge_replay_responses(
                [pre_existing_runs_by_group[gk] for gk in candidate_groups],
                idempotent_replay=True,
            )
            return success_response(
                data=project_manual_feedback(replay_payload, restricted=restricted_viewer),
                message=_safe_str(replay_payload.get("message")),
                trace_id=get_trace_id(request),
            )

    # A2 Phase 1（事务外执行）：严格禁止将 LLM / 规则执行包入数据库长事务；
    # 部分分组已落账后以同 request_id 重试时，跳过已落账分组避免重复执行与结果漂移。
    scope_index = dataset["_manual_scope_index"]
    group_eval_outcomes: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for group_key, ref, rec, roster_status, pre_snap in prepared_cases:
        if group_key in pre_existing_runs_by_group:
            continue
        if roster_status not in _ELIGIBLE_ROSTER_STATUSES:
            reason_map = {
                "OUT": "该患者已出院，已停止运行病历质控，请转终末病历质控",
                "CONFLICT": "该患者在院/出院状态存在冲突，已拦截运行质控",
                "LEAVING": "该患者疑似离院，已拦截运行质控，待状态确认后处理",
            }
            blocked_cases.append(
                {
                    "record_ref": ref.as_dict(),
                    "roster_status": roster_status,
                    "reason": reason_map.get(roster_status, f"当前在院核验状态为 {roster_status}，尚未满足运行质控条件"),
                }
            )
            continue
        is_trial = not bool(rec.get("verified_inpatient"))
        try:
            from ..services.running_qc import load_running_case

            snap = pre_snap
            if not isinstance(snap, Mapping):
                raise ValueError("running_roster_snapshot_unavailable")
            snap_source = _safe_str(snap.get("source_id"))
            if snap_source and snap_source != resolved_source:
                raise HTTPException(
                    status_code=422,
                    detail=f"权威底册快照数据源（{snap_source}）与请求数据源（{resolved_source}）不一致，已拒绝执行",
                )
            # 权威在院（VERIFIED）与试评（HIGH）强制复用同一套严格材料核验、绑定校验、覆盖证明与入院依据准入门禁
            case_obj = load_running_case(snap, ref, allow_verified=True)
            if not getattr(case_obj, "has_admission_basis", True):
                blocked_cases.append(
                    {
                        "record_ref": ref.as_dict(),
                        "roster_status": "OBSERVATION_ONLY",
                        "code": getattr(case_obj, "admission_gate_reason", "") or "missing_admission_basis",
                        "reason": "缺少有效入院记录及可靠入院登记时间，仅作观察，不进入运行质控执行与分母",
                    }
                )
                continue
            if (
                requested_cutoff_dt is not None
                and case_obj.cutoff.astimezone(timezone.utc)
                != requested_cutoff_dt.astimezone(timezone.utc)
            ):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"请求评价截止时刻（{payload.evaluation_cutoff}）与权威底册快照截面"
                        f"（{case_obj.cutoff.isoformat(timespec='seconds')}）不一致，已拒绝跨日执行与入账"
                    ),
                )
            is_trial = bool(case_obj.is_trial)
            case_cutoff = case_obj.cutoff.isoformat(timespec="seconds")
            case_qc_date = case_cutoff[:10]
            key = (ref.institute_id, ref.patient_id, ref.visit_id)
            original_ids = next((
                ids for cutoff, ids in scope_index.get((key, is_trial), ())
                if cutoff <= case_obj.cutoff
            ), ())
            if requested_rule_ids_explicit:
                scope_source, case_rule_ids = "explicit", filtered_rule_ids
            elif original_ids:
                scope_source, case_rule_ids = "scheduled", _filter_running_rules_for_manual(original_ids)[0]
                if not case_rule_ids:
                    raise ValueError("running_qc_scheduled_scope_no_longer_executable")
            else:
                scope_source, case_rule_ids = "default", None
            eval_items = await _evaluate_single_running_case(
                case_obj,
                rule_ids=case_rule_ids,
                llm_client=llm_client,
                settings=settings,
                cache=cache,
            )
            # 合并七态字段（严禁用补丁覆盖原始 rule_id/status/facts）并校验规则逐条对应
            normalized_items: list[dict[str, Any]] = []
            for item in eval_items:
                if not isinstance(item, Mapping):
                    continue
                merged_item = {**dict(item), **ensure_seven_state_fields(item)}
                rid_val = _safe_str(
                    merged_item.get("rule_id")
                    or merged_item.get("rule_code")
                    or merged_item.get("customer_rule_id")
                ).upper()
                if not rid_val:
                    raise ValueError("running_qc_result_missing_rule_id")
                merged_item["rule_id"] = rid_val
                normalized_items.append(merged_item)
            if not normalized_items:
                raise ValueError("running_qc_empty_evaluation_result")
            actual_ids = {item["rule_id"] for item in normalized_items}

            group_eval_outcomes.setdefault((ref.institute_id, case_qc_date), []).append(
                {
                    "ok": True,
                    "ref": ref,
                    "rec": rec,
                    "roster_status": roster_status,
                    "is_trial": is_trial,
                    "case_qc_date": case_qc_date,
                    "case_cutoff": case_cutoff,
                    "normalized_items": normalized_items,
                    "evaluated_rule_ids": sorted(actual_ids),
                    "rule_scope_source": scope_source,
                    "original_rule_count": len(original_ids) if original_ids else None,
                    "uncovered_rule_count": len(set(original_ids) - actual_ids) if original_ids else None,
                }
            )
        except HTTPException:
            raise
        except Exception as exc:
            # 单病例评估异常隔离，不影响批量中的其他病例（T16），但完整记录失败原因审计（A2/A3）
            logger.warning("手动运行质控单病例异常 visit_id=%s", ref.visit_id, exc_info=True)
            raw_err = str(exc)[:200] or type(exc).__name__
            fail_cutoff = (
                _safe_str(pre_snap.get("as_of"))
                if isinstance(pre_snap, Mapping) and _safe_str(pre_snap.get("as_of"))
                else default_cutoff
            )
            fail_date = fail_cutoff[:10]
            errors.append(
                {
                    "record_ref": ref.as_dict(),
                    "error": "technical_error" if restricted_viewer else raw_err,
                }
            )
            group_eval_outcomes.setdefault((ref.institute_id, fail_date), []).append(
                {
                    "ok": False,
                    "ref": ref,
                    "rec": rec,
                    "roster_status": roster_status,
                    "is_trial": is_trial,
                    "case_qc_date": fail_date,
                    "case_cutoff": fail_cutoff,
                    "error_reason": raw_err,
                }
            )

    if not group_eval_outcomes and not pre_existing_runs_by_group and blocked_cases:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "running_qc_cases_blocked",
                "message": "所选病历均处于已出院、疑似离院或状态冲突，已拦截运行质控",
                "blocked_cases": blocked_cases,
            },
        )

    from ..services.running_qc_analytics_store import (
        RunningQCAnalyticsSnapshotStore,
        is_running_qc_analytics_snapshots_ready,
    )

    snapshot_store = getattr(request.app.state, "running_qc_analytics_snapshot_store", None)
    if not isinstance(snapshot_store, RunningQCAnalyticsSnapshotStore):
        snapshot_store = RunningQCAnalyticsSnapshotStore(tracking._sessions)

    rejected_flat = [
        {
            "institute_id": b["record_ref"]["institute_id"],
            "patient_id": b["record_ref"]["patient_id"],
            "visit_id": b["record_ref"]["visit_id"],
            "roster_status": b["roster_status"],
            "reason": b["reason"],
        }
        for b in blocked_cases
    ]

    # A2 Phase 2（按 (institute_id, qc_date) 单事务原子提交：追踪 + 070 运行账本 + 071 快照同 session 一起 commit 或一起 rollback）
    primary_run_id: Optional[str] = None
    primary_run_key: Optional[str] = None
    primary_job_id: Optional[str] = None
    final_runs_by_group: dict[tuple[str, str], dict[str, Any]] = dict(pre_existing_runs_by_group)
    newly_persisted_groups = 0

    for (inst_id, group_qc_date), outcomes in group_eval_outcomes.items():
        group_run_key = _build_manual_run_key(inst_id, group_qc_date)
        group_run_id = build_daily_run_id(group_run_key)
        group_job_id = f"manual-running-{group_run_id[:12]}"
        if primary_run_id is None:
            primary_run_id = group_run_id
            primary_run_key = group_run_key
            primary_job_id = group_job_id

        def _persist_manual_group_atomic(
            _inst_id=inst_id,
            _group_date=group_qc_date,
            _outcomes=outcomes,
            _run_key=group_run_key,
            _run_id=group_run_id,
            _job_id=group_job_id,
        ) -> dict[str, Any]:
            with tracking._sessions() as ses:
                try:
                    # 事务内二次幂等检查 + 原子占位插入 070 唯一键（insert_only=True），
                    # 由数据库唯一约束 uq_running_qc_daily_runs_run_key 原子裁决并发竞争，
                    # 彻底杜绝 PostgreSQL READ COMMITTED 下 SELECT->UPDATE 覆盖既有 070/071 与追踪记录（R4-P0）
                    if norm_request_id:
                        existing_in_tx = tracking.get_daily_run_by_run_key(_run_key, session=ses)
                        if existing_in_tx is not None:
                            return {"replayed": True, "existing_run": existing_in_tx}
                        tracking.upsert_daily_run(
                            run_key=_run_key,
                            source_id=resolved_source,
                            institute_id=_inst_id,
                            qc_date=_group_date,
                            evaluation_cutoff=default_cutoff,
                            data_cutoff_time=default_cutoff,
                            trigger_mode="manual",
                            batch_job_id=_job_id,
                            task_status="running",
                            is_trial=False,
                            rule_set_key=DEFAULT_RUNNING_RULE_SET_KEY,
                            rule_set_version=LUXIAN_0609_RULE_SET_VERSION,
                            counts={},
                            data_warnings=[],
                            summary_payload={
                                "batch_role": "supplemental",
                                "request_id": norm_request_id,
                                "request_fingerprint": canonical_request_fingerprint,
                                "root_job_id": _job_id,
                            },
                            created_by=actor.get("actor_id"),
                            session=ses,
                            insert_only=True,
                        )

                    inst_snaps: list[dict[str, Any]] = []
                    group_issues: list[dict[str, Any]] = []
                    group_executed_cases: list[dict[str, Any]] = []

                    for entry in _outcomes:
                        ref: CaseRef = entry["ref"]
                        rec: dict[str, Any] = entry["rec"]
                        roster_status: str = entry["roster_status"]
                        is_trial: bool = bool(entry["is_trial"])
                        case_qc_date: str = entry["case_qc_date"]
                        case_cutoff: str = entry["case_cutoff"]

                        if entry["ok"]:
                            normalized_items: list[dict[str, Any]] = entry["normalized_items"]
                            ctx = CaseEvaluationContext(
                                source_id=resolved_source,
                                institute_id=ref.institute_id,
                                patient_id=ref.patient_id,
                                visit_id=ref.visit_id,
                                qc_date=case_qc_date,
                                evaluation_cutoff=case_cutoff,
                                rule_set_key=DEFAULT_RUNNING_RULE_SET_KEY,
                                roster_status=roster_status,
                                is_trial=is_trial,
                                run_id=_run_id,
                                job_id=_job_id,
                                department=_safe_str(rec.get("department")),
                                attending_doctor=_safe_str(rec.get("attending_doctor")),
                            )
                            track_res = tracking.record_case_evaluation(
                                ctx,
                                normalized_items,
                                evaluated_rule_ids=entry["evaluated_rule_ids"],
                                session=ses,
                            )
                            # 071 补充问题快照仅记录本批次实际参评规则（携带当次证据）；
                            # 病例级未闭环计数则合并全部在院未闭环追踪，确保单规则复查不清除未复查规则问题（T17）。
                            batch_source_tracks = (
                                track_res["batch_tracks"]
                                if isinstance(track_res.get("batch_tracks"), list)
                                else track_res["tracks"]
                            )
                            active_batch_tracks = [
                                tr_item
                                for tr_item in batch_source_tracks
                                if tr_item.get("track_status") in {"new", "persisting", "unverifiable"}
                                or (
                                    tr_item.get("track_status") == "rectified"
                                    and _safe_str(tr_item.get("rectified_at"))[:10] == case_qc_date
                                )
                            ]
                            stale_rids = {
                                _safe_str(r).upper()
                                for r in (track_res.get("stale_rule_ids") or [])
                                if _safe_str(r)
                            }
                            if stale_rids:
                                merged_case_tracks = active_batch_tracks
                            else:
                                merged_case_tracks = [
                                    tr_item
                                    for tr_item in (track_res.get("tracks") or [])
                                    if (
                                        tr_item.get("track_status") in {"new", "persisting", "unverifiable"}
                                        or (
                                            tr_item.get("track_status") == "rectified"
                                            and _safe_str(tr_item.get("rectified_at"))[:10] == case_qc_date
                                        )
                                    )
                                    and (
                                        not _safe_str(tr_item.get("first_seen_date"))
                                        or _safe_str(tr_item.get("first_seen_date"))[:10] <= case_qc_date
                                    )
                                ]

                            case_counts = summarize_tracks_counts(
                                merged_case_tracks,
                                abnormal_count=int((track_res.get("counts") or {}).get("abnormal_count") or 0),
                            )
                            seven_counts = Counter(
                                _safe_str(it.get("business_status_code")).upper()
                                for it in normalized_items
                            )
                            snap_entry = {
                                **rec,
                                "is_trial": is_trial,
                                "latest_qc_time": now_shanghai.isoformat(),
                                "qc_date": case_qc_date,
                                "evaluation_cutoff": case_cutoff,
                                "data_cutoff_time": case_cutoff,
                                "qc_status": "completed",
                                "qc_execution_status": "completed",
                                "evaluated_rule_ids": entry["evaluated_rule_ids"],
                                "rule_scope_source": entry["rule_scope_source"],
                                "original_rule_count": entry["original_rule_count"],
                                "uncovered_rule_count": entry["uncovered_rule_count"],
                                "applicable_rule_count": len(normalized_items),
                                "evaluated_rule_count": len(normalized_items),
                                "compliant_rule_count": int(seven_counts.get("S01", 0)),
                                "confirmed_issue_rule_count": int(seven_counts.get("S02", 0)),
                                "not_applicable_rule_count": int(seven_counts.get("S03", 0)),
                                "data_gap_rule_count": int(seven_counts.get("S04", 0)),
                                "manual_review_rule_count": int(seven_counts.get("S05", 0)),
                                "not_due_rule_count": int(seven_counts.get("S06", 0)),
                                "technical_error_rule_count": int(seven_counts.get("S07", 0)),
                                "not_executed_rule_count": 0,
                                "confirmed_issue_count": case_counts["current_open"],
                                "current_issue_count": case_counts["current_open"],
                                "new_issue_count": case_counts["new_issues"],
                                "persisting_issue_count": case_counts["persisting_issues"],
                                "rectified_issue_count": case_counts["rectified_issues"],
                                "unverifiable_issue_count": case_counts["unverifiable_issues"],
                                "abnormal_count": case_counts["abnormal_count"],
                                "latest_job_id": _job_id,
                                "rule_outcomes": [
                                    {
                                        "rule_id": it.get("rule_id"),
                                        "rule_name": it.get("rule_name") or it.get("qc_point") or it.get("rule_id"),
                                        "source_document": it.get("source_document") or "",
                                        "status": it.get("status") or "",
                                        "business_status_code": it.get("business_status_code") or "",
                                    }
                                    for it in normalized_items
                                ],
                                "rule_ids_with_issues": sorted(
                                    {
                                        t["rule_id"]
                                        for t in merged_case_tracks
                                        if t.get("track_status") in {"new", "persisting"}
                                    }
                                ),
                            }
                            for tr_item in active_batch_tracks:
                                group_issues.append(
                                    {
                                        "track_id": tr_item.get("id"),
                                        "institute_id": ref.institute_id,
                                        "patient_id": ref.patient_id,
                                        "visit_id": ref.visit_id,
                                        "qc_date": case_qc_date,
                                        "patient_name": _safe_str(rec.get("patient_name")),
                                        "inpat_no": _safe_str(rec.get("inpat_no"), default=ref.visit_id),
                                        "bed_no": rec.get("bed_no") if rec.get("bed_reliable") else None,
                                        "department": _safe_str(rec.get("department")),
                                        "department_verified": bool(rec.get("department"))
                                        and _safe_str(rec.get("department_confidence"), default="high").lower()
                                        not in {"unknown", "unverified", "low"},
                                        "attending_doctor": _safe_str(rec.get("attending_doctor")),
                                        "doctor_verified": bool(rec.get("attending_doctor")),
                                        "roster_status": roster_status,
                                        "is_trial": is_trial,
                                        "rule_id": tr_item.get("rule_id"),
                                        "rule_name": tr_item.get("rule_name") or tr_item.get("rule_id"),
                                        "source_document": _safe_str(
                                            (tr_item.get("evidence") or {}).get("source_document")
                                        ),
                                        "issue_object_key": tr_item.get("issue_object_key") or "case_singleton",
                                        "issue_state": tr_item.get("track_status") or "new",
                                        "business_status_code": tr_item.get("last_business_code") or "S02",
                                        "eval_status": tr_item.get("last_eval_status") or "non_compliant",
                                        "reason_code": tr_item.get("last_reason_code") or "",
                                        "is_reviewable": tr_item.get("track_status") in {"persisting", "rectified"},
                                        "first_seen_date": tr_item.get("first_seen_date") or case_qc_date,
                                        "first_seen_at": tr_item.get("first_seen_at") or case_cutoff,
                                        "rectified_at": tr_item.get("rectified_at"),
                                        "consecutive_days": int(tr_item.get("consecutive_days") or 1),
                                        "historical_timeliness_defect": bool(
                                            tr_item.get("historical_timeliness_defect")
                                        ),
                                        "missing_doc_resolved": bool(tr_item.get("missing_doc_resolved")),
                                        "summary_text": _safe_str(tr_item.get("summary_text")),
                                        "evidence_excerpt": _safe_str(
                                            (tr_item.get("evidence") or {}).get("evidence_excerpt")
                                        ),
                                    }
                                )
                            inst_snaps.append(snap_entry)
                            group_executed_cases.append(
                                {
                                    **rule_feedback(snap_entry, restricted=False),
                                    "record_ref": ref.as_dict(),
                                    "roster_status": roster_status,
                                    "is_trial": is_trial,
                                    "evaluation_cutoff": case_cutoff,
                                    "qc_status": "completed",
                                    "counts": {
                                        "current_open": case_counts["current_open"],
                                        "new_issues": case_counts["new_issues"],
                                        "persisting_issues": case_counts["persisting_issues"],
                                        "rectified_issues": case_counts["rectified_issues"],
                                        "unverifiable_issues": (
                                            0 if restricted_viewer else case_counts["unverifiable_issues"]
                                        ),
                                    },
                                }
                            )
                        else:
                            # 失败尝试仅记录审计快照，绝不修改 running_qc_issue_tracks 或覆盖前次有效复查
                            err_reason = _safe_str(entry.get("error_reason"), default="execution_failed")
                            inst_snaps.append(
                                {
                                    **rec,
                                    "is_trial": is_trial,
                                    "latest_qc_time": now_shanghai.isoformat(),
                                    "qc_date": case_qc_date,
                                    "evaluation_cutoff": case_cutoff,
                                    "data_cutoff_time": case_cutoff,
                                    "qc_status": "failed",
                                    "qc_execution_status": "failed",
                                    "latest_job_id": _job_id,
                                    "evaluated_rule_ids": (
                                        list(filtered_rule_ids) if requested_rule_ids_explicit else []
                                    ),
                                    "abnormal_count": int(rec.get("abnormal_count") or 0) + 1,
                                    "abnormal_reason": err_reason,
                                    "error_reason": err_reason,
                                }
                            )

                    inst_failed = sum(1 for c in inst_snaps if c.get("qc_status") == "failed")
                    inst_completed = len(inst_snaps) - inst_failed
                    task_status = (
                        "completed"
                        if inst_failed == 0
                        else ("partial_failed" if inst_completed > 0 else "failed")
                    )
                    run_counts = {
                        "enrolled_cases": len(inst_snaps),
                        "confirmed_issue_cases": sum(
                            1
                            for c in inst_snaps
                            if c.get("qc_status") == "completed"
                            and int(c.get("current_issue_count") or 0) > 0
                        ),
                        "new_issues": sum(
                            int(c.get("new_issue_count") or 0)
                            for c in inst_snaps
                            if c.get("qc_status") == "completed"
                        ),
                        "persisting_issues": sum(
                            int(c.get("persisting_issue_count") or 0)
                            for c in inst_snaps
                            if c.get("qc_status") == "completed"
                        ),
                        "rectified_issues": sum(
                            int(c.get("rectified_issue_count") or 0)
                            for c in inst_snaps
                            if c.get("qc_status") == "completed"
                        ),
                        "unverifiable_issues": sum(
                            int(c.get("unverifiable_issue_count") or 0)
                            for c in inst_snaps
                            if c.get("qc_status") == "completed"
                        ),
                        "uncompleted_or_abnormal": inst_failed
                        + sum(int(c.get("abnormal_count") or 0) for c in inst_snaps),
                    }
                    inst_cutoff = _safe_str(inst_snaps[0].get("evaluation_cutoff"), default=default_cutoff)
                    inst_data_cutoff = _safe_str(inst_snaps[0].get("data_cutoff_time"), default=inst_cutoff)
                    group_errors = [
                        {
                            "record_ref": e["ref"].as_dict(),
                            "error": e["error_reason"],
                        }
                        for e in _outcomes
                        if not e["ok"]
                    ]
                    group_accepted_count = len(group_executed_cases) + len(group_errors)
                    group_completed_count = len(group_executed_cases)
                    group_rejected_count = len(blocked_cases)
                    group_message = _build_manual_recheck_message(
                        status=task_status,
                        accepted_count=group_accepted_count,
                        completed_count=group_completed_count,
                        error_count=len(group_errors),
                        rejected_count=group_rejected_count,
                        idempotent_replay=False,
                    )
                    group_resp_snapshot = {
                        "request_id": norm_request_id,
                        "run_id": _run_id,
                        "run_key": _run_key,
                        "job_id": _job_id,
                        "root_job_id": _job_id,
                        "idempotent_replay": False,
                        "status": task_status,
                        "trigger_mode": "manual",
                        "is_trial": any(bool(c.get("is_trial")) for c in group_executed_cases),
                        "evaluation_cutoff": (
                            group_executed_cases[0]["evaluation_cutoff"]
                            if group_executed_cases
                            else inst_cutoff
                        ),
                        "accepted_count": group_accepted_count,
                        "completed_count": group_completed_count,
                        "rejected_count": group_rejected_count,
                        "rejected": rejected_flat,
                        "results": group_executed_cases,
                        "executed_count": group_completed_count,
                        "blocked_count": group_rejected_count,
                        "error_count": len(group_errors),
                        "executed_cases": group_executed_cases,
                        "blocked_cases": blocked_cases,
                        "errors": group_errors,
                        "message": group_message,
                    }

                    saved_run = tracking.upsert_daily_run(
                        run_key=_run_key,
                        source_id=resolved_source,
                        institute_id=_inst_id,
                        qc_date=_group_date,
                        evaluation_cutoff=inst_cutoff,
                        data_cutoff_time=inst_data_cutoff,
                        trigger_mode="manual",
                        batch_job_id=_job_id,
                        task_status=task_status,
                        is_trial=all(bool(c.get("is_trial")) for c in inst_snaps),
                        rule_set_key=DEFAULT_RUNNING_RULE_SET_KEY,
                        rule_set_version=LUXIAN_0609_RULE_SET_VERSION,
                        counts=run_counts,
                        data_warnings=(
                            ["包含高可信推定在院（HIGH）隔离试评结果，不计入正式评分。"]
                            if any(bool(c.get("is_trial")) for c in inst_snaps)
                            else []
                        ),
                        summary_payload={
                            "batch_role": "supplemental",
                            "request_id": norm_request_id,
                            "request_fingerprint": canonical_request_fingerprint,
                            "root_job_id": _job_id,
                            "case_snapshots": inst_snaps,
                            "manual_response": group_resp_snapshot,
                        },
                        created_by=actor.get("actor_id"),
                        session=ses,
                    )

                    if is_running_qc_analytics_snapshots_ready(ses):
                        snapshot_store.save_run_snapshots(
                            run_id=saved_run["id"],
                            source_id=resolved_source,
                            institute_id=_inst_id,
                            qc_date=_group_date,
                            evaluation_cutoff=inst_cutoff,
                            data_cutoff_time=inst_data_cutoff,
                            batch_role="supplemental",
                            is_official_batch=False,
                            case_snapshots=inst_snaps,
                            issue_snapshots=group_issues,
                            session=ses,
                        )

                    ses.commit()
                    return {
                        "replayed": False,
                        "saved_run": saved_run,
                        "executed_cases": group_executed_cases,
                    }
                except sa.exc.IntegrityError:
                    ses.rollback()
                    if norm_request_id:
                        existing_after_race = tracking.get_daily_run_by_run_key(_run_key)
                        if existing_after_race is not None:
                            return {"replayed": True, "existing_run": existing_after_race}
                    raise
                except Exception:
                    ses.rollback()
                    raise

        try:
            tx_res = await run_in_threadpool(_persist_manual_group_atomic)
        except Exception as persist_exc:
            logger.error("手动运行质控原子落账事务失败并已回滚当前分组", exc_info=True)
            already_persisted_count = len(final_runs_by_group)
            if already_persisted_count > 0:
                retry_hint = (
                    "可使用相同 request_id 继续提交未落账分组"
                    if norm_request_id
                    else "请先核对任务记录，避免重复提交已落账分组"
                )
                partial_hint = (
                    f"手动运行质控部分分组已落账（已落账 {already_persisted_count} 组，"
                    f"当前分组落账失败并已回滚，{retry_hint}）"
                )
                detail_msg = (
                    partial_hint
                    if restricted_viewer
                    else f"{partial_hint}: {str(persist_exc)[:160]}"
                )
            else:
                detail_msg = (
                    "手动运行质控落账事务失败，已整体回滚"
                    if restricted_viewer
                    else f"手动运行质控落账事务失败，已整体回滚: {str(persist_exc)[:160]}"
                )
            raise HTTPException(
                status_code=503,
                detail=detail_msg,
            ) from persist_exc

        if tx_res.get("replayed"):
            replayed_run = tx_res["existing_run"]
            _check_existing_run(replayed_run, (inst_id, group_qc_date))
            final_runs_by_group[(inst_id, group_qc_date)] = replayed_run
            continue
        newly_persisted_groups += 1
        final_runs_by_group[(inst_id, group_qc_date)] = tx_res["saved_run"]
        executed_cases.extend(tx_res.get("executed_cases") or [])

    ordered_group_keys: list[tuple[str, str]] = []
    for gk in candidate_groups:
        if gk in final_runs_by_group and gk not in ordered_group_keys:
            ordered_group_keys.append(gk)
    for gk in final_runs_by_group.keys():
        if gk not in ordered_group_keys:
            ordered_group_keys.append(gk)

    if ordered_group_keys:
        ordered_final_runs = [final_runs_by_group[gk] for gk in ordered_group_keys]
        is_full_replay = newly_persisted_groups == 0
        final_payload = _merge_replay_responses(
            ordered_final_runs,
            idempotent_replay=is_full_replay,
        )
        return success_response(
            data=project_manual_feedback(final_payload, restricted=restricted_viewer),
            message=_safe_str(final_payload.get("message")),
            trace_id=get_trace_id(request),
        )

    final_run_id = primary_run_id or run_uuid
    final_job_id = primary_job_id or f"manual-running-{final_run_id[:12]}"
    overall_status = (
        "completed"
        if not errors
        else ("partial_failed" if executed_cases else "failed")
    )
    overall_accepted_count = len(executed_cases) + len(errors)
    overall_completed_count = len(executed_cases)
    overall_rejected_count = len(blocked_cases)
    overall_message = _build_manual_recheck_message(
        status=overall_status,
        accepted_count=overall_accepted_count,
        completed_count=overall_completed_count,
        error_count=len(errors),
        rejected_count=overall_rejected_count,
        idempotent_replay=False,
    )
    return success_response(
        data=project_manual_feedback({
            "request_id": norm_request_id,
            "run_id": final_run_id,
            "run_key": primary_run_key,
            "job_id": final_job_id,
            "root_job_id": final_job_id,
            "idempotent_replay": False,
            "status": overall_status,
            "trigger_mode": "manual",
            "is_trial": any(bool(c.get("is_trial")) for c in executed_cases),
            "evaluation_cutoff": (
                executed_cases[0]["evaluation_cutoff"] if executed_cases else default_cutoff
            ),
            "accepted_count": overall_accepted_count,
            "completed_count": overall_completed_count,
            "rejected_count": overall_rejected_count,
            "rejected": rejected_flat,
            "results": executed_cases,
            "executed_count": overall_completed_count,
            "blocked_count": overall_rejected_count,
            "error_count": len(errors),
            "executed_cases": executed_cases,
            "blocked_cases": blocked_cases,
            "errors": [] if restricted_viewer else errors,
            "message": overall_message,
        }, restricted=restricted_viewer),
        message=overall_message,
        trace_id=get_trace_id(request),
    )


class RunningScheduleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    timezone: str = Field(default=DEFAULT_RUNNING_TIMEZONE, min_length=1, max_length=64)
    evaluation_cutoff_time: str = Field(
        default=DEFAULT_RUNNING_EVALUATION_CUTOFF_TIME,
        pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$",
    )
    run_time: str = Field(
        default=DEFAULT_RUNNING_RUN_TIME,
        pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$",
    )
    institute_id: Optional[str] = Field(default=None, max_length=128)
    department: str = Field(default="", max_length=100)
    rule_ids: List[str] = Field(default_factory=list, max_length=200)
    max_records: int = Field(default=RUNNING_BATCH_MAX_RECORDS, ge=1, le=RUNNING_BATCH_MAX_RECORDS)
    revision: Optional[int] = Field(default=None, ge=1)


@router.get("/schedule")
async def get_running_qc_schedule(
    request: Request,
    institute_id: Optional[str] = Query(default=None, max_length=128),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    roles = extract_normalized_roles(current_user)
    if not (roles & _SCHEDULE_VIEW_ROLES) and not is_demo_business_full_access(current_user):
        raise HTTPException(status_code=403, detail="仅管理员或质控主管可查看凌晨定时调度配置")
    actor = resolve_ward_assistant_actor(current_user, require_write=False)
    target_inst = (
        _safe_str(institute_id)
        if actor.get("is_global_institute")
        else _safe_str(actor.get("institute_id"))
    )
    if not actor.get("is_global_institute") and institute_id and _safe_str(institute_id) != target_inst:
        raise HTTPException(status_code=403, detail="无权查看其他机构的运行质控调度配置")

    demo_restricted = is_restricted_demo_account(current_user)
    can_edit = bool(roles & _SCHEDULE_WRITE_ROLES) and not demo_restricted
    readonly_reason = (
        None
        if can_edit
        else (
            "演示账号禁止修改凌晨定时调度配置"
            if demo_restricted
            else "仅系统管理员可修改凌晨定时调度配置，当前角色为只读视图"
        )
    )
    data = await run_in_threadpool(
        _resolve_schedule_summary,
        request,
        institute_id=target_inst or None,
        actor_id=actor.get("actor_id"),
        can_edit=can_edit,
        readonly_reason=readonly_reason,
    )
    return success_response(
        data=data,
        message="获取运行病历定时调度配置成功",
        trace_id=get_trace_id(request),
    )


@router.put("/schedule")
async def update_running_qc_schedule(
    request: Request,
    payload: RunningScheduleUpdateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    if is_restricted_demo_account(current_user):
        raise HTTPException(status_code=403, detail="演示账号禁止修改凌晨定时调度配置")
    roles = extract_normalized_roles(current_user)
    if not (roles & _SCHEDULE_WRITE_ROLES):
        raise HTTPException(status_code=403, detail="仅系统管理员可修改凌晨定时调度配置")
    store = _schedule_store(request)
    if store is None:
        raise HTTPException(status_code=503, detail="定时质控存储未就绪")

    actor = resolve_ward_assistant_actor(current_user, require_write=True)
    actor_id = actor["actor_id"]
    target_inst = (
        _safe_str(payload.institute_id) or _safe_str(actor.get("institute_id")) or "DEFAULT"
        if actor.get("is_global_institute")
        else _safe_str(actor.get("institute_id"))
    )
    if not actor.get("is_global_institute") and payload.institute_id and _safe_str(payload.institute_id) != target_inst:
        raise HTTPException(status_code=403, detail="仅可修改本机构的运行质控调度配置")

    filtered_sched_rules, blocked_terminal = _filter_running_rules_for_manual(payload.rule_ids)
    if blocked_terminal:
        raise HTTPException(
            status_code=422,
            detail=f"运行病历定时调度不可包含终末专属规则（E组）：{', '.join(blocked_terminal)}",
        )
    cleaned_sched_input = [str(r).strip() for r in (payload.rule_ids or []) if str(r).strip()]
    if cleaned_sched_input and not filtered_sched_rules:
        raise HTTPException(
            status_code=422,
            detail="所选规则均不在运行病历适用可执行范围内（已被阻断或暂停），已拒绝保存调度配置",
        )

    now = datetime.now(timezone.utc)
    existing = store.find_running_plan(
        institute_id=target_inst,
        owner_id=actor_id,
        all_owners=True,
    )
    effective_max_records = payload.max_records
    if "max_records" not in payload.model_fields_set and existing is not None:
        existing_max = int(existing.get("max_records") or 0)
        if existing_max > 1000:
            effective_max_records = min(existing_max, RUNNING_BATCH_MAX_RECORDS)
        else:
            effective_max_records = RUNNING_BATCH_MAX_RECORDS

    try:
        definition = default_running_schedule_definition(
            target_inst,
            enabled=payload.enabled,
            timezone_name=payload.timezone,
            evaluation_cutoff_time=payload.evaluation_cutoff_time,
            run_time=payload.run_time,
            department=payload.department,
            rule_ids=filtered_sched_rules,
            max_records=effective_max_records,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        if existing is None:
            plan_id = store.save(actor_id, definition, now)
        else:
            rev = payload.revision if payload.revision is not None else int(existing["revision"])
            plan_id = store.save(
                actor_id,
                definition,
                now,
                plan_id=existing["id"],
                revision=rev,
                all_owners=True,
            )
        saved_row = store.current(plan_id)
    except PlanConflict as exc:
        raise HTTPException(status_code=409, detail="定时配置已被其他会话更新，请刷新后重试") from exc
    except sa.exc.SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="定时调度配置保存失败，请检查064迁移") from exc

    projected = daily_qc_service.project_plan(saved_row)
    return success_response(
        data={
            "plan_id": projected["id"],
            "revision": int(projected["revision"]),
            "enabled": bool(projected["enabled"]),
            "timezone": projected["timezone"],
            "evaluation_cutoff_time": projected["evaluation_cutoff_time"],
            "run_time": projected["run_time"],
            "next_due": projected["next_run_at"],
            "last_run_status": projected["last_status"],
            "last_job_id": projected["last_job_id"],
            "scheduler_enabled": bool(get_settings().QC_DAILY_SCHEDULER_ENABLED),
            "can_edit": True,
            "institute_id": projected["institute_id"],
            "rule_set_key": projected["rule_set_key"],
            "max_records": projected["max_records"],
        },
        message="更新运行病历定时调度配置成功",
        trace_id=get_trace_id(request),
    )


@router.get("/rules-matrix")
async def get_running_qc_rules_matrix(
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    _ = resolve_ward_assistant_actor(current_user, require_write=False)
    from ..services.running_qc_rules import build_running_rules_matrix

    raw_matrix = build_running_rules_matrix()
    catalog_summary = raw_matrix.get("catalog_summary") or {}
    raw_rules = raw_matrix.get("rules") or []
    items = [
        {
            "rule_id": r["rule_id"],
            "rule_name": r.get("title") or r.get("qc_point") or r["rule_id"],
            "qc_point": r.get("qc_point") or "",
            "source_document": r.get("source_document") or "",
            "group": r["group"],
            "group_label": r.get("group_label") or "",
            "running_status": r["status"],
            "status_label": r.get("status_label") or "",
            "is_timeliness": bool(r.get("is_timeliness")),
            "executable_in_running": bool(r.get("running_executable")),
            "in_running_score_denominator": bool(r.get("in_running_score_denominator")),
            "source_keys": list(r.get("required_source_keys") or []),
            "required_fields": list(r.get("minimal_data_fields") or []),
            "contract_requirements": list(r.get("data_contract_requirements") or []),
            "block_reason": r.get("blocker_reason") or None,
            "note": r.get("timeliness_window_desc") or None,
        }
        for r in raw_rules
    ]
    summary = {
        "total_active_rules": int(catalog_summary.get("formal_active_rules") or len(items)),
        "total_paused_rules": int(catalog_summary.get("paused_rules_in_master") or 0),
        "total_master_rules": int(catalog_summary.get("master_total_rules") or 0),
        "group_counts": dict(raw_matrix.get("group_counts") or {}),
        "status_counts": dict(raw_matrix.get("status_counts") or {}),
        "executable_count": int(catalog_summary.get("running_executable_total") or 0),
        "terminal_only_count": int(catalog_summary.get("running_terminal_only_count") or 0),
        "blocked_count": int(catalog_summary.get("running_blocked_count") or 0),
    }
    matrix = {
        **raw_matrix,
        "rule_set_key": DEFAULT_RUNNING_RULE_SET_KEY,
        "summary": summary,
        "items": items,
    }
    return success_response(
        data=matrix,
        message="获取运行病历55条规则适配矩阵成功",
        trace_id=get_trace_id(request),
    )
