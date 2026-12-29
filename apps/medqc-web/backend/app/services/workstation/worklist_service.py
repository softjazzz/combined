"""Workstation V4 worklist and snapshot aggregation service."""

from __future__ import annotations

import json
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from threading import RLock
from typing import Any, Callable, Dict, Iterable, List, Literal, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import MetaData, Table, and_, desc, func, or_, select, tuple_
from sqlalchemy.orm import Session

from ...database.connection import SessionLocal, engine
from ..luxian_0609_result_schema import RULE_SET_VERSION as LUXIAN_0609_RULE_SET_VERSION
from ..luxian_0609_rule_catalog import LUXIAN_0609_RULE_SET_KEY
from .qc_home_snapshot_store import (
    DEFAULT_HOME_PRIORITY_CAP,
    build_snapshot_key,
    cached_engine_has_table,
    clear_qc_home_snapshot_caches,
    load_qc_home_snapshot,
    read_cdm_home_watermark,
    save_qc_home_snapshot,
    serialize_scope_key,
    serialize_source_key,
    serialize_watermark,
)
from .workflow_queue_state_service import default_workflow_queue_state_service


WORKFLOW_LABELS = {
    "frontpage": "首页质控",
    "coding": "编码质控",
    "settlement": "结算清单质控",
}

HOME_WORKFLOWS = ("frontpage", "coding", "settlement")

WORKFLOW_TO_QUEUE_WORKFLOW = {
    "frontpage": "frontpage_qc",
    "coding": "coding_qc",
    "settlement": "settlement_qc",
}

WORKFLOW_TO_LAUNCH = {
    "frontpage": {"launch_action": "qc_frontpage", "launch_stage": "frontpage_qc"},
    "coding": {"launch_action": "qc_coding", "launch_stage": "coding_qc"},
    "settlement": {"launch_action": "qc_settlement", "launch_stage": "settlement_qc"},
}

QUEUE_STATUS_FALLBACK = {
    "frontpage": "pending",
    "coding": "pending",
    "settlement": "pending",
}

QUEUE_STATUS_LABELS = {
    "frontpage": {
        "pending": "待首页质控",
        "running": "质控中",
        "succeeded": "质控完成",
        "failed": "质控失败",
        "unknown": "状态未知",
    },
    "coding": {
        "pending": "待编码质控",
        "running": "质控中",
        "succeeded": "质控完成",
        "failed": "质控失败",
        "unknown": "状态未知",
    },
    "settlement": {
        "pending": "待结算清单质控",
        "running": "质控中",
        "succeeded": "质控完成",
        "failed": "质控失败",
        "unknown": "状态未知",
    },
}

NOTIFICATION_TYPES = {
    "frontpage": "frontpage_qc",
    "coding": "coding_qc",
    "settlement": "settlement_qc",
}

BATCH_SUMMARY_SUFFIX = "_batch_summary"

SEVERITY_RANK = {
    "critical": 4,
    "error": 3,
    "warning": 2,
    "medium": 2,
    "info": 1,
    "low": 1,
}

TASK_STATUS_RANK = {
    "overdue": 0,
    "in_progress": 1,
    "pending": 2,
}

QUEUE_STATUS_SORT_RANK = {
    "running": 0,
    "failed": 1,
    "pending": 2,
    "succeeded": 3,
    "unknown": 4,
}

DEFAULT_SORT_FIELD = "discharge_date"
ALLOWED_SORT_FIELDS = {
    "patient_name",
    "department",
    "admission_date",
    "discharge_date",
    "latest_qc_time",
    "latest_qc_score",
    "active_defect_count",
    "notification_updated_at",
}


_ASIA_SHANGHAI = ZoneInfo("Asia/Shanghai")

_ANALYTICS_CACHE_LOCK = RLock()
_ANALYTICS_WATERMARK_CACHE: "OrderedDict[tuple[Any, ...], Dict[str, Any]]" = OrderedDict()
_ANALYTICS_WATERMARK_CACHE_MAX = 64
_ANALYTICS_EVENTS_WATERMARK_CACHE: "OrderedDict[tuple[Any, ...], tuple[Dict[str, Any], ...]]" = OrderedDict()
_ANALYTICS_EVENTS_WATERMARK_CACHE_MAX = 32
_CDM_HOME_RECORDS_CACHE: "OrderedDict[tuple[Any, ...], tuple[Dict[str, str], ...]]" = OrderedDict()
_CDM_HOME_RECORDS_CACHE_MAX = 16
_ANALYTICS_CACHE_EVICTION_REGISTERED = False
_ANALYTICS_IDENTITY_CHUNK_SIZE = 200
_ANALYTICS_IDENTITY_PUSHDOWN_LIMIT = 2000


def _evict_luxian_analytics_cache_for_scope(scope_key: str) -> None:
    with _ANALYTICS_CACHE_LOCK:
        stale_keys = [
            key
            for key in _ANALYTICS_WATERMARK_CACHE
            if key and key[0] == scope_key
        ]
        for key in stale_keys:
            _ANALYTICS_WATERMARK_CACHE.pop(key, None)
        stale_event_keys = [
            key
            for key in _ANALYTICS_EVENTS_WATERMARK_CACHE
            if key and key[0] == scope_key
        ]
        for key in stale_event_keys:
            _ANALYTICS_EVENTS_WATERMARK_CACHE.pop(key, None)
        stale_cdm_keys = [
            key
            for key in _CDM_HOME_RECORDS_CACHE
            if key and key[0] == scope_key
        ]
        for key in stale_cdm_keys:
            _CDM_HOME_RECORDS_CACHE.pop(key, None)
    clear_qc_home_snapshot_caches(db_scope=scope_key)


def clear_luxian_0609_home_caches() -> None:
    """清空质控首页两级水位快照与 CDM 目录水印缓存（供测试或运维手动重置）。"""
    with _ANALYTICS_CACHE_LOCK:
        _CDM_HOME_RECORDS_CACHE.clear()
    clear_qc_home_snapshot_caches()


def clear_luxian_0609_analytics_caches() -> None:
    """清空统计分析只读水印缓存（供测试或运维手动重置）。"""
    with _ANALYTICS_CACHE_LOCK:
        _ANALYTICS_WATERMARK_CACHE.clear()
        _ANALYTICS_EVENTS_WATERMARK_CACHE.clear()
        _CDM_HOME_RECORDS_CACHE.clear()
    clear_qc_home_snapshot_caches()


def _ensure_analytics_cache_eviction_registered(workspace_module: Any) -> None:
    global _ANALYTICS_CACHE_EVICTION_REGISTERED
    if _ANALYTICS_CACHE_EVICTION_REGISTERED:
        return
    with _ANALYTICS_CACHE_LOCK:
        if _ANALYTICS_CACHE_EVICTION_REGISTERED:
            return
        register = getattr(
            workspace_module,
            "register_summary_cache_scope_eviction_callback",
            None,
        )
        if callable(register):
            register(_evict_luxian_analytics_cache_for_scope)
        _ANALYTICS_CACHE_EVICTION_REGISTERED = True


def _safe_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _to_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


def _to_utc_datetime(value: Any) -> Optional[datetime]:
    """将存储/事件时间戳统一为 UTC aware datetime（naive 视为 UTC）。"""
    dt = _to_datetime(value)
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _bound_to_utc(value: datetime) -> datetime:
    """将查询时间边界统一为 UTC aware datetime（naive 按医院本地 Asia/Shanghai 解释）。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=_ASIA_SHANGHAI).astimezone(timezone.utc)
    return value.astimezone(timezone.utc)


def _upper_bound_to_utc(value: datetime) -> datetime:
    """将查询上界统一为 UTC aware datetime；整秒 23:59:59（无微秒）自动扩展至 23:59:59.999999，覆盖当日最后一秒小数部分。"""
    localized = value.replace(tzinfo=_ASIA_SHANGHAI) if value.tzinfo is None else value
    if (
        localized.hour == 23
        and localized.minute == 59
        and localized.second == 59
        and localized.microsecond == 0
    ):
        localized = localized.replace(microsecond=999999)
    return localized.astimezone(timezone.utc)


def _json_loads_if_needed(value: Any) -> Any:
    if isinstance(value, (dict, list)) or value is None:
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return value
        try:
            return json.loads(text)
        except Exception:
            return value
    return value


def _serialize_scalar(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _serialize_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {key: _serialize_scalar(_json_loads_if_needed(value)) for key, value in row.items()}


def _datetime_sort_number(value: Any) -> float:
    dt = _to_utc_datetime(value)
    if dt is None:
        return 0.0
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0


@lru_cache(maxsize=32)
def _table_candidates(table_name: str, schemas: tuple[str, ...]) -> Table:
    if engine is None:
        raise RuntimeError("DATABASE_URL is not configured; workstation aggregation unavailable")

    metadata = MetaData()
    last_error: Exception | None = None
    for schema in schemas:
        try:
            return Table(table_name, metadata, schema=schema, autoload_with=engine)
        except Exception as exc:  # pragma: no cover - fallback path
            last_error = exc
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"Unable to load table {table_name}")


def _table(table_name: str, *schemas: str) -> Table:
    return _table_candidates(table_name, tuple(schemas))


def _is_doctor_case_scope(case_scope: Any) -> bool:
    return case_scope is not None and hasattr(case_scope, "doctor_name")


def _is_department_case_scope(case_scope: Any) -> bool:
    from ..doctor_case_scope import is_department_case_scope

    return is_department_case_scope(case_scope)


def _is_ordinary_browse_scope(case_scope: Any) -> bool:
    if case_scope is None:
        return False
    from ..ordinary_case_owner import OrdinaryBrowseScope

    return isinstance(case_scope, OrdinaryBrowseScope)


def _is_institute_case_scope(case_scope: Any) -> bool:
    return (
        case_scope is not None
        and not hasattr(case_scope, "doctor_name")
        and not _is_department_case_scope(case_scope)
        and not hasattr(case_scope, "department")
        and hasattr(case_scope, "institute_id")
    )


def _resolve_hospital_scope(
    *,
    case_scope: Any = None,
    institute_id: Optional[str] = None,
) -> str:
    if case_scope is not None:
        if _is_doctor_case_scope(case_scope):
            return "doctor"
        if _is_department_case_scope(case_scope):
            return "department"
        if _is_institute_case_scope(case_scope):
            return "institute"
        return "scoped"
    if _safe_text(institute_id).strip():
        return "institute"
    return "all"


def _matches_case_scope_identity(
    identity: tuple[str, str, str],
    case_scope: Any,
    *,
    department: Any = None,
) -> bool:
    if case_scope is None:
        return True
    if _is_doctor_case_scope(case_scope):
        case_refs = getattr(case_scope, "case_refs", ())
        return identity in case_refs
    if _is_department_case_scope(case_scope):
        scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip()
        if not scope_inst or identity[0] != scope_inst:
            return False
        if department is not None:
            return case_scope.matches_record(institute_id=identity[0], department=department)
        return True
    if _is_institute_case_scope(case_scope):
        scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip()
        return bool(scope_inst) and identity[0] == scope_inst
    return True


def _normalized_department_filter(value: Any) -> Optional[str]:
    from ..medical_records.query_service import normalize_department_name

    return normalize_department_name(_safe_text(value)) or None


def _normalized_department_label(value: Any) -> str:
    return _normalized_department_filter(value) or "未分科室"


class WorkstationAggregationService:
    def __init__(self, session_factory: Any | None = None) -> None:
        self._session_factory = session_factory or SessionLocal
        if self._session_factory is None:
            raise RuntimeError("DATABASE_URL is not configured; workstation aggregation unavailable")
        self._custom_qc_workspace_service: Any | None = None
        self._custom_qc_workspace_service_cls: Any | None = None

    def get_frontpage_worklist(
        self,
        *,
        department: Optional[str] = None,
        keyword: Optional[str] = None,
        queue_status: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        recipient_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._get_worklist(
            workflow_type="frontpage",
            department=department,
            keyword=keyword,
            queue_status=queue_status,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
            recipient_id=recipient_id,
        )

    def get_coding_worklist(
        self,
        *,
        department: Optional[str] = None,
        keyword: Optional[str] = None,
        queue_status: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        recipient_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._get_worklist(
            workflow_type="coding",
            department=department,
            keyword=keyword,
            queue_status=queue_status,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
            recipient_id=recipient_id,
        )

    def get_settlement_worklist(
        self,
        *,
        department: Optional[str] = None,
        keyword: Optional[str] = None,
        queue_status: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        recipient_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._get_worklist(
            workflow_type="settlement",
            department=department,
            keyword=keyword,
            queue_status=queue_status,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
            recipient_id=recipient_id,
        )

    def get_frontpage_snapshot(self, visit_id: str, *, recipient_id: Optional[str] = None) -> Dict[str, Any]:
        return self._get_snapshot("frontpage", visit_id, recipient_id=recipient_id)

    def get_coding_snapshot(self, visit_id: str, *, recipient_id: Optional[str] = None) -> Dict[str, Any]:
        return self._get_snapshot("coding", visit_id, recipient_id=recipient_id)

    def get_settlement_snapshot(self, visit_id: str, *, recipient_id: Optional[str] = None) -> Dict[str, Any]:
        return self._get_snapshot("settlement", visit_id, recipient_id=recipient_id)

    def get_home(
        self,
        *,
        target_date: Optional[str] = None,
        department: Optional[str] = None,
        severity: Optional[str] = None,
        workflow_type: Optional[str] = None,
        keyword: Optional[str] = None,
        recipient_id: Optional[str] = None,
        hotspot_limit: int = 50,
        todo_limit: int = 12,
        institute_id: Optional[str] = None,
        case_scope=None,
    ) -> Dict[str, Any]:
        session: Session = self._session_factory()
        try:
            date_value = self._parse_target_date(target_date)
            hotspots = self._build_home_hotspots(
                session,
                target_date=date_value,
                department=department,
                severity=severity,
                workflow_type=workflow_type,
                keyword=keyword,
                recipient_id=recipient_id,
                limit=hotspot_limit,
            )
            todo_items = self._build_home_todos(
                session,
                department=department,
                workflow_type=workflow_type,
                keyword=keyword,
                recipient_id=recipient_id,
                limit=todo_limit,
            )
            batch_summaries = self._load_batch_summary_notifications(
                session,
                target_date=date_value,
                recipient_id=recipient_id,
            )
            projection_kwargs: Dict[str, Any] = {
                "department": department,
                "keyword": keyword,
                "priority_limit": hotspot_limit,
            }
            if case_scope is not None:
                projection_kwargs["case_scope"] = case_scope
            if institute_id is not None:
                projection_kwargs["institute_id"] = institute_id
            clinical_qc = self._build_luxian_0609_home_projection(
                session,
                **projection_kwargs,
            )
            return {
                "date": date_value.strftime("%Y-%m-%d"),
                # 旧首页的前台/编码/结算统计仍保持兼容，不能混入全病历质控主口径。
                "kpis": self._build_home_kpis(hotspots, todo_items, batch_summaries),
                "hotspots": hotspots,
                "my_todo_summary": self._build_todo_summary(todo_items),
                "my_todo_items": todo_items,
                "batch_summaries": batch_summaries,
                # 首页科室筛选必须与全病历质控使用同一资料范围；保留旧字段名和
                # string[] 契约，不能再从兼容工作流的热点/待办反推科室。
                "department_options": clinical_qc["department_options"],
                "team_summary": self._build_team_summary(hotspots, todo_items),
                "scope": clinical_qc["scope"],
                "clinical_qc": clinical_qc,
            }
        finally:
            session.close()

    def get_luxian_0609_home(
        self,
        *,
        department: Optional[str] = None,
        keyword: Optional[str] = None,
        priority_limit: int = 20,
        case_scope=None,
        institute_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """返回当前全病历质控首页所需的最小 Canonical 汇总。

        该入口不读取旧热点、待办或通知聚合。它们仍由 ``get_home`` 为兼容页面提供，
        但不能让当前质控首页为未展示的数据承担查询耗时。
        """

        session: Session = self._session_factory()
        try:
            projection_kwargs: Dict[str, Any] = {
                "department": department,
                "keyword": keyword,
                "priority_limit": priority_limit,
            }
            if case_scope is not None:
                projection_kwargs["case_scope"] = case_scope
            if institute_id is not None:
                projection_kwargs["institute_id"] = institute_id
            clinical_qc = self._build_luxian_0609_home_projection(
                session,
                **projection_kwargs,
            )
            return {
                "department_options": clinical_qc["department_options"],
                "scope": clinical_qc["scope"],
                "clinical_qc": clinical_qc,
            }
        finally:
            session.close()

    def _is_default_loader(self, method_name: str) -> bool:
        if method_name in getattr(self, "__dict__", {}):
            return False
        cls_attr = getattr(type(self), method_name, None)
        base_attr = getattr(WorkstationAggregationService, method_name, None)
        return cls_attr is base_attr

    def _is_original_analytics_event_loader(self) -> bool:
        if "_load_luxian_0609_analytics_events" in getattr(self, "__dict__", {}):
            return False
        return (
            getattr(type(self), "_load_luxian_0609_analytics_events", None)
            is _ORIGINAL_LOAD_LUXIAN_0609_ANALYTICS_EVENTS
        )

    def _build_luxian_analytics_events_cache_key(
        self,
        session: Session,
        *,
        completed_from_utc: Optional[datetime],
        completed_to_utc: Optional[datetime],
        job_id: Optional[str],
        institute_id: Optional[str],
        case_scope: Any,
        precomputed_watermark: Optional[tuple[Any, ...]] = None,
    ) -> Optional[tuple[Any, ...]]:
        if not self._is_original_analytics_event_loader():
            return None
        if not hasattr(session, "get_bind"):
            return None
        try:
            from ...database import clinical_connection
            from .. import custom_qc_workspace_service as _workspace_module

            _ensure_analytics_cache_eviction_registered(_workspace_module)
            db_scope = _workspace_module._session_cache_scope_key(session)
            if db_scope is None:
                return None
            if precomputed_watermark is not None:
                watermark = precomputed_watermark
            else:
                workspace_service = self._get_readonly_custom_qc_workspace_service()
                watermark_reader = getattr(
                    workspace_service, "_read_luxian_summary_watermark", None
                )
                if not callable(watermark_reader):
                    return None
                watermark = watermark_reader(session)
            if watermark is None:
                return None
            active_sel = clinical_connection.current_selection()
            source_key = (
                bool(clinical_connection.configured()),
                None
                if active_sel is None
                else (
                    _safe_text(active_sel.get("id")).strip(),
                    active_sel.get("version"),
                    _safe_text(active_sel.get("binding")).strip(),
                ),
            )
            normalized_inst = _safe_text(institute_id).strip() or None
            if case_scope is None:
                scope_key: Any = ("institute", normalized_inst) if normalized_inst else ("all",)
            elif _is_ordinary_browse_scope(case_scope):
                # 投递回执位于独立临床库，业务库水位无法感知回执新增或撤销，跳过水位缓存避免脏读。
                return None
            elif _is_institute_case_scope(case_scope):
                scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
                if normalized_inst and scope_inst and normalized_inst != scope_inst:
                    scope_key = ("conflict", normalized_inst, scope_inst)
                else:
                    eff_inst = scope_inst or normalized_inst
                    scope_key = ("institute", eff_inst) if eff_inst else ("all",)
            elif _is_department_case_scope(case_scope):
                scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
                if normalized_inst and scope_inst and normalized_inst != scope_inst:
                    scope_key = ("conflict", normalized_inst, scope_inst)
                else:
                    scope_key = (
                        "department",
                        scope_inst or normalized_inst,
                        case_scope.normalized_department(),
                    )
            elif _is_doctor_case_scope(case_scope):
                scope_key = (
                    "doctor",
                    normalized_inst or _safe_text(getattr(case_scope, "institute_id", None)).strip(),
                    _safe_text(getattr(case_scope, "department", None)).strip(),
                    _safe_text(getattr(case_scope, "doctor_name", None)).strip(),
                    tuple(sorted(getattr(case_scope, "case_refs", ()))),
                )
            else:
                return None
            filter_key = (
                completed_from_utc.isoformat() if completed_from_utc is not None else None,
                completed_to_utc.isoformat() if completed_to_utc is not None else None,
                job_id,
                scope_key,
            )
            return (db_scope, source_key, watermark, filter_key)
        except Exception:
            return None

    def load_cached_luxian_0609_analytics_events(
        self,
        session: Session,
        *,
        records_by_identity: Optional[Mapping[tuple[str, str, str], Mapping[str, Any]]] = None,
        completed_from: Optional[datetime] = None,
        completed_to: Optional[datetime] = None,
        job_id: Optional[str] = None,
        scoped_filter_active: bool = False,
        case_scope=None,
        institute_id: Optional[str] = None,
        precomputed_watermark: Optional[tuple[Any, ...]] = None,
    ) -> tuple[list[Dict[str, Any]], int]:
        """带水印缓存读取统计下钻所需的 Canonical 事件，避免每次下钻重复全量扫描与反序列化。"""

        if not self._is_original_analytics_event_loader():
            return self._load_luxian_0609_analytics_events(
                session,
                records_by_identity=records_by_identity,
                completed_from=completed_from,
                completed_to=completed_to,
                job_id=job_id,
                scoped_filter_active=scoped_filter_active,
                case_scope=case_scope,
                institute_id=institute_id,
            )
        if scoped_filter_active and records_by_identity is not None and not records_by_identity:
            return [], 0
        completed_from_utc = _bound_to_utc(completed_from) if completed_from is not None else None
        completed_to_utc = _upper_bound_to_utc(completed_to) if completed_to is not None else None
        normalized_job_id = _safe_text(job_id).strip() or None
        normalized_institute_id = _safe_text(institute_id).strip() or None
        cache_key = self._build_luxian_analytics_events_cache_key(
            session,
            completed_from_utc=completed_from_utc,
            completed_to_utc=completed_to_utc,
            job_id=normalized_job_id,
            institute_id=normalized_institute_id,
            case_scope=case_scope,
            precomputed_watermark=precomputed_watermark,
        )
        if cache_key is None:
            return self._load_luxian_0609_analytics_events(
                session,
                records_by_identity=records_by_identity,
                completed_from=completed_from,
                completed_to=completed_to,
                job_id=normalized_job_id,
                scoped_filter_active=scoped_filter_active,
                case_scope=case_scope,
                institute_id=normalized_institute_id,
            )
        with _ANALYTICS_CACHE_LOCK:
            cached = _ANALYTICS_EVENTS_WATERMARK_CACHE.get(cache_key)
            if cached is not None:
                _ANALYTICS_EVENTS_WATERMARK_CACHE.move_to_end(cache_key)
        if cached is None:
            loaded_events, _ = self._load_luxian_0609_analytics_events(
                session,
                records_by_identity=None,
                completed_from=completed_from,
                completed_to=completed_to,
                job_id=normalized_job_id,
                scoped_filter_active=True,
                case_scope=case_scope,
                institute_id=normalized_institute_id,
            )
            cached = tuple(loaded_events)
            with _ANALYTICS_CACHE_LOCK:
                _ANALYTICS_EVENTS_WATERMARK_CACHE[cache_key] = cached
                _ANALYTICS_EVENTS_WATERMARK_CACHE.move_to_end(cache_key)
                while len(_ANALYTICS_EVENTS_WATERMARK_CACHE) > _ANALYTICS_EVENTS_WATERMARK_CACHE_MAX:
                    _ANALYTICS_EVENTS_WATERMARK_CACHE.popitem(last=False)
        if records_by_identity is not None:
            return [
                event for event in cached if event.get("identity") in records_by_identity
            ], 0
        return list(cached), 0

    def _build_luxian_analytics_cache_key(
        self,
        session: Session,
        *,
        completed_from_utc: Optional[datetime],
        completed_to_utc: Optional[datetime],
        department: Optional[str],
        job_id: Optional[str],
        institute_id: Optional[str],
        case_scope: Any,
    ) -> Optional[tuple[Any, ...]]:
        if not (
            self._is_default_loader("_load_luxian_home_records")
            and self._is_default_loader("_load_luxian_0609_analytics_events")
        ):
            return None
        if not hasattr(session, "get_bind"):
            return None
        try:
            from ...database import clinical_connection
            from .. import custom_qc_workspace_service as _workspace_module

            _ensure_analytics_cache_eviction_registered(_workspace_module)
            db_scope = _workspace_module._session_cache_scope_key(session)
            if db_scope is None:
                return None
            workspace_service = self._get_readonly_custom_qc_workspace_service()
            watermark_reader = getattr(
                workspace_service, "_read_luxian_summary_watermark", None
            )
            if not callable(watermark_reader):
                return None
            watermark = watermark_reader(session)
            if watermark is None:
                return None
            active_sel = clinical_connection.current_selection()
            source_key = (
                bool(clinical_connection.configured()),
                None
                if active_sel is None
                else (
                    _safe_text(active_sel.get("id")).strip(),
                    active_sel.get("version"),
                    _safe_text(active_sel.get("binding")).strip(),
                ),
            )
            if case_scope is None:
                case_scope_key: Any = None
            elif _is_doctor_case_scope(case_scope):
                case_scope_key = (
                    "doctor",
                    _safe_text(getattr(case_scope, "institute_id", None)).strip(),
                    _safe_text(getattr(case_scope, "department", None)).strip(),
                    _safe_text(getattr(case_scope, "doctor_name", None)).strip(),
                    tuple(sorted(getattr(case_scope, "case_refs", ()))),
                )
            elif _is_department_case_scope(case_scope):
                case_scope_key = (
                    "department",
                    _safe_text(getattr(case_scope, "institute_id", None)).strip(),
                    case_scope.normalized_department(),
                )
            elif _is_ordinary_browse_scope(case_scope):
                # 投递回执位于独立临床库，业务库水位无法感知回执撤销，跳过水位缓存避免脏读。
                return None
            elif _is_institute_case_scope(case_scope):
                case_scope_key = (
                    "institute",
                    _safe_text(getattr(case_scope, "institute_id", None)).strip(),
                )
            else:
                return None
            filter_key = (
                completed_from_utc.isoformat() if completed_from_utc is not None else None,
                completed_to_utc.isoformat() if completed_to_utc is not None else None,
                department,
                job_id,
                institute_id,
                case_scope_key,
            )
            return (db_scope, source_key, watermark, filter_key)
        except Exception:
            return None

    def get_luxian_0609_analytics(
        self,
        *,
        completed_from: Optional[datetime] = None,
        completed_to: Optional[datetime] = None,
        department: Optional[str] = None,
        job_id: Optional[str] = None,
        institute_id: Optional[str] = None,
        case_scope=None,
    ) -> Dict[str, Any]:
        """按已完成根任务的 Canonical Envelope 汇总泸县质控统计。

        统计事件的身份是 ``root_job_id + 三坐标``；病历数只按三坐标去重。
        该入口不读取 legacy items、Bundle 或结果文案，也不返回任何病历正文。
        """

        completed_from_utc = _bound_to_utc(completed_from) if completed_from is not None else None
        completed_to_utc = _upper_bound_to_utc(completed_to) if completed_to is not None else None
        if completed_from_utc and completed_to_utc and completed_from_utc > completed_to_utc:
            raise ValueError("completed_from 不能晚于 completed_to")
        normalized_job_id = _safe_text(job_id).strip() or None
        normalized_institute_id = _safe_text(institute_id).strip() or None
        normalized_department = _normalized_department_filter(department)
        from ..medical_records.query_service import SYNTHETIC_TEST_INSTITUTE_IDS

        session: Session = self._session_factory()
        cache_key: Optional[tuple[Any, ...]] = None
        try:
            cache_key = self._build_luxian_analytics_cache_key(
                session,
                completed_from_utc=completed_from_utc,
                completed_to_utc=completed_to_utc,
                department=normalized_department,
                job_id=normalized_job_id,
                institute_id=normalized_institute_id,
                case_scope=case_scope,
            )
            if cache_key is not None:
                with _ANALYTICS_CACHE_LOCK:
                    cached = _ANALYTICS_WATERMARK_CACHE.get(cache_key)
                    if cached is not None:
                        _ANALYTICS_WATERMARK_CACHE.move_to_end(cache_key)
                        return deepcopy(cached)

            load_kwargs: Dict[str, Any] = {
                "department": normalized_department,
                "keyword": None,
            }
            if case_scope is not None:
                load_kwargs["case_scope"] = case_scope
            if normalized_institute_id is not None:
                load_kwargs["institute_id"] = normalized_institute_id
            records = self._load_luxian_home_records(session, **load_kwargs)
            scoped_by_identity = {
                (
                    _safe_text(record.get("institute_id")).strip(),
                    _safe_text(record.get("patient_id")).strip(),
                    _safe_text(record.get("visit_id")).strip(),
                ): record
                for record in records
                if all(
                    _safe_text(record.get(key)).strip()
                    for key in ("institute_id", "patient_id", "visit_id")
                )
            }
            if _is_ordinary_browse_scope(case_scope):
                if normalized_institute_id is not None and normalized_institute_id != case_scope.institute_id:
                    scoped_by_identity = {}
                else:
                    from ..ordinary_case_owner import verified_ordinary_identities

                    verified_aliases = verified_ordinary_identities(case_scope, scoped_by_identity.keys())
                    scoped_by_identity = {
                        identity: record
                        for identity, record in scoped_by_identity.items()
                        if identity[0] == case_scope.institute_id or identity in verified_aliases
                    }
            else:
                if normalized_institute_id is not None:
                    scoped_by_identity = {
                        identity: record
                        for identity, record in scoped_by_identity.items()
                        if identity[0] == normalized_institute_id
                    }
                if case_scope is not None:
                    scoped_by_identity = {
                        identity: record
                        for identity, record in scoped_by_identity.items()
                        if _matches_case_scope_identity(identity, case_scope)
                    }
            if normalized_institute_id is None and case_scope is None:
                scoped_by_identity = {
                    identity: record
                    for identity, record in scoped_by_identity.items()
                    if identity[0] not in SYNTHETIC_TEST_INSTITUTE_IDS
                }

            # 科室下拉选项不受当前 department 筛选影响，避免选中单科后下拉自毁。
            if normalized_department is None:
                department_options = sorted(
                    {
                        _normalized_department_label(record.get("department"))
                        for record in scoped_by_identity.values()
                    }
                )
                records_by_identity = scoped_by_identity
            else:
                if self._is_default_loader("_load_luxian_home_records"):
                    department_options = self._load_luxian_department_options(
                        session,
                        case_scope=case_scope,
                        institute_id=normalized_institute_id,
                    )
                else:
                    department_options = sorted(
                        {
                            _normalized_department_label(record.get("department"))
                            for record in scoped_by_identity.values()
                        }
                    )
                records_by_identity = {
                    identity: record
                    for identity, record in scoped_by_identity.items()
                    if _normalized_department_label(record.get("department"))
                    == normalized_department
                }
            scoped_filter_active = bool(
                normalized_institute_id or case_scope is not None or normalized_department
            )
            event_loader_kwargs: Dict[str, Any] = {
                "records_by_identity": records_by_identity,
                "completed_from": completed_from,
                "completed_to": completed_to,
                "job_id": normalized_job_id,
            }
            if scoped_filter_active:
                event_loader_kwargs["scoped_filter_active"] = True
            if normalized_institute_id is not None:
                event_loader_kwargs["institute_id"] = normalized_institute_id
            if case_scope is not None:
                event_loader_kwargs["case_scope"] = case_scope
            events, invalid_total = self._load_luxian_0609_analytics_events(
                session,
                **event_loader_kwargs,
            )
            if normalized_institute_id is not None or case_scope is not None or normalized_department is not None:
                events = [
                    event
                    for event in events
                    if event.get("identity") in records_by_identity
                ]
            else:
                events = [
                    event
                    for event in events
                    if isinstance(event.get("identity"), tuple)
                    and len(event["identity"]) == 3
                    and event["identity"][0] not in SYNTHETIC_TEST_INSTITUTE_IDS
                ]
        finally:
            session.close()

        status_order = (
            "non_compliant",
            "data_gap",
            "uncertain",
            "compliant",
            "not_applicable",
            "not_executed",
        )
        from ..luxian_0609.customer_renderer import (
            SEVEN_STATE_META,
            SEVEN_STATE_ORDER,
            ensure_seven_state_fields,
        )
        status_counts = {status: 0 for status in status_order}
        seven_state_counts = {code: 0 for code in SEVEN_STATE_ORDER}
        rule_counts: Dict[str, Dict[str, int]] = {}
        rule_problem_records: Dict[str, set[tuple[str, str, str]]] = {}
        rule_non_compliant_records: Dict[str, set[tuple[str, str, str]]] = {}
        rule_data_gap_records: Dict[str, set[tuple[str, str, str]]] = {}
        rule_uncertain_records: Dict[str, set[tuple[str, str, str]]] = {}
        department_records: Dict[str, set[tuple[str, str, str]]] = {}
        department_non_compliant: Dict[str, set[tuple[str, str, str]]] = {}
        department_data_gap: Dict[str, set[tuple[str, str, str]]] = {}
        department_uncertain: Dict[str, set[tuple[str, str, str]]] = {}
        physician_records: Dict[str, set[tuple[str, str, str]]] = {}
        physician_non_compliant: Dict[str, set[tuple[str, str, str]]] = {}
        physician_data_gap: Dict[str, set[tuple[str, str, str]]] = {}
        physician_uncertain: Dict[str, set[tuple[str, str, str]]] = {}
        records_with_non_compliant: set[tuple[str, str, str]] = set()
        records_with_data_gap: set[tuple[str, str, str]] = set()
        event_identities: set[tuple[str, str, str, str]] = set()
        record_identities: set[tuple[str, str, str]] = set()
        time_buckets: Dict[str, int] = {}

        from ..luxian_0609_rule_master import load_luxian_0609_rule_master
        from ..sample_validation_rule_sets import (
            get_luxian_0609_customer_delivery_rule_ids,
        )

        rule_entries = tuple(load_luxian_0609_rule_master())
        all_rule_ids = {entry.rule_id for entry in rule_entries}
        customer_delivery_rule_ids = frozenset(
            get_luxian_0609_customer_delivery_rule_ids()
        )
        rule_names = {entry.rule_id: entry.title for entry in rule_entries}
        for event in events:
            identity = event["identity"]
            root_job_id = _safe_text(event.get("root_job_id")).strip()
            if not root_job_id or not isinstance(identity, tuple) or len(identity) != 3:
                invalid_total += 1
                continue
            event_key = (root_job_id, *identity)
            if event_key in event_identities:
                invalid_total += 1
                continue
            department_name = _normalized_department_label(event.get("department"))
            event_statuses = set()
            event_seven_codes: set[str] = set()
            validated_items: list[tuple[str, str, Mapping[str, Any]]] = []
            valid_event = True
            delivered_rule_ids: set[str] = set()
            for item in event.get("items", []):
                if not isinstance(item, Mapping):
                    valid_event = False
                    break
                rule_id = _safe_text(item.get("rule_id") or item.get("rule_code")).strip().upper()
                status = _safe_text(item.get("status")).strip()
                if (
                    not rule_id
                    or rule_id not in all_rule_ids
                    or status not in status_counts
                ):
                    valid_event = False
                    break
                # 033/034/035/041/042 are explicitly outside customer delivery;
                # they must not inflate customer analytics, while unknown IDs
                # remain fail-closed above.
                if rule_id not in customer_delivery_rule_ids:
                    continue
                if rule_id in delivered_rule_ids:
                    valid_event = False
                    break
                delivered_rule_ids.add(rule_id)
                validated_items.append((rule_id, status, item))
            if not valid_event:
                invalid_total += 1
                continue
            event_identities.add(event_key)
            record_identities.add(identity)
            department_records.setdefault(department_name, set()).add(identity)
            physician_name = _safe_text(event.get("attending_physician")).strip() or "未登记主治医师"
            physician_records.setdefault(physician_name, set()).add(identity)
            for rule_id, status, raw_item in validated_items:
                status_counts[status] += 1
                seven = ensure_seven_state_fields(raw_item)
                seven_code = seven.get("business_status_code")
                if seven_code in seven_state_counts:
                    seven_state_counts[seven_code] += 1
                    event_seven_codes.add(seven_code)
                event_statuses.add(status)
                bucket = rule_counts.setdefault(
                    rule_id,
                    {
                        "non_compliant_count": 0,
                        "data_gap_count": 0,
                        "uncertain_count": 0,
                        "evaluated_count": 0,
                    },
                )
                bucket["evaluated_count"] += 1
                if seven_code == "S02":
                    bucket["non_compliant_count"] += 1
                    rule_problem_records.setdefault(rule_id, set()).add(identity)
                    rule_non_compliant_records.setdefault(rule_id, set()).add(identity)
                elif seven_code == "S04":
                    bucket["data_gap_count"] += 1
                    rule_problem_records.setdefault(rule_id, set()).add(identity)
                    rule_data_gap_records.setdefault(rule_id, set()).add(identity)
                elif seven_code == "S05":
                    bucket["uncertain_count"] += 1
                    rule_problem_records.setdefault(rule_id, set()).add(identity)
                    rule_uncertain_records.setdefault(rule_id, set()).add(identity)
            if "S02" in event_seven_codes:
                records_with_non_compliant.add(identity)
                department_non_compliant.setdefault(department_name, set()).add(identity)
                physician_non_compliant.setdefault(physician_name, set()).add(identity)
            if "S04" in event_seven_codes:
                records_with_data_gap.add(identity)
                department_data_gap.setdefault(department_name, set()).add(identity)
                physician_data_gap.setdefault(physician_name, set()).add(identity)
            if "S05" in event_seven_codes:
                department_uncertain.setdefault(department_name, set()).add(identity)
                physician_uncertain.setdefault(physician_name, set()).add(identity)

            completed_at = _to_utc_datetime(event.get("finished_at"))
            if completed_at is not None:
                bucket = completed_at.astimezone(_ASIA_SHANGHAI).date().isoformat()
                time_buckets[bucket] = time_buckets.get(bucket, 0) + 1

        department_distribution = []
        for name, identities in department_records.items():
            nc_set = department_non_compliant.get(name, set())
            dg_set = department_data_gap.get(name, set())
            unc_set = department_uncertain.get(name, set())
            problem_set = nc_set | dg_set | unc_set
            primary_dg_set = dg_set - nc_set
            primary_unc_set = unc_set - nc_set - dg_set
            department_distribution.append(
                {
                    "department": name,
                    "distinct_record_total": len(identities),
                    "non_compliant_record_total": len(nc_set),
                    "data_gap_record_total": len(dg_set),
                    "uncertain_record_total": len(unc_set),
                    "problem_record_total": len(problem_set),
                    "primary_non_compliant_record_total": len(nc_set),
                    "primary_data_gap_record_total": len(primary_dg_set),
                    "primary_uncertain_record_total": len(primary_unc_set),
                    "canonical_invalid_or_missing_total": 0,
                }
            )
        department_distribution.sort(
            key=lambda item: (
                -item["non_compliant_record_total"],
                -item["data_gap_record_total"],
                -item["uncertain_record_total"],
                item["department"],
            )
        )
        physician_distribution = []
        for name, identities in physician_records.items():
            nc_set = physician_non_compliant.get(name, set())
            dg_set = physician_data_gap.get(name, set())
            unc_set = physician_uncertain.get(name, set())
            problem_set = nc_set | dg_set | unc_set
            primary_dg_set = dg_set - nc_set
            primary_unc_set = unc_set - nc_set - dg_set
            physician_distribution.append(
                {
                    "physician": name,
                    "distinct_record_total": len(identities),
                    "non_compliant_record_total": len(nc_set),
                    "data_gap_record_total": len(dg_set),
                    "uncertain_record_total": len(unc_set),
                    "problem_record_total": len(problem_set),
                    "primary_non_compliant_record_total": len(nc_set),
                    "primary_data_gap_record_total": len(primary_dg_set),
                    "primary_uncertain_record_total": len(primary_unc_set),
                }
            )
        physician_distribution.sort(
            key=lambda item: (
                -item["non_compliant_record_total"],
                -item["data_gap_record_total"],
                -item["uncertain_record_total"],
                item["physician"],
            )
        )
        rule_distribution = [
            {
                "rule_id": rule_id,
                "rule_name": rule_names.get(rule_id, rule_id),
                **counts,
                "distinct_record_count": len(rule_problem_records.get(rule_id, ())),
                "non_compliant_record_count": len(
                    rule_non_compliant_records.get(rule_id, ())
                ),
                "data_gap_record_count": len(rule_data_gap_records.get(rule_id, ())),
                "uncertain_record_count": len(rule_uncertain_records.get(rule_id, ())),
            }
            for rule_id, counts in rule_counts.items()
        ]
        rule_distribution.sort(
            key=lambda item: (
                -item["non_compliant_count"],
                -item["data_gap_count"],
                -item["uncertain_count"],
                item["rule_id"],
            )
        )
        time_series = (
            [
                {"bucket": bucket, "completed_event_total": count}
                for bucket, count in sorted(time_buckets.items())
            ]
            if len(time_buckets) >= 2
            else None
        )
        payload = {
            "scope": {
                "time_basis": "qc_completed_at",
                "completed_from": completed_from.isoformat() if completed_from else None,
                "completed_to": completed_to.isoformat() if completed_to else None,
                "department": normalized_department,
                "job_id": normalized_job_id,
                "scene": "final",
                "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": LUXIAN_0609_RULE_SET_VERSION,
                "hospital_scope": _resolve_hospital_scope(
                    case_scope=case_scope,
                    institute_id=normalized_institute_id,
                ),
                "generated_at": datetime.now().astimezone().isoformat(),
            },
            "kpis": {
                "distinct_record_total": len(record_identities),
                "completed_event_total": len(event_identities),
                "records_with_non_compliant": len(records_with_non_compliant),
                "records_with_data_gap": len(records_with_data_gap),
                "canonical_invalid_or_missing_total": invalid_total,
            },
            "status_distribution": [
                {"status": status, "count": status_counts[status]}
                for status in status_order
            ],
            "seven_state_counts": seven_state_counts,
            "seven_state_distribution": [
                {
                    "code": code,
                    "status": SEVEN_STATE_META[code]["status"],
                    "label": SEVEN_STATE_META[code]["label"],
                    "dimension": SEVEN_STATE_META[code]["dimension"],
                    "count": seven_state_counts[code],
                }
                for code in SEVEN_STATE_ORDER
            ],
            "department_options": department_options,
            "department_distribution": department_distribution,
            "physician_distribution": physician_distribution,
            "rule_distribution": rule_distribution[:10],
            "completion_time_series": time_series,
            "data_health": {
                "canonical_invalid_or_missing_total": invalid_total,
            },
        }
        if cache_key is not None:
            with _ANALYTICS_CACHE_LOCK:
                _ANALYTICS_WATERMARK_CACHE[cache_key] = deepcopy(payload)
                _ANALYTICS_WATERMARK_CACHE.move_to_end(cache_key)
                while len(_ANALYTICS_WATERMARK_CACHE) > _ANALYTICS_WATERMARK_CACHE_MAX:
                    _ANALYTICS_WATERMARK_CACHE.popitem(last=False)
        return payload

    def _load_luxian_0609_analytics_events(
        self,
        session: Session,
        *,
        records_by_identity: Optional[Mapping[tuple[str, str, str], Mapping[str, Any]]] = None,
        completed_from: Optional[datetime],
        completed_to: Optional[datetime],
        job_id: Optional[str],
        scoped_filter_active: bool = False,
        case_scope=None,
        institute_id: Optional[str] = None,
        precomputed_watermark: Optional[tuple[Any, ...]] = None,
    ) -> tuple[list[Dict[str, Any]], int]:
        """读取当前版本根任务的 Canonical 事件（含非 completed 根任务下已完成单病历），缺失只进入数据健康。"""

        from ...database import clinical_connection
        from .. import clinical_sources
        from ..medical_records.query_service import SYNTHETIC_TEST_INSTITUTE_IDS
        from ..qc_workspace.canonical_result_store import (
            CANONICAL_RESULT_DELIVERY_MODE as _CANONICAL_RESULT_DELIVERY_MODE,
            _CUSTOMER_STATUSES,
            RECORD_RESULT_ENVELOPE_SCHEMA as _RECORD_RESULT_ENVELOPE_SCHEMA,
        )

        if scoped_filter_active and records_by_identity is not None and not records_by_identity:
            return [], 0

        workspace_service = self._get_readonly_custom_qc_workspace_service()
        batch_job_table = workspace_service._batch_job_table
        finished_at_col = batch_job_table.c.finished_at
        status_col = batch_job_table.c.status
        finished_at_is_tz = bool(getattr(getattr(finished_at_col, "type", None), "timezone", False))
        completed_from_utc = _bound_to_utc(completed_from) if completed_from is not None else None
        completed_to_utc = _upper_bound_to_utc(completed_to) if completed_to is not None else None
        jobs_select_cols = [
            batch_job_table.c.id,
            status_col,
            finished_at_col,
            batch_job_table.c.filters_json,
            batch_job_table.c.record_ids_json,
        ]
        try:
            from sqlalchemy import inspect as _sa_inspect

            _conn = session.connection() if hasattr(session, "connection") else session.get_bind()
            _phys_cols = (
                {str(c["name"]) for c in _sa_inspect(_conn).get_columns(batch_job_table.name, schema=batch_job_table.schema)}
                if _conn is not None and _sa_inspect(_conn).has_table(batch_job_table.name, schema=batch_job_table.schema)
                else set(batch_job_table.c.keys())
            )
        except Exception:
            _phys_cols = set(batch_job_table.c.keys())
        if "scope" in batch_job_table.c and "scope" in _phys_cols:
            jobs_select_cols.append(batch_job_table.c.scope)
        if "scene" in batch_job_table.c and "scene" in _phys_cols:
            jobs_select_cols.append(batch_job_table.c.scene)
        jobs_query = select(*jobs_select_cols).where(
            and_(
                status_col.in_(
                    ("completed", "failed", "running", "queued", "canceled")
                ),
                or_(
                    and_(
                        status_col == "completed",
                        finished_at_col.is_not(None),
                    ),
                    status_col != "completed",
                ),
                or_(
                    batch_job_table.c.parent_job_id.is_(None),
                    batch_job_table.c.parent_job_id == "",
                ),
            )
        )
        if job_id:
            jobs_query = jobs_query.where(batch_job_table.c.id == job_id)
        if completed_from_utc is not None:
            from_bound = completed_from_utc if finished_at_is_tz else completed_from_utc.replace(tzinfo=None)
            jobs_query = jobs_query.where(
                or_(status_col != "completed", finished_at_col >= from_bound)
            )
        if completed_to_utc is not None:
            to_bound = completed_to_utc if finished_at_is_tz else completed_to_utc.replace(tzinfo=None)
            jobs_query = jobs_query.where(
                or_(status_col != "completed", finished_at_col <= to_bound)
            )
        jobs: Dict[str, Dict[str, Any]] = {}
        legacy_candidates: Dict[str, Dict[str, Any]] = {}
        for raw_row in session.execute(jobs_query).mappings().all():
            row = dict(raw_row)
            current_job_id = _safe_text(row.get("id")).strip()
            job_status = _safe_text(row.get("status"), "completed").strip().lower() or "completed"
            finished_at = _to_utc_datetime(row.get("finished_at"))
            filters = _json_loads_if_needed(row.get("filters_json"))
            source = filters if isinstance(filters, Mapping) else {}
            if not current_job_id:
                continue
            # 终末分析严格隔离运行病历质控任务，防止运行任务结果混入终末统计/扣分。
            row_scope = _safe_text(row.get("scope")).strip().lower()
            row_scene = _safe_text(row.get("scene")).strip().lower()
            filter_scope = _safe_text(source.get("query_scope") or source.get("scope")).strip().lower()
            if row_scope == "running" or row_scene == "running" or filter_scope == "running":
                continue
            if job_status == "completed" and (
                finished_at is None
                or (completed_from_utc is not None and finished_at < completed_from_utc)
                or (completed_to_utc is not None and finished_at > completed_to_utc)
            ):
                continue
            try:
                if not clinical_sources.job_matches(dict(source)):
                    continue
            except (ValueError, clinical_connection.ClinicalSourceConfigurationError):
                continue
            record_ids = _json_loads_if_needed(row.get("record_ids_json"))
            raw_record_refs = source.get("record_refs")
            record_refs: set[tuple[str, str, str]] = set()
            if isinstance(raw_record_refs, list):
                for raw_ref in raw_record_refs:
                    if not isinstance(raw_ref, Mapping):
                        continue
                    ref_identity = (
                        _safe_text(raw_ref.get("institute_id")).strip(),
                        _safe_text(raw_ref.get("patient_id")).strip(),
                        _safe_text(raw_ref.get("visit_id")).strip(),
                    )
                    if all(ref_identity):
                        record_refs.add(ref_identity)
            job = {
                "status": job_status,
                "finished_at": row.get("finished_at"),
                "record_ids": {
                    _safe_text(value).strip()
                    for value in record_ids
                    if _safe_text(value).strip()
                }
                if isinstance(record_ids, list)
                else set(),
                "record_refs": record_refs,
            }
            filter_rule_set_key = _safe_text(source.get("rule_set_key")).strip()
            filter_rule_set_version = _safe_text(source.get("rule_set_version")).strip()
            if (
                filter_rule_set_key == LUXIAN_0609_RULE_SET_KEY
                and filter_rule_set_version == LUXIAN_0609_RULE_SET_VERSION
            ):
                jobs[current_job_id] = job
            elif not filter_rule_set_key and not filter_rule_set_version:
                # 保留历史 summary 回退，但延迟且按任务 ID 精确读取，禁止把每个大
                # summary 拉到统计请求里再反序列化。
                legacy_candidates[current_job_id] = job
        if legacy_candidates:
            legacy_rows = session.execute(
                select(
                    batch_job_table.c.id,
                    batch_job_table.c.summary_json,
                ).where(batch_job_table.c.id.in_(list(legacy_candidates)))
            ).mappings().all()
            for raw_row in legacy_rows:
                row = dict(raw_row)
                current_job_id = _safe_text(row.get("id")).strip()
                summary = _json_loads_if_needed(row.get("summary_json"))
                if not isinstance(summary, Mapping):
                    continue
                if (
                    _safe_text(summary.get("rule_set_key")).strip() == LUXIAN_0609_RULE_SET_KEY
                    and _safe_text(summary.get("rule_set_version")).strip() == LUXIAN_0609_RULE_SET_VERSION
                ):
                    jobs[current_job_id] = legacy_candidates[current_job_id]
        if not jobs:
            return [], 0

        is_ordinary_scope = _is_ordinary_browse_scope(case_scope)
        scope_institute_id = (
            _safe_text(institute_id).strip()
            or (
                _safe_text(getattr(case_scope, "institute_id", None)).strip()
                if case_scope is not None
                else ""
            )
            or None
        )
        exclude_synthetic_global = scope_institute_id is None and case_scope is None
        envelope_table = workspace_service._record_result_envelope_table
        envelope_conditions = [
            envelope_table.c.root_job_id.in_(list(jobs)),
            envelope_table.c.rule_set_key == LUXIAN_0609_RULE_SET_KEY,
            envelope_table.c.rule_set_version == LUXIAN_0609_RULE_SET_VERSION,
        ]
        if is_ordinary_scope:
            allowed_insts = [case_scope.institute_id]
            raw_inst = _safe_text(getattr(case_scope, "raw_institute", None)).strip()
            if raw_inst and raw_inst not in allowed_insts:
                allowed_insts.append(raw_inst)
            envelope_conditions.append(
                envelope_table.c.institute_id.in_(allowed_insts)
            )
        elif scope_institute_id is not None:
            envelope_conditions.append(
                envelope_table.c.institute_id == scope_institute_id
            )
        elif exclude_synthetic_global:
            envelope_conditions.append(
                envelope_table.c.institute_id.notin_(SYNTHETIC_TEST_INSTITUTE_IDS)
            )
        envelope_cols_list = [
            envelope_table.c.root_job_id,
            envelope_table.c.institute_id,
            envelope_table.c.patient_id,
            envelope_table.c.visit_id,
            envelope_table.c.envelope_json,
        ]
        if "updated_at" in envelope_table.c:
            envelope_cols_list.append(envelope_table.c.updated_at)
        envelope_cols = tuple(envelope_cols_list)
        if (
            scoped_filter_active
            and records_by_identity is not None
            and 0 < len(records_by_identity) <= _ANALYTICS_IDENTITY_PUSHDOWN_LIMIT
        ):
            scoped_identities = sorted(records_by_identity)
            envelope_rows = []
            for start in range(0, len(scoped_identities), _ANALYTICS_IDENTITY_CHUNK_SIZE):
                chunk = scoped_identities[start : start + _ANALYTICS_IDENTITY_CHUNK_SIZE]
                envelope_rows.extend(
                    session.execute(
                        select(*envelope_cols).where(
                            and_(
                                *envelope_conditions,
                                tuple_(
                                    envelope_table.c.institute_id,
                                    envelope_table.c.patient_id,
                                    envelope_table.c.visit_id,
                                ).in_(chunk),
                            )
                        )
                    ).mappings().all()
                )
        else:
            envelope_rows = session.execute(
                select(*envelope_cols).where(and_(*envelope_conditions))
            ).mappings().all()
        rows_by_event: Dict[tuple[str, str, str, str], list[Dict[str, Any]]] = {}
        for raw_row in envelope_rows:
            row = dict(raw_row)
            root_job_id = _safe_text(row.get("root_job_id")).strip()
            identity = tuple(_safe_text(row.get(key)).strip() for key in ("institute_id", "patient_id", "visit_id"))
            if root_job_id not in jobs or not all(identity):
                continue
            if exclude_synthetic_global and identity[0] in SYNTHETIC_TEST_INSTITUTE_IDS:
                continue
            rows_by_event.setdefault((root_job_id, *identity), []).append(row)

        events: list[Dict[str, Any]] = []
        invalid_total = 0
        for root_job_id, job in jobs.items():
            is_completed_job = job.get("status", "completed") == "completed"
            record_ids = job["record_ids"]
            raw_job_refs = job.get("record_refs") or set()
            if raw_job_refs and exclude_synthetic_global:
                job_refs = {
                    ref for ref in raw_job_refs if ref[0] not in SYNTHETIC_TEST_INSTITUTE_IDS
                }
                if not job_refs:
                    continue
            else:
                job_refs = raw_job_refs
            if records_by_identity is not None:
                if job_refs:
                    matching_identities = [
                        identity
                        for identity in job_refs
                        if identity in records_by_identity
                        and (not record_ids or identity[2] in record_ids)
                    ]
                    if is_completed_job and not scoped_filter_active:
                        unresolved_visit_ids = record_ids - {
                            identity[2] for identity in matching_identities
                        }
                        invalid_total += len(unresolved_visit_ids)
                elif record_ids:
                    matching_identities = [
                        identity for identity in records_by_identity if identity[2] in record_ids
                    ]
                    if is_completed_job and not scoped_filter_active:
                        unresolved_visit_ids = record_ids - {
                            identity[2] for identity in matching_identities
                        }
                        invalid_total += len(unresolved_visit_ids)
                elif not is_completed_job:
                    matching_identities = [
                        ev_key[1:]
                        for ev_key in rows_by_event
                        if ev_key[0] == root_job_id and ev_key[1:] in records_by_identity
                    ]
                else:
                    matching_identities = []
            else:
                if job_refs:
                    matching_identities = [
                        identity
                        for identity in job_refs
                        if not record_ids or identity[2] in record_ids
                    ]
                else:
                    matching_identities = [
                        ev_key[1:]
                        for ev_key in rows_by_event
                        if ev_key[0] == root_job_id
                        and (not record_ids or ev_key[3] in record_ids)
                    ]
                if is_ordinary_scope:
                    from ..ordinary_case_owner import verified_ordinary_identities

                    verified_aliases = verified_ordinary_identities(case_scope, matching_identities)
                    matching_identities = [
                        identity
                        for identity in matching_identities
                        if identity[0] == case_scope.institute_id or identity in verified_aliases
                    ]
                elif scope_institute_id is not None:
                    matching_identities = [
                        identity
                        for identity in matching_identities
                        if identity[0] == scope_institute_id
                    ]
                elif exclude_synthetic_global:
                    matching_identities = [
                        identity
                        for identity in matching_identities
                        if identity[0] not in SYNTHETIC_TEST_INSTITUTE_IDS
                    ]
                if case_scope is not None and not is_ordinary_scope:
                    matching_identities = [
                        identity
                        for identity in matching_identities
                        if _matches_case_scope_identity(identity, case_scope)
                    ]
            for identity in matching_identities:
                candidates = rows_by_event.get((root_job_id, *identity), [])
                if not candidates:
                    if is_completed_job:
                        invalid_total += 1
                    continue
                if len(candidates) != 1:
                    invalid_total += 1
                    continue
                candidate_row = candidates[0]
                if is_completed_job:
                    event_finished_at = job["finished_at"]
                else:
                    env_updated_at = candidate_row.get("updated_at")
                    event_finished_at = (
                        env_updated_at
                        if env_updated_at is not None
                        else job["finished_at"]
                    )
                    event_finished_at_utc = _to_utc_datetime(event_finished_at)
                    if (
                        event_finished_at_utc is None
                        or (
                            completed_from_utc is not None
                            and event_finished_at_utc < completed_from_utc
                        )
                        or (
                            completed_to_utc is not None
                            and event_finished_at_utc > completed_to_utc
                        )
                    ):
                        continue
                envelope = _json_loads_if_needed(candidate_row.get("envelope_json"))
                items = envelope.get("items") if isinstance(envelope, Mapping) else None
                if (
                    not isinstance(envelope, Mapping)
                    or envelope.get("schema_version") != _RECORD_RESULT_ENVELOPE_SCHEMA
                    or envelope.get("delivery_mode") != _CANONICAL_RESULT_DELIVERY_MODE
                    or not isinstance(items, list)
                ):
                    invalid_total += 1
                    continue
                rule_ids: set[str] = set()
                valid_items: list[Dict[str, Any]] = []
                valid = True
                for item in items:
                    if not isinstance(item, Mapping):
                        valid = False
                        break
                    rule_id = _safe_text(item.get("rule_id") or item.get("rule_code")).strip().upper()
                    status = _safe_text(item.get("status")).strip()
                    if not rule_id or rule_id in rule_ids or status not in _CUSTOMER_STATUSES:
                        valid = False
                        break
                    rule_ids.add(rule_id)
                    valid_items.append(
                        {
                            **dict(item),
                            "rule_id": rule_id,
                            "status": status,
                        }
                    )
                if not valid:
                    invalid_total += 1
                    continue
                record = records_by_identity[identity] if records_by_identity is not None else {}
                events.append(
                    {
                        "root_job_id": root_job_id,
                        "identity": identity,
                        "department": _normalized_department_label(record.get("department")),
                        "attending_physician": _safe_text(record.get("attending_physician")).strip(),
                        "finished_at": event_finished_at,
                        "items": valid_items,
                    }
                )
        return events, invalid_total

    def _aggregate_luxian_0609_summary_records(
        self,
        records: Sequence[Mapping[str, Any]],
        summaries: Mapping[tuple[str, str, str], Mapping[str, Any]],
        *,
        priority_limit: int = 0,
        completed_from_utc: Optional[datetime] = None,
        completed_to_utc: Optional[datetime] = None,
        bucket_resolver: Optional[Callable[[datetime], Optional[str]]] = None,
    ) -> Dict[str, Any]:
        """首页累计与周期统计共用的逐病历权威摘要聚合逻辑，保证同源同口径。"""

        from ..luxian_0609.customer_renderer import SEVEN_STATE_ORDER
        time_window_active = completed_from_utc is not None or completed_to_utc is not None
        canonical_status_counts: Dict[str, int] = {}
        seven_state_totals: Dict[str, int] = {code: 0 for code in SEVEN_STATE_ORDER}
        has_seven_state_totals = False
        technical_error_total = 0
        qc_completed_total = 0
        qc_pending_total = 0
        qc_partial_failed_total = 0
        qc_failed_total = 0
        high_risk_review_total = 0
        defect_total = 0
        last_successful_qc_at: Optional[str] = None
        priority_items: List[Dict[str, Any]] = []
        department_distribution: Dict[str, Dict[str, int]] = {}
        physician_distribution: Dict[str, Dict[str, int]] = {}
        bucket_stats: Dict[str, Dict[str, int]] = {}
        # 按规则统计判出确定问题的病历数：同一病历同一规则只计一次，与上方逐病历口径一致
        rule_record_counts: Dict[str, int] = {}

        for record in records:
            identity = (
                _safe_text(record.get("institute_id")).strip(),
                _safe_text(record.get("patient_id")).strip(),
                _safe_text(record.get("visit_id")).strip(),
            )
            summary = summaries.get(identity) or {"status": "not_run"}
            summary_status = _safe_text(summary.get("status"), "not_run").strip()
            department_name = _normalized_department_label(record.get("department"))
            physician_name = (
                _safe_text(record.get("attending_physician")).strip()
                or "未登记主治医师"
            )

            if not time_window_active:
                department_bucket = department_distribution.setdefault(
                    department_name,
                    {
                        "records_total": 0,
                        "completed_record_total": 0,
                        "high_risk_review_total": 0,
                        "data_gap_record_total": 0,
                        "uncertain_record_total": 0,
                        "defect_total": 0,
                    },
                )
                department_bucket["records_total"] += 1
                physician_bucket = physician_distribution.setdefault(
                    physician_name,
                    {
                        "records_total": 0,
                        "completed_record_total": 0,
                        "high_risk_review_total": 0,
                        "data_gap_record_total": 0,
                        "uncertain_record_total": 0,
                        "defect_total": 0,
                    },
                )
                physician_bucket["records_total"] += 1
            else:
                department_bucket = None
                physician_bucket = None

            if summary_status == "technical_error":
                technical_error_total += 1
                continue
            if summary_status == "failed" or summary.get("execution_status") == "failed":
                qc_failed_total += 1
                continue
            if summary_status != "ready":
                qc_pending_total += 1
                continue

            completed_at = _safe_text(summary.get("completed_at")).strip() or None
            completed_dt_utc = _to_utc_datetime(completed_at) if completed_at else None
            if time_window_active:
                if completed_dt_utc is None:
                    continue
                if completed_from_utc is not None and completed_dt_utc < completed_from_utc:
                    continue
                if completed_to_utc is not None and completed_dt_utc >= completed_to_utc:
                    continue
                department_bucket = department_distribution.setdefault(
                    department_name,
                    {
                        "records_total": 0,
                        "completed_record_total": 0,
                        "partial_failed_record_total": 0,
                        "high_risk_review_total": 0,
                        "data_gap_record_total": 0,
                        "uncertain_record_total": 0,
                        "defect_total": 0,
                    },
                )
                department_bucket["records_total"] += 1
                physician_bucket = physician_distribution.setdefault(
                    physician_name,
                    {
                        "records_total": 0,
                        "completed_record_total": 0,
                        "partial_failed_record_total": 0,
                        "high_risk_review_total": 0,
                        "data_gap_record_total": 0,
                        "uncertain_record_total": 0,
                        "defect_total": 0,
                    },
                )
                physician_bucket["records_total"] += 1

            is_partial = summary.get("execution_status") == "partial_failed"
            if is_partial:
                qc_partial_failed_total += 1
                for bucket in (department_bucket, physician_bucket):
                    if bucket is not None:
                        bucket["partial_failed_record_total"] = bucket.get("partial_failed_record_total", 0) + 1
            else:
                qc_completed_total += 1
                if department_bucket is not None:
                    department_bucket["completed_record_total"] += 1
                if physician_bucket is not None:
                    physician_bucket["completed_record_total"] += 1

            raw_counts = summary.get("status_counts")
            status_counts = raw_counts if isinstance(raw_counts, dict) else {}
            normalized_counts: Dict[str, int] = {}
            for raw_status, raw_count in status_counts.items():
                try:
                    count = int(raw_count)
                except (TypeError, ValueError):
                    continue
                status = _safe_text(raw_status).strip()
                if count > 0 and status:
                    normalized_counts[status] = count
                    canonical_status_counts[status] = canonical_status_counts.get(status, 0) + count

            if not is_partial and completed_at and (
                last_successful_qc_at is None
                or _datetime_sort_number(completed_at) > _datetime_sort_number(last_successful_qc_at)
            ):
                last_successful_qc_at = completed_at

            non_compliant_count = normalized_counts.get("non_compliant", 0)
            raw_seven = summary.get("seven_state_counts")
            if isinstance(raw_seven, Mapping) and any(
                code in raw_seven for code in SEVEN_STATE_ORDER
            ):
                has_seven_state_totals = True
                normalized_seven: Dict[str, int] = {}
                for code in SEVEN_STATE_ORDER:
                    try:
                        c_val = int(raw_seven.get(code) or 0)
                    except (TypeError, ValueError):
                        c_val = 0
                    if c_val > 0:
                        normalized_seven[code] = c_val
                        seven_state_totals[code] += c_val
                # 仅将 S04 计入数据不足、S05 计入需人工复核；S06（暂未到评价时点）与 S07（技术异常）严禁混计入 S04。
                non_compliant_count = normalized_seven.get("S02", non_compliant_count)
                data_gap_count = normalized_seven.get("S04", 0)
                uncertain_count = normalized_seven.get("S05", 0)
            else:
                # 历史五态摘要无 seven_state_counts 字段时兼容既有口径。
                data_gap_count = normalized_counts.get("data_gap", 0)
                uncertain_count = normalized_counts.get("uncertain", 0)
            defect_total += non_compliant_count
            if department_bucket is not None:
                department_bucket["defect_total"] += non_compliant_count
            if physician_bucket is not None:
                physician_bucket["defect_total"] += non_compliant_count
            if non_compliant_count:
                high_risk_review_total += 1
                for rule_id in summary.get("non_compliant_rule_ids") or ():
                    normalized_rule_id = _safe_text(rule_id).strip().upper()
                    if normalized_rule_id:
                        rule_record_counts[normalized_rule_id] = (
                            rule_record_counts.get(normalized_rule_id, 0) + 1
                        )
                if department_bucket is not None:
                    department_bucket["high_risk_review_total"] += 1
                if physician_bucket is not None:
                    physician_bucket["high_risk_review_total"] += 1
            if data_gap_count:
                if department_bucket is not None:
                    department_bucket["data_gap_record_total"] += 1
                if physician_bucket is not None:
                    physician_bucket["data_gap_record_total"] += 1
            if uncertain_count:
                if department_bucket is not None:
                    department_bucket["uncertain_record_total"] += 1
                if physician_bucket is not None:
                    physician_bucket["uncertain_record_total"] += 1

            if bucket_resolver is not None and completed_dt_utc is not None:
                bucket_key = bucket_resolver(completed_dt_utc)
                if bucket_key:
                    b = bucket_stats.setdefault(
                        bucket_key,
                        {
                            "latest_record_total": 0,
                            "problem_record_total": 0,
                            "defect_total": 0,
                        },
                    )
                    b["latest_record_total"] += 1
                    if non_compliant_count:
                        b["problem_record_total"] += 1
                    b["defect_total"] += non_compliant_count

            if non_compliant_count:
                priority_kind = "non_compliant"
                priority_rank = 0
            elif data_gap_count:
                priority_kind = "data_gap"
                priority_rank = 1
            elif uncertain_count:
                priority_kind = "uncertain"
                priority_rank = 2
            else:
                continue

            if priority_limit <= 0:
                continue
            priority_items.append(
                {
                    "record_key": self._luxian_home_record_key(identity),
                    "institute_id": identity[0],
                    "patient_id": identity[1],
                    "visit_id": identity[2],
                    "patient_name": _safe_text(record.get("patient_name")),
                    "department": department_name,
                    "priority_kind": priority_kind,
                    "status_counts": normalized_counts,
                    "completed_at": completed_at,
                    "_priority_rank": priority_rank,
                }
            )

        priority_items.sort(
            key=lambda item: (
                int(item.get("_priority_rank", 9)),
                -int(dict(item.get("status_counts") or {}).get("non_compliant", 0)),
                -int(dict(item.get("status_counts") or {}).get("data_gap", 0)),
                -_datetime_sort_number(item.get("completed_at")),
                _safe_text(item.get("record_key")),
            )
        )
        for item in priority_items:
            item.pop("_priority_rank", None)

        return {
            "canonical_status_counts": canonical_status_counts,
            "seven_state_counts": seven_state_totals if has_seven_state_totals else None,
            "technical_error_total": technical_error_total,
            "qc_completed_total": qc_completed_total,
            "qc_pending_total": qc_pending_total,
            "qc_partial_failed_total": qc_partial_failed_total,
            "qc_failed_total": qc_failed_total,
            "high_risk_review_total": high_risk_review_total,
            "defect_total": defect_total,
            "last_successful_qc_at": last_successful_qc_at,
            "priority_items": priority_items[: max(0, priority_limit)],
            "department_distribution": department_distribution,
            "physician_distribution": physician_distribution,
            "bucket_stats": bucket_stats,
            "rule_record_counts": rule_record_counts,
        }

    def _build_luxian_home_snapshot_context(
        self,
        session: Session,
        *,
        view_kind: str,
        department: Optional[str],
        period: str,
        case_scope: Any,
        institute_id: Optional[str],
        require_event_loader: bool = False,
    ) -> Optional[Dict[str, str]]:
        """构建首页/周期统计水位快照上下文；任何测试桩覆盖或无法核验水位时安全跳过。"""
        if not (
            self._is_default_loader("_load_luxian_home_records")
            and self._is_default_loader("_load_scoped_luxian_home_records")
            and self._is_default_loader("_load_luxian_0609_summaries")
        ):
            return None
        if require_event_loader and not (
            self._is_default_loader("load_cached_luxian_0609_analytics_events")
            and self._is_original_analytics_event_loader()
        ):
            return None
        if not hasattr(session, "get_bind"):
            return None
        scope_key = serialize_scope_key(
            case_scope=case_scope,
            institute_id=institute_id,
        )
        if not scope_key:
            return None
        try:
            from ...database import clinical_connection
            from .. import custom_qc_workspace_service as _workspace_module

            _ensure_analytics_cache_eviction_registered(_workspace_module)
            db_scope = _workspace_module._session_cache_scope_key(session)
            if db_scope is None:
                return None
            workspace_service = self._get_readonly_custom_qc_workspace_service()
            watermark_reader = getattr(
                workspace_service, "_read_luxian_summary_watermark", None
            )
            if not callable(watermark_reader):
                return None
            raw_business_wm = watermark_reader(session)
            if raw_business_wm is None:
                return None
            cdm_watermark = read_cdm_home_watermark(session, case_scope=case_scope)
            if not cdm_watermark:
                return None
            source_key = serialize_source_key(clinical_connection)
            business_watermark = serialize_watermark(raw_business_wm)
            snapshot_key = build_snapshot_key(
                view_kind=view_kind,
                scope_key=scope_key,
                department=department,
                period=period,
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=LUXIAN_0609_RULE_SET_VERSION,
                source_key=source_key,
            )
            return {
                "db_scope": db_scope,
                "snapshot_key": snapshot_key,
                "view_kind": view_kind,
                "scope_key": scope_key,
                "department": department or "",
                "period": period or "",
                "source_key": source_key,
                "business_watermark": business_watermark,
                "raw_business_watermark": raw_business_wm,
                "cdm_watermark": cdm_watermark,
            }
        except Exception:
            return None

    def _load_scoped_luxian_home_records(
        self,
        session: Session,
        *,
        department: Optional[str],
        keyword: Optional[str] = None,
        institute_id: Optional[str] = None,
        case_scope=None,
        cdm_watermark: Optional[str] = None,
    ) -> tuple[list[Dict[str, Any]], list[Dict[str, Any]]]:
        """加载并按机构、病例范围、合成测试院区与科室统一过滤首页权威病历集。"""

        normalized_department = _normalized_department_filter(department)
        normalized_keyword = _safe_text(keyword).strip() or None
        normalized_institute_id = _safe_text(institute_id).strip() or None
        from ..medical_records.query_service import SYNTHETIC_TEST_INSTITUTE_IDS

        if case_scope is not None and hasattr(case_scope, "require_filters"):
            case_scope.require_filters(normalized_department, None)

        # 无 keyword 筛选且使用默认加载器时，按 CDM 水位缓存当前权限范围的病历集合，
        # 彻底消除 /qc-home 与 /qc-home/period-stats 同秒重复全表扫描 CDM 以及切换科室重复拉取。
        cdm_cache_key: Optional[tuple[Any, ...]] = None
        if (
            normalized_keyword is None
            and self._is_default_loader("_load_luxian_home_records")
            and hasattr(session, "get_bind")
        ):
            scope_key = serialize_scope_key(
                case_scope=case_scope,
                institute_id=normalized_institute_id,
            )
            if scope_key:
                try:
                    from ...database import clinical_connection
                    from .. import custom_qc_workspace_service as _workspace_module

                    _ensure_analytics_cache_eviction_registered(_workspace_module)
                    db_scope = _workspace_module._session_cache_scope_key(session)
                    resolved_cdm_wm = (
                        cdm_watermark
                        if cdm_watermark
                        else read_cdm_home_watermark(session, case_scope=case_scope)
                    )
                    if db_scope and resolved_cdm_wm:
                        source_key = serialize_source_key(clinical_connection)
                        cdm_cache_key = (db_scope, source_key, scope_key, resolved_cdm_wm)
                except Exception:
                    cdm_cache_key = None

        cached_scoped: Optional[tuple[Dict[str, str], ...]] = None
        if cdm_cache_key is not None:
            with _ANALYTICS_CACHE_LOCK:
                cached_scoped = _CDM_HOME_RECORDS_CACHE.get(cdm_cache_key)
                if cached_scoped is not None:
                    _CDM_HOME_RECORDS_CACHE.move_to_end(cdm_cache_key)

        if cached_scoped is not None:
            scoped_records: list[Dict[str, Any]] = list(cached_scoped)
        else:
            load_kwargs: Dict[str, Any] = {
                "department": None,
                "keyword": keyword,
            }
            if case_scope is not None:
                load_kwargs["case_scope"] = case_scope
            if normalized_institute_id is not None:
                load_kwargs["institute_id"] = normalized_institute_id

            scoped_records = self._load_luxian_home_records(session, **load_kwargs)
            if _is_ordinary_browse_scope(case_scope):
                if normalized_institute_id is not None and normalized_institute_id != case_scope.institute_id:
                    return [], []
                from ..ordinary_case_owner import verified_ordinary_identities

                identities = [
                    (
                        _safe_text(record.get("institute_id")).strip(),
                        _safe_text(record.get("patient_id")).strip(),
                        _safe_text(record.get("visit_id")).strip(),
                    )
                    for record in scoped_records
                ]
                verified_aliases = verified_ordinary_identities(case_scope, identities)
                scoped_records = [
                    record
                    for record, identity in zip(scoped_records, identities)
                    if identity[0] == case_scope.institute_id or identity in verified_aliases
                ]
            else:
                if normalized_institute_id is not None:
                    scoped_records = [
                        record
                        for record in scoped_records
                        if _safe_text(record.get("institute_id")).strip() == normalized_institute_id
                    ]
                if case_scope is not None:
                    scoped_records = [
                        record
                        for record in scoped_records
                        if _matches_case_scope_identity(
                            (
                                _safe_text(record.get("institute_id")).strip(),
                                _safe_text(record.get("patient_id")).strip(),
                                _safe_text(record.get("visit_id")).strip(),
                            ),
                            case_scope,
                            department=record.get("department"),
                        )
                    ]
            if normalized_institute_id is None and case_scope is None:
                scoped_records = [
                    record
                    for record in scoped_records
                    if _safe_text(record.get("institute_id")).strip()
                    not in SYNTHETIC_TEST_INSTITUTE_IDS
                ]
            if cdm_cache_key is not None:
                frozen_scoped = tuple(scoped_records)
                with _ANALYTICS_CACHE_LOCK:
                    _CDM_HOME_RECORDS_CACHE[cdm_cache_key] = frozen_scoped
                    _CDM_HOME_RECORDS_CACHE.move_to_end(cdm_cache_key)
                    while len(_CDM_HOME_RECORDS_CACHE) > _CDM_HOME_RECORDS_CACHE_MAX:
                        _CDM_HOME_RECORDS_CACHE.popitem(last=False)

        if normalized_department is not None:
            filtered_records = [
                record
                for record in scoped_records
                if _normalized_department_label(record.get("department"))
                == normalized_department
            ]
        else:
            filtered_records = scoped_records
        return scoped_records, filtered_records

    def get_luxian_0609_home_period_stats(
        self,
        *,
        period: Literal["today", "last_7d"] = "last_7d",
        department: Optional[str] = None,
        institute_id: Optional[str] = None,
        case_scope=None,
        now: Optional[datetime] = None,
        completed_from: Optional[datetime] = None,
        completed_to: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """管理员质控首页「今日 / 近7天」周期统计，复用首页权威摘要链与分析事件作业量。

        注：`now`、`completed_from`、`completed_to` 为内部及单测专用参数（用于固定时钟与
        全历史等价性验收），HTTP 路由不对外暴露自定义时间窗。
        """

        if period not in {"today", "last_7d"}:
            raise ValueError("period 仅支持 today 或 last_7d")
        normalized_department = _normalized_department_filter(department)
        normalized_institute_id = _safe_text(institute_id).strip() or None

        if case_scope is not None and hasattr(case_scope, "require_filters"):
            case_scope.require_filters(normalized_department, None)

        now_utc = _to_utc_datetime(now) if now is not None else datetime.now(timezone.utc)
        now_shanghai = now_utc.astimezone(_ASIA_SHANGHAI)
        today_date = now_shanghai.date()
        next_day_start = datetime(
            today_date.year, today_date.month, today_date.day, tzinfo=_ASIA_SHANGHAI
        ) + timedelta(days=1)

        if completed_from is not None or completed_to is not None:
            start_utc = _bound_to_utc(completed_from) if completed_from is not None else None
            end_utc = _bound_to_utc(completed_to) if completed_to is not None else None
            if start_utc is not None and end_utc is not None and start_utc >= end_utc:
                raise ValueError("completed_from 必须早于 completed_to")
            start_shanghai = start_utc.astimezone(_ASIA_SHANGHAI) if start_utc is not None else None
            end_shanghai = end_utc.astimezone(_ASIA_SHANGHAI) if end_utc is not None else None
        elif period == "today":
            start_shanghai = datetime(
                today_date.year, today_date.month, today_date.day, tzinfo=_ASIA_SHANGHAI
            )
            end_shanghai = next_day_start
            start_utc = start_shanghai.astimezone(timezone.utc)
            end_utc = end_shanghai.astimezone(timezone.utc)
        else:
            start_date = today_date - timedelta(days=6)
            start_shanghai = datetime(
                start_date.year, start_date.month, start_date.day, tzinfo=_ASIA_SHANGHAI
            )
            end_shanghai = next_day_start
            start_utc = start_shanghai.astimezone(timezone.utc)
            end_utc = end_shanghai.astimezone(timezone.utc)

        if period == "today":
            trend_granularity = "hour_4"
            bucket_defs = [
                {
                    "bucket": f"{slot * 4:02d}-{(slot + 1) * 4:02d}",
                    "label": f"{slot * 4:02d}:00",
                    "is_today": True,
                    "is_future": (slot * 4) > now_shanghai.hour,
                }
                for slot in range(6)
            ]

            def _resolve_bucket(dt_utc: datetime) -> Optional[str]:
                local_dt = dt_utc.astimezone(_ASIA_SHANGHAI)
                if local_dt.date() != today_date:
                    return None
                slot = min(5, max(0, local_dt.hour // 4))
                return f"{slot * 4:02d}-{(slot + 1) * 4:02d}"

        else:
            trend_granularity = "day"
            start_date = today_date - timedelta(days=6)
            bucket_defs = []
            for offset in range(7):
                day_val = start_date + timedelta(days=offset)
                bucket_defs.append(
                    {
                        "bucket": day_val.isoformat(),
                        "label": f"{day_val.month:02d}/{day_val.day:02d}",
                        "is_today": day_val == today_date,
                        "is_future": False,
                    }
                )
            valid_day_buckets = {item["bucket"] for item in bucket_defs}

            def _resolve_bucket(dt_utc: datetime) -> Optional[str]:
                day_key = dt_utc.astimezone(_ASIA_SHANGHAI).date().isoformat()
                return day_key if day_key in valid_day_buckets else None

        period_bucket = (
            f"today:{today_date.isoformat()}:s{now_shanghai.hour // 4}"
            if period == "today"
            else f"last_7d:{today_date.isoformat()}"
        )
        allow_snapshot = completed_from is None and completed_to is None

        session: Session = self._session_factory()
        snap_ctx: Optional[Dict[str, str]] = None
        session_bind: Any = None
        try:
            if allow_snapshot:
                snap_ctx = self._build_luxian_home_snapshot_context(
                    session,
                    view_kind="qc_home_period_stats",
                    department=normalized_department,
                    period=period_bucket,
                    case_scope=case_scope,
                    institute_id=normalized_institute_id,
                    require_event_loader=True,
                )
                if snap_ctx is not None:
                    cached_payload = load_qc_home_snapshot(
                        session,
                        db_scope=snap_ctx["db_scope"],
                        snapshot_key=snap_ctx["snapshot_key"],
                        business_watermark=snap_ctx["business_watermark"],
                        cdm_watermark=snap_ctx["cdm_watermark"],
                    )
                    if cached_payload is not None:
                        return cached_payload
                if hasattr(session, "get_bind"):
                    session_bind = session.get_bind()

            load_scoped_kwargs: Dict[str, Any] = {
                "department": normalized_department,
                "keyword": None,
                "institute_id": normalized_institute_id,
                "case_scope": case_scope,
            }
            if snap_ctx is not None and self._is_default_loader("_load_scoped_luxian_home_records"):
                load_scoped_kwargs["cdm_watermark"] = snap_ctx["cdm_watermark"]
            _, records = self._load_scoped_luxian_home_records(
                session,
                **load_scoped_kwargs,
            )

            record_refs = [
                {
                    "institute_id": _safe_text(record.get("institute_id")).strip(),
                    "patient_id": _safe_text(record.get("patient_id")).strip(),
                    "visit_id": _safe_text(record.get("visit_id")).strip(),
                }
                for record in records
            ]
            if snap_ctx is not None and self._is_default_loader("_load_luxian_0609_summaries"):
                summaries = self._load_luxian_0609_summaries(
                    record_refs,
                    precomputed_watermark=snap_ctx.get("raw_business_watermark"),
                )
            else:
                summaries = self._load_luxian_0609_summaries(record_refs)
            aggregated = self._aggregate_luxian_0609_summary_records(
                records,
                summaries,
                priority_limit=0,
                completed_from_utc=start_utc,
                completed_to_utc=end_utc,
                bucket_resolver=_resolve_bucket,
            )

            records_by_identity = {
                (
                    _safe_text(record.get("institute_id")).strip(),
                    _safe_text(record.get("patient_id")).strip(),
                    _safe_text(record.get("visit_id")).strip(),
                ): record
                for record in records
                if all(
                    _safe_text(record.get(key)).strip()
                    for key in ("institute_id", "patient_id", "visit_id")
                )
            }
            scoped_filter_active = bool(
                normalized_institute_id or case_scope is not None or normalized_department
            )
            events_kwargs: Dict[str, Any] = {
                "records_by_identity": records_by_identity,
                "completed_from": start_shanghai,
                "completed_to": end_shanghai,
                "scoped_filter_active": scoped_filter_active,
                "case_scope": case_scope,
                "institute_id": normalized_institute_id,
            }
            if snap_ctx is not None and self._is_default_loader("load_cached_luxian_0609_analytics_events"):
                events_kwargs["precomputed_watermark"] = snap_ctx.get("raw_business_watermark")
            events, _ = self.load_cached_luxian_0609_analytics_events(
                session,
                **events_kwargs,
            )
            event_identities: set[tuple[str, str, str, str]] = set()
            event_bucket_counts: Dict[str, int] = {}
            for event in events:
                identity = event.get("identity")
                root_job_id = _safe_text(event.get("root_job_id")).strip()
                if not root_job_id or not isinstance(identity, tuple) or len(identity) != 3:
                    continue
                if identity not in records_by_identity:
                    continue
                finished_utc = _to_utc_datetime(event.get("finished_at"))
                if finished_utc is None:
                    continue
                if start_utc is not None and finished_utc < start_utc:
                    continue
                if end_utc is not None and finished_utc >= end_utc:
                    continue
                event_key = (root_job_id, *identity)
                if event_key in event_identities:
                    continue
                event_identities.add(event_key)
                b_key = _resolve_bucket(finished_utc)
                if b_key:
                    event_bucket_counts[b_key] = event_bucket_counts.get(b_key, 0) + 1
        finally:
            session.close()

        qc_completed_total = aggregated["qc_completed_total"]
        qc_partial_failed_total = aggregated["qc_partial_failed_total"]
        qc_record_total = qc_completed_total + qc_partial_failed_total
        problem_record_total = aggregated["high_risk_review_total"]
        defect_total = aggregated["defect_total"]
        without_confirmed_problem_total = max(0, qc_record_total - problem_record_total)
        problem_rate = (
            round((problem_record_total / qc_record_total) * 100.0, 1)
            if qc_record_total
            else 0.0
        )
        average_defect_count = (
            round(defect_total / qc_record_total, 2) if qc_record_total else 0.0
        )

        bucket_stats = aggregated["bucket_stats"]
        trend = []
        for bdef in bucket_defs:
            key = bdef["bucket"]
            stats = bucket_stats.get(key) or {}
            trend.append(
                {
                    "bucket": key,
                    "label": bdef["label"],
                    "latest_record_total": int(stats.get("latest_record_total", 0)),
                    "completed_event_total": int(event_bucket_counts.get(key, 0)),
                    "problem_record_total": int(stats.get("problem_record_total", 0)),
                    "defect_total": int(stats.get("defect_total", 0)),
                    "is_today": bool(bdef["is_today"]),
                    "is_future": bool(bdef["is_future"]),
                }
            )

        department_distribution = []
        for dept_name, counts in aggregated["department_distribution"].items():
            completed_cnt = int(counts.get("completed_record_total", 0))
            partial_cnt = int(counts.get("partial_failed_record_total", 0))
            rec_total = completed_cnt + partial_cnt
            dept_defects = int(counts.get("defect_total", 0))
            department_distribution.append(
                {
                    "department": dept_name,
                    "record_total": rec_total,
                    "completed_record_total": completed_cnt,
                    "partial_failed_record_total": partial_cnt,
                    "problem_record_total": int(counts.get("high_risk_review_total", 0)),
                    "defect_total": dept_defects,
                    "average_defect_count": round(dept_defects / rec_total, 2) if rec_total else 0.0,
                }
            )
        department_distribution.sort(
            key=lambda item: (
                -item["defect_total"],
                -item["problem_record_total"],
                -item["record_total"],
                item["department"],
            )
        )

        date_from_str = (
            start_shanghai.date().isoformat()
            if start_shanghai is not None
            else (today_date if period == "today" else today_date - timedelta(days=6)).isoformat()
        )
        date_to_str = (
            (end_shanghai - timedelta(microseconds=1)).date().isoformat()
            if end_shanghai is not None
            else today_date.isoformat()
        )
        payload = {
            "scope": {
                "period": period,
                "time_basis": "qc_completed_at",
                "timezone": "Asia/Shanghai",
                "date_from": date_from_str,
                "date_to": date_to_str,
                "window_start": start_shanghai.isoformat() if start_shanghai is not None else None,
                "window_end": end_shanghai.isoformat() if end_shanghai is not None else None,
                "department": normalized_department,
                "hospital_scope": _resolve_hospital_scope(
                    case_scope=case_scope,
                    institute_id=normalized_institute_id,
                ),
                "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": LUXIAN_0609_RULE_SET_VERSION,
                "generated_at": datetime.now().astimezone().isoformat(),
            },
            "kpis": {
                "qc_record_total": qc_record_total,
                "qc_completed_total": qc_completed_total,
                "qc_partial_failed_total": qc_partial_failed_total,
                "completed_event_total": len(event_identities),
                "problem_record_total": problem_record_total,
                "problem_rate": problem_rate,
                "defect_total": defect_total,
                "average_defect_count": average_defect_count,
                "without_confirmed_problem_total": without_confirmed_problem_total,
            },
            "trend_granularity": trend_granularity,
            "trend": trend,
            "department_distribution": department_distribution,
        }
        if snap_ctx is not None:
            save_qc_home_snapshot(
                None,
                bind=session_bind,
                db_scope=snap_ctx["db_scope"],
                snapshot_key=snap_ctx["snapshot_key"],
                view_kind=snap_ctx["view_kind"],
                scope_key=snap_ctx["scope_key"],
                department=normalized_department,
                period=snap_ctx["period"],
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=LUXIAN_0609_RULE_SET_VERSION,
                source_key=snap_ctx["source_key"],
                business_watermark=snap_ctx["business_watermark"],
                cdm_watermark=snap_ctx["cdm_watermark"],
                payload=payload,
            )
        return payload

    def _build_luxian_0609_home_projection(
        self,
        session: Session,
        *,
        department: Optional[str],
        keyword: Optional[str],
        priority_limit: int,
        case_scope=None,
        institute_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按病历池相同三坐标范围聚合全病历 Canonical 质控摘要。

        首页只消费 Task 2A 的完成态 Canonical 摘要；运行态和资料同步状态没有
        三坐标权威来源时保持 unknown，不能从旧工作流、文案或文书数量回填。
        """

        normalized_department = _normalized_department_filter(department)
        normalized_keyword = _safe_text(keyword).strip() or None
        normalized_institute_id = _safe_text(institute_id).strip() or None
        effective_priority_limit = max(0, int(priority_limit))

        snap_ctx: Optional[Dict[str, str]] = None
        if normalized_keyword is None:
            if case_scope is not None and hasattr(case_scope, "require_filters"):
                case_scope.require_filters(normalized_department, None)
            snap_ctx = self._build_luxian_home_snapshot_context(
                session,
                view_kind="qc_home",
                department=normalized_department,
                period="",
                case_scope=case_scope,
                institute_id=normalized_institute_id,
                require_event_loader=False,
            )
            if snap_ctx is not None:
                cached_envelope = load_qc_home_snapshot(
                    session,
                    db_scope=snap_ctx["db_scope"],
                    snapshot_key=snap_ctx["snapshot_key"],
                    business_watermark=snap_ctx["business_watermark"],
                    cdm_watermark=snap_ctx["cdm_watermark"],
                )
                if (
                    isinstance(cached_envelope, dict)
                    and isinstance(cached_envelope.get("clinical_qc"), dict)
                    and int(cached_envelope.get("priority_limit_cap") or 0) >= effective_priority_limit
                ):
                    projection = cached_envelope["clinical_qc"]
                    if isinstance(projection.get("priority_items"), list):
                        projection["priority_items"] = projection["priority_items"][:effective_priority_limit]
                    return projection

        load_scoped_kwargs: Dict[str, Any] = {
            "department": normalized_department,
            "keyword": keyword,
            "institute_id": normalized_institute_id,
            "case_scope": case_scope,
        }
        if snap_ctx is not None and self._is_default_loader("_load_scoped_luxian_home_records"):
            load_scoped_kwargs["cdm_watermark"] = snap_ctx["cdm_watermark"]
        scoped_records, records = self._load_scoped_luxian_home_records(
            session,
            **load_scoped_kwargs,
        )

        # 科室下拉选项必须来自科室筛选前的当前范围病历，避免选中单个科室后抹去其他选项。
        department_options = sorted(
            {
                _normalized_department_label(record.get("department"))
                for record in scoped_records
            }
        )
        record_refs = [
            {
                "institute_id": _safe_text(record.get("institute_id")).strip(),
                "patient_id": _safe_text(record.get("patient_id")).strip(),
                "visit_id": _safe_text(record.get("visit_id")).strip(),
            }
            for record in records
        ]
        compute_priority_limit = (
            max(DEFAULT_HOME_PRIORITY_CAP, effective_priority_limit)
            if snap_ctx is not None
            else effective_priority_limit
        )
        if snap_ctx is not None and self._is_default_loader("_load_luxian_0609_summaries"):
            summaries = self._load_luxian_0609_summaries(
                record_refs,
                precomputed_watermark=snap_ctx.get("raw_business_watermark"),
            )
        else:
            summaries = self._load_luxian_0609_summaries(record_refs)
        aggregated = self._aggregate_luxian_0609_summary_records(
            records,
            summaries,
            priority_limit=compute_priority_limit,
        )
        canonical_status_counts = aggregated["canonical_status_counts"]
        technical_error_total = aggregated["technical_error_total"]
        qc_completed_total = aggregated["qc_completed_total"]
        qc_pending_total = aggregated["qc_pending_total"]
        qc_partial_failed_total = aggregated["qc_partial_failed_total"]
        qc_failed_total = aggregated["qc_failed_total"]
        high_risk_review_total = aggregated["high_risk_review_total"]
        last_successful_qc_at = aggregated["last_successful_qc_at"]
        priority_items = aggregated["priority_items"]
        department_distribution = aggregated["department_distribution"]
        physician_distribution = aggregated["physician_distribution"]
        rule_distribution = self._build_luxian_home_rule_distribution(
            aggregated["rule_record_counts"]
        )

        generated_at = datetime.now().astimezone().isoformat()
        full_projection = {
            "scope": {
                "hospital_scope": _resolve_hospital_scope(
                    case_scope=case_scope,
                    institute_id=normalized_institute_id,
                ),
                "department": normalized_department,
                "scene": "final",
                "rule_set_key": LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": LUXIAN_0609_RULE_SET_VERSION,
                "generated_at": generated_at,
            },
            "kpis": {
                "records_total": len(records),
                "qc_pending_total": qc_pending_total,
                "qc_completed_total": qc_completed_total,
                "high_risk_review_total": high_risk_review_total,
                **({"qc_partial_failed_total": qc_partial_failed_total} if qc_partial_failed_total else {}),
                **({"qc_failed_total": qc_failed_total} if qc_failed_total else {}),
            },
            "data_health": {
                "source_sync_status": "unknown",
                "source_error_total": 0,
                "technical_error_total": technical_error_total,
                "running_task_total": None,
                "running_task_state": "unknown",
                "last_successful_qc_at": last_successful_qc_at,
            },
            "canonical_status_counts": dict(sorted(canonical_status_counts.items())),
            "priority_items": priority_items[:compute_priority_limit],
            "department_options": department_options,
            "department_distribution": [
                {
                    "department": name,
                    **counts,
                    "average_defect_count": round(
                        counts["defect_total"] / (counts["completed_record_total"] + counts.get("partial_failed_record_total", 0)),
                        2,
                    )
                    if counts["completed_record_total"] + counts.get("partial_failed_record_total", 0)
                    else 0,
                }
                for name, counts in sorted(
                    department_distribution.items(),
                    key=lambda item: (-item[1]["high_risk_review_total"], -item[1]["records_total"], item[0]),
                )
            ],
            "physician_distribution": [
                {
                    "physician": name,
                    **counts,
                    "average_defect_count": round(
                        counts["defect_total"] / (counts["completed_record_total"] + counts.get("partial_failed_record_total", 0)),
                        2,
                    )
                    if counts["completed_record_total"] + counts.get("partial_failed_record_total", 0)
                    else 0,
                }
                for name, counts in sorted(
                    physician_distribution.items(),
                    key=lambda item: (
                        -item[1]["high_risk_review_total"],
                        -item[1]["records_total"],
                        item[0],
                    ),
                )
            ],
            "rule_family_distribution": rule_distribution,
            "trend": None,
            "comparison": None,
        }
        if snap_ctx is not None:
            save_qc_home_snapshot(
                session,
                db_scope=snap_ctx["db_scope"],
                snapshot_key=snap_ctx["snapshot_key"],
                view_kind=snap_ctx["view_kind"],
                scope_key=snap_ctx["scope_key"],
                department=normalized_department,
                period=snap_ctx["period"],
                rule_set_key=LUXIAN_0609_RULE_SET_KEY,
                rule_set_version=LUXIAN_0609_RULE_SET_VERSION,
                source_key=snap_ctx["source_key"],
                business_watermark=snap_ctx["business_watermark"],
                cdm_watermark=snap_ctx["cdm_watermark"],
                payload={
                    "priority_limit_cap": compute_priority_limit,
                    "clinical_qc": full_projection,
                },
            )
        if effective_priority_limit < compute_priority_limit:
            full_projection["priority_items"] = full_projection["priority_items"][:effective_priority_limit]
        return full_projection

    @staticmethod
    def _build_luxian_home_rule_distribution(
        rule_record_counts: Mapping[str, int],
    ) -> List[Dict[str, Any]]:
        """首页“高频问题”：每条规则判出确定问题的病历数，按病历数降序。

        沿用预留字段 rule_family_distribution，粒度为单条规则；名称与文书归属取规则主数据。
        """

        from ..luxian_0609_rule_master import load_luxian_0609_rule_master

        entries = {entry.rule_id: entry for entry in load_luxian_0609_rule_master()}
        items: List[Dict[str, Any]] = []
        for rule_id, count in rule_record_counts.items():
            if count <= 0:
                continue
            entry = entries.get(rule_id)
            items.append(
                {
                    "rule_id": rule_id,
                    "rule_name": entry.qc_point if entry is not None else rule_id,
                    "source_document": entry.source_document if entry is not None else "",
                    "non_compliant_record_total": count,
                }
            )
        items.sort(key=lambda item: (-item["non_compliant_record_total"], item["rule_id"]))
        return items

    @staticmethod
    def _luxian_home_record_key(identity: tuple[str, str, str]) -> str:
        return json.dumps(list(identity), ensure_ascii=False, separators=(",", ":"))

    def _load_luxian_home_records(
        self,
        session: Session,
        *,
        department: Optional[str],
        keyword: Optional[str],
        case_scope=None,
        institute_id: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        """复用病历池的筛选器，仅读取三坐标齐全的真实 CDM 病历。"""

        from ...database import clinical_connection

        if clinical_connection.configured():
            return self._load_independent_luxian_home_records(
                department=department,
                keyword=keyword,
                case_scope=case_scope,
                institute_id=institute_id,
            )
        return self._load_single_db_luxian_home_records(
            session,
            department=department,
            keyword=keyword,
            case_scope=case_scope,
            institute_id=institute_id,
        )

    def _load_independent_luxian_home_records(
        self,
        *,
        department: Optional[str],
        keyword: Optional[str],
        case_scope=None,
        institute_id: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        from sqlalchemy import inspect as sa_inspect
        from ...database import clinical_connection
        from .. import clinical_case_catalog as catalog_service
        from ..medical_records.query_service import SYNTHETIC_TEST_INSTITUTE_IDS

        normalized_department = _normalized_department_filter(department)
        normalized_keyword = _safe_text(keyword).strip() or None
        normalized_institute_id = _safe_text(institute_id).strip() or None

        if case_scope is not None and hasattr(case_scope, "require_filters"):
            case_scope.require_filters(normalized_department, None)

        effective_case_scope = case_scope
        effective_institute_id = normalized_institute_id
        if _is_ordinary_browse_scope(case_scope):
            scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
            if effective_institute_id and scope_inst and effective_institute_id != scope_inst:
                return []
            # 保留 OrdinaryBrowseScope 由目录查询按投递回执放行本院占位键，不得退化为原始机构等值。
            effective_institute_id = None
        elif _is_institute_case_scope(case_scope):
            scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
            if effective_institute_id and scope_inst and effective_institute_id != scope_inst:
                return []
            effective_institute_id = scope_inst or effective_institute_id
            effective_case_scope = None
        elif _is_department_case_scope(case_scope):
            scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
            if effective_institute_id and scope_inst and effective_institute_id != scope_inst:
                return []
            effective_institute_id = scope_inst or effective_institute_id
        elif _is_doctor_case_scope(case_scope):
            scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
            if effective_institute_id and scope_inst and effective_institute_id != scope_inst:
                return []
            if not getattr(case_scope, "case_refs", ()):
                return []

        clinical_engine = clinical_connection.get_engine()
        if clinical_engine is None:
            return []

        has_catalog = (
            cached_engine_has_table(clinical_engine, "admission_record", schema="cdm")
            and cached_engine_has_table(clinical_engine, "discharge_record", schema="cdm")
        )
        if not has_catalog:
            with Session(clinical_engine) as cdm_session:
                return self._load_single_db_luxian_home_records(
                    cdm_session,
                    department=normalized_department,
                    keyword=normalized_keyword,
                    case_scope=case_scope,
                    institute_id=normalized_institute_id,
                )

        source = catalog_service.catalog(clinical_engine, include_frontpage=False)
        is_unassigned_dept = normalized_department == "未分科室"
        predicates = catalog_service._predicates(
            source,
            dept=None if is_unassigned_dept else normalized_department,
            doctor=None,
            keyword=normalized_keyword,
            hospital_status="all",
            case_scope=effective_case_scope,
            institute_id=effective_institute_id,
        )
        if effective_case_scope is None and effective_institute_id is None:
            predicates.append(
                or_(
                    source.c.institute_id.is_(None),
                    source.c.institute_id.notin_(SYNTHETIC_TEST_INSTITUTE_IDS),
                )
            )
        if is_unassigned_dept:
            predicates.append(
                or_(
                    source.c.department.is_(None),
                    func.trim(source.c.department) == "",
                    func.trim(source.c.department) == "未分科室",
                )
            )
        with clinical_engine.connect() as connection:
            rows = (
                connection.execute(
                    select(
                        source.c.institute_id,
                        source.c.patient_id,
                        source.c.visit_id,
                        source.c.name,
                        source.c.doctor,
                        source.c.department,
                    ).where(*predicates)
                )
                .mappings()
                .all()
            )
        records_by_identity: Dict[tuple[str, str, str], Dict[str, str]] = {}
        for row in rows:
            identity = (
                _safe_text(row.get("institute_id")).strip(),
                _safe_text(row.get("patient_id")).strip(),
                _safe_text(row.get("visit_id")).strip(),
            )
            if not all(identity):
                continue
            records_by_identity.setdefault(
                identity,
                {
                    "institute_id": identity[0],
                    "patient_id": identity[1],
                    "visit_id": identity[2],
                    "patient_name": _safe_text(row.get("name")).strip(),
                    "attending_physician": _safe_text(row.get("doctor")).strip(),
                    "department": _normalized_department_label(row.get("department")),
                },
            )
        return list(records_by_identity.values())

    def _load_single_db_luxian_home_records(
        self,
        session: Session,
        *,
        department: Optional[str],
        keyword: Optional[str],
        case_scope=None,
        institute_id: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        from ..medical_records.query_service import (
            MedicalRecordFrontpage,
            SYNTHETIC_TEST_INSTITUTE_IDS,
            _apply_workstation_filters,
            _filter_indexed_registration_records,
            _load_hospitalization_projection_map,
            _load_indexed_registration_records,
            _workstation_department_expr,
            _workstation_discharge_join_condition,
            _workstation_discharge_summary_subquery,
        )
        from ..clinical_read import clinical_query

        normalized_department = _normalized_department_filter(department)
        normalized_institute_id = _safe_text(institute_id).strip() or None
        discharge_summary = _workstation_discharge_summary_subquery(session)

        # 单库模式下始终通过 clinical_query 遵循 DB_SCHEMA_MODE=split，避免管理员误读 public.mr。
        if isinstance(session, Session) or hasattr(session, "get_bind"):
            query = clinical_query(session, MedicalRecordFrontpage)
        else:
            try:
                query = clinical_query(session, MedicalRecordFrontpage)
            except AttributeError:
                query = session.query(MedicalRecordFrontpage)

        if discharge_summary is not None:
            query = query.outerjoin(
                discharge_summary,
                _workstation_discharge_join_condition(discharge_summary),
            )
        if case_scope is not None:
            if _is_department_case_scope(case_scope):
                query = query.filter(
                    case_scope.predicate(
                        MedicalRecordFrontpage, discharge_summary=discharge_summary
                    )
                )
            else:
                query = query.filter(case_scope.predicate(MedicalRecordFrontpage))
        if normalized_institute_id is not None:
            query = query.filter(MedicalRecordFrontpage.institute_id == normalized_institute_id)
        elif case_scope is None and hasattr(query, "filter"):
            query = query.filter(
                or_(
                    MedicalRecordFrontpage.institute_id.is_(None),
                    MedicalRecordFrontpage.institute_id.notin_(SYNTHETIC_TEST_INSTITUTE_IDS),
                )
            )
        is_unassigned_dept = normalized_department == "未分科室"
        query = _apply_workstation_filters(
            query,
            dept=None if is_unassigned_dept else normalized_department,
            doctor=None,
            keyword=keyword,
            start_date=None,
            end_date=None,
            date_field="visit",
            # 首页当前范围始终包含全院在院与出院病历；公共筛选器的住院状态
            # 参数必须显式传入，避免新增筛选合同后首页运行时漏参。
            hospital_status="all",
            sync_scope="all",
            include_department=not is_unassigned_dept,
            include_doctor=False,
            discharge_summary=discharge_summary,
        )
        dept_expr = _workstation_department_expr(discharge_summary)
        if is_unassigned_dept:
            query = query.filter(
                or_(
                    dept_expr.is_(None),
                    func.trim(dept_expr) == "",
                    func.trim(dept_expr) == "未分科室",
                )
            )
        rows = query.with_entities(
            MedicalRecordFrontpage.institute_id,
            MedicalRecordFrontpage.patient_id,
            MedicalRecordFrontpage.visit_id,
            MedicalRecordFrontpage.name.label("patient_name"),
            MedicalRecordFrontpage.attending_physician_sign.label("attending_physician"),
            dept_expr.label("department"),
        ).all()
        records_by_identity: Dict[tuple[str, str, str], Dict[str, str]] = {}
        for row in rows:
            identity = (
                _safe_text(row.institute_id).strip(),
                _safe_text(row.patient_id).strip(),
                _safe_text(row.visit_id).strip(),
            )
            if not all(identity):
                continue
            records_by_identity.setdefault(
                identity,
                {
                    "institute_id": identity[0],
                    "patient_id": identity[1],
                    "visit_id": identity[2],
                    "patient_name": _safe_text(row.patient_name).strip(),
                    "attending_physician": _safe_text(row.attending_physician).strip(),
                    "department": _normalized_department_label(row.department),
                },
            )
        indexed_raw: list[Any] = []
        if isinstance(session, Session) or hasattr(session, "get_bind"):
            try:
                indexed_raw = _load_indexed_registration_records(session)
            except Exception:
                indexed_raw = []
        if indexed_raw:
            try:
                projection_map = _load_hospitalization_projection_map(session)
            except Exception:
                projection_map = {}
            indexed_records = _filter_indexed_registration_records(
                indexed_raw,
                dept=None if is_unassigned_dept else normalized_department,
                doctor=None,
                keyword=keyword,
                start_date=None,
                end_date=None,
                date_field="visit",
                hospital_status="all",
                sync_scope="all",
                hospitalization_projection_map=projection_map,
            )
            for record in indexed_records:
                identity = (
                    _safe_text(record.institute_id).strip(),
                    _safe_text(record.patient_id).strip(),
                    _safe_text(record.visit_id).strip(),
                )
                if not all(identity):
                    continue
                if normalized_institute_id is not None and identity[0] != normalized_institute_id:
                    continue
                if case_scope is not None and not _matches_case_scope_identity(
                    identity,
                    case_scope,
                    department=record.discharge_dept_name or record.admission_dept_name,
                ):
                    continue
                if (
                    case_scope is None
                    and normalized_institute_id is None
                    and identity[0] in SYNTHETIC_TEST_INSTITUTE_IDS
                ):
                    continue
                dept_label = _normalized_department_label(
                    record.discharge_dept_name or record.admission_dept_name
                )
                if is_unassigned_dept and dept_label != "未分科室":
                    continue
                records_by_identity.setdefault(
                    identity,
                    {
                        "institute_id": identity[0],
                        "patient_id": identity[1],
                        "visit_id": identity[2],
                        "patient_name": _safe_text(record.name).strip(),
                        "attending_physician": _safe_text(
                            record.attending_physician_sign
                        ).strip(),
                        "department": dept_label,
                    },
                )
        return list(records_by_identity.values())

    def _load_luxian_department_options(
        self,
        session: Session,
        *,
        case_scope=None,
        institute_id: Optional[str] = None,
    ) -> List[str]:
        """读取不受当前 department 筛选影响的科室下拉列表（轻量 DISTINCT 查询）。"""
        from ...database import clinical_connection

        normalized_institute_id = _safe_text(institute_id).strip() or None
        if clinical_connection.configured():
            from sqlalchemy import inspect as sa_inspect
            from .. import clinical_case_catalog as catalog_service

            effective_case_scope = case_scope
            effective_institute_id = normalized_institute_id
            if _is_ordinary_browse_scope(case_scope):
                scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
                if effective_institute_id and scope_inst and effective_institute_id != scope_inst:
                    return []
                effective_institute_id = None
            elif _is_institute_case_scope(case_scope):
                scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
                if effective_institute_id and scope_inst and effective_institute_id != scope_inst:
                    return []
                effective_institute_id = scope_inst or effective_institute_id
                effective_case_scope = None
            elif _is_department_case_scope(case_scope):
                scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
                if effective_institute_id and scope_inst and effective_institute_id != scope_inst:
                    return []
                effective_institute_id = scope_inst or effective_institute_id
            elif _is_doctor_case_scope(case_scope):
                scope_inst = _safe_text(getattr(case_scope, "institute_id", None)).strip() or None
                if effective_institute_id and scope_inst and effective_institute_id != scope_inst:
                    return []
                if not getattr(case_scope, "case_refs", ()):
                    return []

            clinical_engine = clinical_connection.get_engine()
            if clinical_engine is None:
                return []
            has_catalog = (
                cached_engine_has_table(clinical_engine, "admission_record", schema="cdm")
                and cached_engine_has_table(clinical_engine, "discharge_record", schema="cdm")
            )
            if not has_catalog:
                with Session(clinical_engine) as cdm_session:
                    return self._load_single_db_luxian_department_options(
                        cdm_session,
                        case_scope=case_scope,
                        institute_id=normalized_institute_id,
                    )
            source = catalog_service.catalog(clinical_engine, include_frontpage=False)
            predicates = catalog_service._predicates(
                source,
                dept=None,
                doctor=None,
                keyword=None,
                hospital_status="all",
                case_scope=effective_case_scope,
                institute_id=effective_institute_id,
            )
            if effective_case_scope is None and effective_institute_id is None:
                from ..medical_records.query_service import SYNTHETIC_TEST_INSTITUTE_IDS

                predicates.append(
                    or_(
                        source.c.institute_id.is_(None),
                        source.c.institute_id.notin_(SYNTHETIC_TEST_INSTITUTE_IDS),
                    )
                )
            with clinical_engine.connect() as connection:
                rows = connection.execute(
                    select(source.c.department).distinct().where(*predicates)
                ).scalars().all()
            return sorted({_normalized_department_label(value) for value in rows})

        return self._load_single_db_luxian_department_options(
            session,
            case_scope=case_scope,
            institute_id=normalized_institute_id,
        )

    def _load_single_db_luxian_department_options(
        self,
        session: Session,
        *,
        case_scope=None,
        institute_id: Optional[str] = None,
    ) -> List[str]:
        from ..medical_records.query_service import (
            MedicalRecordFrontpage,
            SYNTHETIC_TEST_INSTITUTE_IDS,
            _apply_workstation_filters,
            _filter_indexed_registration_records,
            _load_hospitalization_projection_map,
            _load_indexed_registration_records,
            _workstation_department_expr,
            _workstation_discharge_join_condition,
            _workstation_discharge_summary_subquery,
        )
        from ..clinical_read import clinical_query

        normalized_institute_id = _safe_text(institute_id).strip() or None
        discharge_summary = _workstation_discharge_summary_subquery(session)
        if isinstance(session, Session) or hasattr(session, "get_bind"):
            query = clinical_query(session, MedicalRecordFrontpage)
        else:
            try:
                query = clinical_query(session, MedicalRecordFrontpage)
            except AttributeError:
                query = session.query(MedicalRecordFrontpage)

        if discharge_summary is not None:
            query = query.outerjoin(
                discharge_summary,
                _workstation_discharge_join_condition(discharge_summary),
            )
        if case_scope is not None:
            if _is_department_case_scope(case_scope):
                query = query.filter(
                    case_scope.predicate(
                        MedicalRecordFrontpage, discharge_summary=discharge_summary
                    )
                )
            else:
                query = query.filter(case_scope.predicate(MedicalRecordFrontpage))
        if normalized_institute_id is not None:
            query = query.filter(MedicalRecordFrontpage.institute_id == normalized_institute_id)
        elif case_scope is None and hasattr(query, "filter"):
            query = query.filter(
                or_(
                    MedicalRecordFrontpage.institute_id.is_(None),
                    MedicalRecordFrontpage.institute_id.notin_(SYNTHETIC_TEST_INSTITUTE_IDS),
                )
            )
        query = _apply_workstation_filters(
            query,
            dept=None,
            doctor=None,
            keyword=None,
            start_date=None,
            end_date=None,
            date_field="visit",
            hospital_status="all",
            sync_scope="all",
            include_department=False,
            include_doctor=False,
            discharge_summary=discharge_summary,
        )
        dept_expr = _workstation_department_expr(discharge_summary)
        departments: set[str] = {
            _normalized_department_label(row[0])
            for row in query.with_entities(dept_expr.label("department")).distinct().all()
        }
        indexed_raw: list[Any] = []
        if isinstance(session, Session) or hasattr(session, "get_bind"):
            try:
                indexed_raw = _load_indexed_registration_records(session)
            except Exception:
                indexed_raw = []
        if indexed_raw:
            try:
                projection_map = _load_hospitalization_projection_map(session)
            except Exception:
                projection_map = {}
            indexed_records = _filter_indexed_registration_records(
                indexed_raw,
                dept=None,
                doctor=None,
                keyword=None,
                start_date=None,
                end_date=None,
                date_field="visit",
                hospital_status="all",
                sync_scope="all",
                hospitalization_projection_map=projection_map,
            )
            for record in indexed_records:
                identity = (
                    _safe_text(record.institute_id).strip(),
                    _safe_text(record.patient_id).strip(),
                    _safe_text(record.visit_id).strip(),
                )
                if not all(identity):
                    continue
                if normalized_institute_id is not None and identity[0] != normalized_institute_id:
                    continue
                if case_scope is not None and not _matches_case_scope_identity(
                    identity,
                    case_scope,
                    department=record.discharge_dept_name or record.admission_dept_name,
                ):
                    continue
                if (
                    case_scope is None
                    and normalized_institute_id is None
                    and identity[0] in SYNTHETIC_TEST_INSTITUTE_IDS
                ):
                    continue
                departments.add(
                    _normalized_department_label(
                        record.discharge_dept_name or record.admission_dept_name
                    )
                )
        return sorted(departments)

    def _get_readonly_custom_qc_workspace_service(self) -> Any:
        from ..custom_qc_workspace_service import CustomQCWorkspaceService

        cached_cls = getattr(self, "_custom_qc_workspace_service_cls", None)
        cached_svc = getattr(self, "_custom_qc_workspace_service", None)
        if cached_svc is not None and cached_cls is CustomQCWorkspaceService:
            return cached_svc
        try:
            svc = CustomQCWorkspaceService(readonly=True)
        except TypeError:
            svc = CustomQCWorkspaceService()
        self._custom_qc_workspace_service_cls = CustomQCWorkspaceService
        self._custom_qc_workspace_service = svc
        return svc

    def _load_luxian_0609_summaries(
        self,
        record_refs: List[Dict[str, str]],
        *,
        precomputed_watermark: Optional[tuple[Any, ...]] = None,
        scene: str = "final",
    ) -> Dict[tuple[str, str, str], Dict[str, Any]]:
        """复用正式摘要入口，包含最新部分失败轮的已校验结果；默认严格隔离为终末场景。"""

        svc = self._get_readonly_custom_qc_workspace_service()
        kwargs: Dict[str, Any] = {
            "record_refs": record_refs,
            "session_factory": self._session_factory,
            "include_latest_partial": True,
            "scene": scene,
        }
        if precomputed_watermark is not None:
            kwargs["precomputed_watermark"] = precomputed_watermark
        try:
            return svc.build_luxian_0609_completed_record_result_summaries(**kwargs)
        except TypeError:
            kwargs.pop("precomputed_watermark", None)
            try:
                return svc.build_luxian_0609_completed_record_result_summaries(**kwargs)
            except TypeError:
                kwargs.pop("scene", None)
                return svc.build_luxian_0609_completed_record_result_summaries(**kwargs)

    def get_home_hotspots(
        self,
        *,
        target_date: Optional[str] = None,
        department: Optional[str] = None,
        severity: Optional[str] = None,
        workflow_type: Optional[str] = None,
        keyword: Optional[str] = None,
        recipient_id: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        session: Session = self._session_factory()
        try:
            date_value = self._parse_target_date(target_date)
            items = self._build_home_hotspots(
                session,
                target_date=date_value,
                department=department,
                severity=severity,
                workflow_type=workflow_type,
                keyword=keyword,
                recipient_id=recipient_id,
                limit=limit,
            )
            return {
                "date": date_value.strftime("%Y-%m-%d"),
                "items": items,
                "total": len(items),
            }
        finally:
            session.close()

    def get_home_todos(
        self,
        *,
        department: Optional[str] = None,
        workflow_type: Optional[str] = None,
        keyword: Optional[str] = None,
        recipient_id: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        session: Session = self._session_factory()
        try:
            items = self._build_home_todos(
                session,
                department=department,
                workflow_type=workflow_type,
                keyword=keyword,
                recipient_id=recipient_id,
                limit=limit,
            )
            return {
                "summary": self._build_todo_summary(items),
                "items": items,
                "total": len(items),
            }
        finally:
            session.close()

    def _get_worklist(
        self,
        workflow_type: str,
        *,
        department: Optional[str],
        keyword: Optional[str],
        queue_status: Optional[str],
        page: int,
        page_size: int,
        sort_by: Optional[str],
        sort_order: Optional[str],
        recipient_id: Optional[str],
    ) -> Dict[str, Any]:
        session: Session = self._session_factory()
        try:
            items = self._build_worklist_items(
                session,
                workflow_type=workflow_type,
                department=department,
                keyword=keyword,
                recipient_id=recipient_id,
            )
            if not items:
                return {
                    "items": [],
                    "total": 0,
                    "page": page,
                    "page_size": page_size,
                    "departments": [{"name": "全部科室", "total": 0, "warningCount": 0}],
                }

            if queue_status:
                items = [
                    item
                    for item in items
                    if self._queue_status_matches_filter(
                        workflow_type,
                        _safe_text(item.get("queue_status"), "pending"),
                        queue_status,
                    )
                ]
            sorted_items = self._sort_items(items, sort_by=sort_by, sort_order=sort_order)
            total = len(sorted_items)
            paged_items = sorted_items[(page - 1) * page_size : page * page_size]

            return {
                "items": [self._strip_internal_fields(item) for item in paged_items],
                "total": total,
                "page": page,
                "page_size": page_size,
                "departments": self._build_departments(items),
            }
        finally:
            session.close()

    def _get_snapshot(self, workflow_type: str, visit_id: str, *, recipient_id: Optional[str]) -> Dict[str, Any]:
        session: Session = self._session_factory()
        try:
            base_rows = self._load_base_rows(session, workflow_type=workflow_type, department=None, keyword=None, visit_id=visit_id)
            queue_state = self._load_queue_state_map(workflow_type=workflow_type, visit_ids=[visit_id]).get(visit_id)
            status_code, status_source, _ = self._resolve_queue_state(workflow_type=workflow_type, queue_state=queue_state)
            if not base_rows:
                return {
                    "visit_id": visit_id,
                    "workflow_type": workflow_type,
                    "workflow_label": WORKFLOW_LABELS[workflow_type],
                    "queue_status": status_code,
                    "queue_status_source": status_source,
                    "latest_qc_result": None,
                    "active_defects": [],
                    "latest_notification": None,
                    "recent_results": [],
                }

            base = base_rows[0]
            history = self._load_result_history(session, workflow_type, visit_id, limit=5)
            active_defects = self._load_active_defects(session, workflow_type, [visit_id]).get(visit_id, [])
            latest_notification = self._load_latest_notifications(
                session,
                workflow_type,
                [visit_id],
                recipient_id=recipient_id,
            ).get(visit_id)

            return {
                "visit_id": visit_id,
            "patient_id": base["patient_id"],
            "institute_id": base["institute_id"],
            "patient_name": base["patient_name"],
            "patient_age": base.get("patient_age"),
            "patient_sex": base.get("patient_sex"),
            "patient_gender": base.get("patient_sex"),
            "department": base["department"],
                "workflow_type": workflow_type,
                "workflow_label": WORKFLOW_LABELS[workflow_type],
                "queue_status": status_code,
                "queue_status_source": status_source,
                "latest_qc_result": history[0] if history else None,
                "active_defects": active_defects,
                "latest_notification": latest_notification,
                "recent_results": history,
            }
        finally:
            session.close()

    def _build_worklist_items(
        self,
        session: Session,
        *,
        workflow_type: str,
        department: Optional[str] = None,
        keyword: Optional[str] = None,
        recipient_id: Optional[str] = None,
        visit_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        base_rows = self._load_base_rows(
            session,
            workflow_type=workflow_type,
            department=department,
            keyword=keyword,
            visit_ids=visit_ids,
        )
        if not base_rows:
            return []

        normalized_visit_ids = [row["visit_id"] for row in base_rows]
        result_map = self._load_latest_results(session, workflow_type, normalized_visit_ids)
        defects_map = self._load_active_defects(session, workflow_type, normalized_visit_ids)
        notifications_map = self._load_latest_notifications(
            session,
            workflow_type,
            normalized_visit_ids,
            recipient_id=recipient_id,
        )
        queue_state_map = self._load_queue_state_map(workflow_type=workflow_type, visit_ids=normalized_visit_ids)

        items: List[Dict[str, Any]] = []
        for row in base_rows:
            visit_id = row["visit_id"]
            latest_result = result_map.get(visit_id)
            active_defects = defects_map.get(visit_id, [])
            latest_notification = notifications_map.get(visit_id)
            queue_state = queue_state_map.get(visit_id)
            status_code, status_source, status_updated_at = self._resolve_queue_state(
                workflow_type=workflow_type,
                queue_state=queue_state,
            )
            latest_qc_time = latest_result.get("analysis_date") or latest_result.get("created_at") if latest_result else None
            notification_updated_at = None
            notification_status = "none"
            if latest_notification:
                notification_updated_at = latest_notification.get("created_at")
                notification_status = "read" if latest_notification.get("is_read") else "unread"

            launch = WORKFLOW_TO_LAUNCH.get(workflow_type, {})
            items.append(
                {
                    "visit_id": visit_id,
                    "record_id": f"{workflow_type}::{visit_id}",
                    "patient_id": row["patient_id"],
                    "institute_id": row["institute_id"],
                    "patient_name": row["patient_name"],
                    "patient_age": row.get("patient_age"),
                    "patient_sex": row.get("patient_sex"),
                    "patient_gender": row.get("patient_sex"),
                    "department": row["department"],
                    "admission_date": row.get("admission_date"),
                    "discharge_date": row.get("discharge_date"),
                    "workflow_type": workflow_type,
                    "queue_status": status_code,
                    "queue_status_source": status_source,
                    "latest_qc_result_id": latest_result.get("id") if latest_result else None,
                    "latest_qc_score": latest_result.get("overall_score") if latest_result else None,
                    "latest_qc_grade": latest_result.get("grade") if latest_result else None,
                    "latest_qc_time": latest_qc_time,
                    "active_defect_count": len(active_defects),
                    "top_severity": self._top_severity(active_defects),
                    "risk_reason": self._build_risk_reason(active_defects),
                    "notification_status": notification_status,
                    "notification_updated_at": notification_updated_at,
                    "latest_notification_id": latest_notification.get("id") if latest_notification else None,
                    "queue_updated_at": status_updated_at,
                    "launch_action": launch.get("launch_action"),
                    "launch_stage": launch.get("launch_stage"),
                }
            )
        return items

    def _parse_target_date(self, target_date: Optional[str]) -> datetime:
        if target_date:
            try:
                return datetime.strptime(target_date, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("date 格式必须为 YYYY-MM-DD") from exc
        return datetime.now()

    def _build_home_hotspots(
        self,
        session: Session,
        *,
        target_date: datetime,
        department: Optional[str],
        severity: Optional[str],
        workflow_type: Optional[str],
        keyword: Optional[str],
        recipient_id: Optional[str],
        limit: int,
    ) -> List[Dict[str, Any]]:
        rows = self._load_notifications_for_date(
            session,
            target_date=target_date,
            recipient_id=recipient_id,
        )
        grouped: Dict[str, Dict[str, Any]] = {}
        context_visit_map: Dict[str, set[str]] = {name: set() for name in HOME_WORKFLOWS}
        for row in rows:
            notif_type = _safe_text(row.get("type")).lower()
            if notif_type.endswith(BATCH_SUMMARY_SUFFIX):
                continue
            workflow_context = self._infer_workflow_context(notif_type, _safe_text(row.get("record_id")))
            current_workflow = workflow_context.get("workflow_type")
            visit_id = workflow_context.get("visit_id")
            if not current_workflow or not visit_id:
                continue
            if workflow_type and current_workflow != workflow_type:
                continue
            item_department = self._extract_department_from_notification(row)
            if department and item_department != department:
                continue
            item_severity = _safe_text(row.get("severity") or row.get("level"), "info").lower()
            if severity and severity != "all" and item_severity != severity:
                continue

            key = f"{current_workflow}|{visit_id}|{item_severity}|{item_department}"
            current = grouped.get(key)
            created_at = _safe_text(row.get("created_at"))
            if current is None:
                current = {
                    "id": key,
                    "record_id": _safe_text(row.get("record_id")) or f"{current_workflow}::{visit_id}",
                    "visit_id": visit_id,
                    "patient_id": "",
                    "patient_name": "",
                    "department": item_department or "未分科室",
                    "workflow_type": current_workflow,
                    "severity": item_severity,
                    "title": _safe_text(row.get("title"), "病案问题集中点"),
                    "summary": _safe_text(row.get("content") or row.get("message"), "暂无描述"),
                    "occurrence_count": 0,
                    "unread_count": 0,
                    "active_defect_count": 0,
                    "latest_qc_score": None,
                    "latest_qc_grade": None,
                    "queue_status": "pending",
                    "queue_status_source": "backfill",
                    "latest_created_at": created_at,
                    "latest_notification_id": _safe_text(row.get("id")),
                    "launch_action": workflow_context.get("launch_action"),
                    "launch_stage": workflow_context.get("launch_stage"),
                }
                grouped[key] = current
            current["occurrence_count"] += 1
            if not bool(row.get("is_read")):
                current["unread_count"] += 1
            current_time = _to_utc_datetime(current.get("latest_created_at"))
            next_time = _to_utc_datetime(created_at)
            if next_time and (current_time is None or next_time > current_time):
                current["latest_created_at"] = created_at
                current["latest_notification_id"] = _safe_text(row.get("id"))
                content_text = _safe_text(row.get("content") or row.get("message"))
                if content_text:
                    current["summary"] = content_text
            context_visit_map[current_workflow].add(visit_id)

        context_map: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for workflow_name, visit_set in context_visit_map.items():
            if not visit_set:
                context_map[workflow_name] = {}
                continue
            items = self._build_worklist_items(
                session,
                workflow_type=workflow_name,
                keyword=keyword,
                recipient_id=recipient_id,
                visit_ids=sorted(visit_set),
            )
            context_map[workflow_name] = {
                _safe_text(item.get("visit_id")): item
                for item in items
            }

        result: List[Dict[str, Any]] = []
        for item in grouped.values():
            context = context_map.get(_safe_text(item.get("workflow_type")), {}).get(_safe_text(item.get("visit_id")))
            if context:
                item["patient_id"] = context.get("patient_id")
                item["patient_name"] = context.get("patient_name")
                item["patient_age"] = context.get("patient_age")
                item["patient_sex"] = context.get("patient_sex")
                item["patient_gender"] = context.get("patient_gender")
                item["department"] = context.get("department") or item["department"]
                item["active_defect_count"] = int(context.get("active_defect_count") or 0)
                item["latest_qc_score"] = context.get("latest_qc_score")
                item["latest_qc_grade"] = context.get("latest_qc_grade")
                item["queue_status"] = context.get("queue_status") or item["queue_status"]
                item["queue_status_source"] = context.get("queue_status_source") or item["queue_status_source"]
                item["record_id"] = context.get("record_id") or item["record_id"]
            result.append(item)

        result.sort(
            key=lambda item: (
                int(item.get("unread_count") or 0),
                SEVERITY_RANK.get(_safe_text(item.get("severity"), "info").lower(), 1),
                int(item.get("occurrence_count") or 0),
                _datetime_sort_number(item.get("latest_created_at")),
            ),
            reverse=True,
        )
        return result[: max(1, limit)]

    def _build_home_todos(
        self,
        session: Session,
        *,
        department: Optional[str],
        workflow_type: Optional[str],
        keyword: Optional[str],
        recipient_id: Optional[str],
        limit: int,
    ) -> List[Dict[str, Any]]:
        workflows = [workflow_type] if workflow_type in HOME_WORKFLOWS else list(HOME_WORKFLOWS)
        base_items: List[Dict[str, Any]] = []
        for name in workflows:
            base_items.extend(
                self._build_worklist_items(
                    session,
                    workflow_type=name,
                    department=department,
                    keyword=keyword,
                    recipient_id=recipient_id,
                )
            )

        todo_items: List[Dict[str, Any]] = []
        for item in base_items:
            queue_status = _safe_text(item.get("queue_status"), "pending")
            has_unread = _safe_text(item.get("notification_status")) == "unread"
            has_defects = int(item.get("active_defect_count") or 0) > 0
            is_queue_attention = queue_status in {"failed", "running"}
            is_pending_entry = (
                queue_status == "pending"
                and (
                    has_unread
                    or has_defects
                    or not item.get("latest_qc_result_id")
                )
            )
            has_attention = (
                is_queue_attention
                or is_pending_entry
                or has_defects
                or has_unread
            )
            if not has_attention:
                continue
            task_status = self._resolve_todo_task_status(item)
            due_at = (
                item.get("notification_updated_at")
                or item.get("queue_updated_at")
                or item.get("latest_qc_time")
                or item.get("discharge_date")
            )
            workflow_name = _safe_text(item.get("workflow_type"))
            todo_items.append(
                {
                    "id": f"todo::{workflow_name}::{item.get('visit_id')}",
                    "todo_type": workflow_name,
                    "record_id": item.get("record_id"),
                    "visit_id": item.get("visit_id"),
                    "patient_id": item.get("patient_id"),
                    "patient_name": item.get("patient_name"),
                    "patient_age": item.get("patient_age"),
                    "patient_sex": item.get("patient_sex"),
                    "patient_gender": item.get("patient_gender"),
                    "department": item.get("department"),
                    "workflow_type": workflow_name,
                    "task_status": task_status,
                    "priority": self._resolve_todo_priority(item),
                    "due_at": due_at,
                    "active_defect_count": int(item.get("active_defect_count") or 0),
                    "summary": item.get("risk_reason") or f"待处理{WORKFLOW_LABELS.get(workflow_name, '任务')}",
                    "notification_status": item.get("notification_status"),
                    "queue_status": item.get("queue_status"),
                    "queue_status_source": item.get("queue_status_source"),
                    "latest_qc_score": item.get("latest_qc_score"),
                    "latest_qc_grade": item.get("latest_qc_grade"),
                    "launch_action": item.get("launch_action"),
                    "launch_stage": item.get("launch_stage"),
                }
            )

        deduped_todos: Dict[str, Dict[str, Any]] = {}
        for item in todo_items:
            dedupe_key = f"{_safe_text(item.get('workflow_type'))}::{_safe_text(item.get('visit_id'))}"
            current = deduped_todos.get(dedupe_key)
            if current is None or self._should_replace_todo_item(item, current):
                deduped_todos[dedupe_key] = item

        final_todos = list(deduped_todos.values())
        final_todos.sort(
            key=lambda item: (
                TASK_STATUS_RANK.get(_safe_text(item.get("task_status"), "pending"), 9),
                self._todo_priority_rank(_safe_text(item.get("priority"), "normal")),
                -_datetime_sort_number(item.get("due_at")),
                -int(item.get("active_defect_count") or 0),
            )
        )
        return final_todos[: max(1, limit)]

    def _build_home_kpis(
        self,
        hotspots: List[Dict[str, Any]],
        todo_items: List[Dict[str, Any]],
        batch_summaries: List[Dict[str, Any]],
    ) -> Dict[str, int]:
        return {
            "hotspot_total": len(hotspots),
            "high_risk_total": sum(
                1 for item in hotspots if SEVERITY_RANK.get(_safe_text(item.get("severity"), "info").lower(), 1) >= 3
            ),
            "my_pending_total": sum(1 for item in todo_items if _safe_text(item.get("task_status")) == "pending"),
            "my_in_progress_total": sum(1 for item in todo_items if _safe_text(item.get("task_status")) == "in_progress"),
            "my_overdue_total": sum(1 for item in todo_items if _safe_text(item.get("task_status")) == "overdue"),
            "batch_summary_total": len(batch_summaries),
        }

    def _build_todo_summary(self, todo_items: List[Dict[str, Any]]) -> Dict[str, int]:
        return {
            "pending_total": sum(1 for item in todo_items if _safe_text(item.get("task_status")) == "pending"),
            "in_progress_total": sum(1 for item in todo_items if _safe_text(item.get("task_status")) == "in_progress"),
            "overdue_total": sum(1 for item in todo_items if _safe_text(item.get("task_status")) == "overdue"),
            "high_priority_total": sum(
                1 for item in todo_items if _safe_text(item.get("priority")) in {"critical", "high"}
            ),
        }

    def _build_home_departments(
        self,
        hotspots: List[Dict[str, Any]],
        todo_items: List[Dict[str, Any]],
    ) -> List[str]:
        departments = {
            _safe_text(item.get("department")).strip()
            for item in [*hotspots, *todo_items]
            if _safe_text(item.get("department")).strip()
        }
        return sorted(departments)

    def _build_team_summary(
        self,
        hotspots: List[Dict[str, Any]],
        todo_items: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        department_risk: Dict[str, int] = {}
        workflow_status: Dict[str, Dict[str, int]] = {}
        for item in hotspots:
            department = _safe_text(item.get("department"), "未分科室")
            department_risk[department] = department_risk.get(department, 0) + 1
        for item in todo_items:
            workflow_name = _safe_text(item.get("workflow_type"), "unknown")
            task_status = _safe_text(item.get("task_status"), "pending")
            bucket = workflow_status.setdefault(workflow_name, {})
            bucket[task_status] = bucket.get(task_status, 0) + 1
        return {
            "department_risk_distribution": [
                {"department": key, "count": value}
                for key, value in sorted(department_risk.items(), key=lambda pair: (-pair[1], pair[0]))
            ],
            "workflow_status_distribution": [
                {"workflow_type": key, **value}
                for key, value in sorted(workflow_status.items(), key=lambda pair: pair[0])
            ],
        }

    def _resolve_todo_task_status(self, item: Dict[str, Any]) -> str:
        queue_status = _safe_text(item.get("queue_status"), "pending")
        if queue_status == "failed":
            return "overdue"
        if queue_status == "running":
            return "in_progress"
        due_at = item.get("notification_updated_at") or item.get("queue_updated_at")
        if due_at and self._is_overdue(due_at):
            return "overdue"
        return "pending"

    def _resolve_todo_priority(self, item: Dict[str, Any]) -> str:
        queue_status = _safe_text(item.get("queue_status"), "pending")
        if queue_status == "failed":
            return "critical"
        top_severity = _safe_text(item.get("top_severity"), "info").lower()
        if SEVERITY_RANK.get(top_severity, 1) >= 3:
            return "high"
        if queue_status == "running":
            return "medium"
        return "normal"

    def _todo_priority_rank(self, priority: str) -> int:
        mapping = {
            "critical": 0,
            "high": 1,
            "medium": 2,
            "normal": 3,
        }
        return mapping.get(priority, 4)

    def _should_replace_todo_item(self, candidate: Dict[str, Any], current: Dict[str, Any]) -> bool:
        candidate_status = TASK_STATUS_RANK.get(_safe_text(candidate.get("task_status"), "pending"), 9)
        current_status = TASK_STATUS_RANK.get(_safe_text(current.get("task_status"), "pending"), 9)
        if candidate_status != current_status:
            return candidate_status < current_status

        candidate_priority = self._todo_priority_rank(_safe_text(candidate.get("priority"), "normal"))
        current_priority = self._todo_priority_rank(_safe_text(current.get("priority"), "normal"))
        if candidate_priority != current_priority:
            return candidate_priority < current_priority

        candidate_unread = 1 if _safe_text(candidate.get("notification_status")) == "unread" else 0
        current_unread = 1 if _safe_text(current.get("notification_status")) == "unread" else 0
        if candidate_unread != current_unread:
            return candidate_unread > current_unread

        return _datetime_sort_number(candidate.get("due_at")) > _datetime_sort_number(current.get("due_at"))

    def _is_overdue(self, value: Any) -> bool:
        dt = _to_utc_datetime(value)
        if dt is None:
            return False
        return dt <= datetime.now(timezone.utc) - timedelta(days=1)

    def _load_notifications_for_date(
        self,
        session: Session,
        *,
        target_date: datetime,
        recipient_id: Optional[str],
    ) -> List[Dict[str, Any]]:
        notifications = _table("notifications", "qc", "public")
        start_dt = target_date.replace(hour=0, minute=0, second=0, microsecond=0)
        end_dt = start_dt + timedelta(days=1)
        stmt = (
            select(notifications)
            .where(
                and_(
                    notifications.c.created_at >= start_dt,
                    notifications.c.created_at < end_dt,
                )
            )
            .order_by(desc(notifications.c.created_at))
        )
        if recipient_id:
            stmt = stmt.where(notifications.c.recipient_id == recipient_id)
        rows = session.execute(stmt).mappings().all()
        return [_serialize_row(dict(row)) for row in rows]

    def _load_batch_summary_notifications(
        self,
        session: Session,
        *,
        target_date: datetime,
        recipient_id: Optional[str],
    ) -> List[Dict[str, Any]]:
        rows = self._load_notifications_for_date(
            session,
            target_date=target_date,
            recipient_id=recipient_id,
        )
        result: List[Dict[str, Any]] = []
        for row in rows:
            notif_type = _safe_text(row.get("type")).lower()
            if not notif_type.endswith(BATCH_SUMMARY_SUFFIX):
                continue
            workflow_context = self._infer_workflow_context(notif_type, _safe_text(row.get("record_id")))
            result.append(
                {
                    "id": _safe_text(row.get("id")),
                    "title": _safe_text(row.get("title")),
                    "content": _safe_text(row.get("content") or row.get("message")),
                    "created_at": _safe_text(row.get("created_at")),
                    "is_read": bool(row.get("is_read")),
                    "type": notif_type,
                    "workflow_type": workflow_context.get("workflow_type") or "general",
                }
            )
        return result

    def _infer_workflow_context(self, notification_type: str, record_id: str) -> Dict[str, str]:
        normalized_type = _safe_text(notification_type).lower()
        normalized_record_id = _safe_text(record_id)
        if normalized_record_id.startswith("frontpage::"):
            visit_id = self._visit_id_from_record_id(normalized_record_id)
            return {"workflow_type": "frontpage", "visit_id": visit_id, **WORKFLOW_TO_LAUNCH["frontpage"]}
        if normalized_record_id.startswith("coding::"):
            visit_id = self._visit_id_from_record_id(normalized_record_id)
            return {"workflow_type": "coding", "visit_id": visit_id, **WORKFLOW_TO_LAUNCH["coding"]}
        if normalized_record_id.startswith("settlement::"):
            visit_id = self._visit_id_from_record_id(normalized_record_id)
            return {"workflow_type": "settlement", "visit_id": visit_id, **WORKFLOW_TO_LAUNCH["settlement"]}
        if "coding" in normalized_type:
            return {"workflow_type": "coding", "visit_id": self._visit_id_from_record_id(normalized_record_id), **WORKFLOW_TO_LAUNCH["coding"]}
        if "settlement" in normalized_type or "cost" in normalized_type:
            return {"workflow_type": "settlement", "visit_id": self._visit_id_from_record_id(normalized_record_id), **WORKFLOW_TO_LAUNCH["settlement"]}
        if "frontpage" in normalized_type:
            return {"workflow_type": "frontpage", "visit_id": self._visit_id_from_record_id(normalized_record_id), **WORKFLOW_TO_LAUNCH["frontpage"]}
        return {"workflow_type": "", "visit_id": "", "launch_action": "", "launch_stage": ""}

    def _extract_department_from_notification(self, item: Dict[str, Any]) -> str:
        for key in ("department", "dept_name", "department_name"):
            value = _safe_text(item.get(key)).strip()
            if value:
                return value
        metadata = _json_loads_if_needed(item.get("metadata"))
        if isinstance(metadata, dict):
            for key in ("department", "dept_name", "department_name"):
                value = _safe_text(metadata.get(key)).strip()
                if value:
                    return value
        payload = _json_loads_if_needed(item.get("payload"))
        if isinstance(payload, dict):
            for key in ("department", "dept_name", "department_name"):
                value = _safe_text(payload.get(key)).strip()
                if value:
                    return value
        return "未分科室"

    def _load_base_rows(
        self,
        session: Session,
        *,
        workflow_type: str,
        department: Optional[str],
        keyword: Optional[str],
        visit_id: Optional[str] = None,
        visit_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        mr = _table("mr", "cdm", "public")
        columns = [
            mr.c.institute_id.label("institute_id"),
            mr.c.patient_id.label("patient_id"),
            mr.c.visit_id.label("visit_id"),
            mr.c.name.label("patient_name"),
            func.coalesce(mr.c.age, mr.c.age_year, mr.c.age_month).label("patient_age"),
            mr.c.sex.label("patient_sex"),
            func.coalesce(mr.c.discharge_dept_name, mr.c.admission_dept_name, "").label("department"),
            mr.c.admission_datetime.label("admission_date"),
            mr.c.discharge_datetime.label("discharge_date"),
            mr.c.mr_no.label("mr_no"),
            mr.c.inpat_no.label("inpat_no"),
        ]
        stmt = select(*columns)

        if workflow_type == "settlement":
            settlement = _table("medical_insurance_settlement", "cdm", "public")
            stmt = stmt.add_columns(
                settlement.c.medinsur_serial_no.label("medinsur_serial_no"),
                settlement.c.settlement_status.label("settlement_status"),
            ).select_from(
                mr.join(
                    settlement,
                    and_(
                        mr.c.institute_id == settlement.c.institute_id,
                        mr.c.patient_id == settlement.c.patient_id,
                        mr.c.visit_id == settlement.c.visit_id,
                    ),
                )
            )

        if department:
            stmt = stmt.where(
                func.coalesce(mr.c.discharge_dept_name, mr.c.admission_dept_name, "") == department
            )
        if keyword:
            like_value = f"%{keyword}%"
            stmt = stmt.where(
                or_(
                    mr.c.name.ilike(like_value),
                    mr.c.mr_no.ilike(like_value),
                    mr.c.inpat_no.ilike(like_value),
                    mr.c.visit_id.ilike(like_value),
                )
            )
        if visit_id:
            stmt = stmt.where(mr.c.visit_id == visit_id)
        if visit_ids:
            normalized_visit_ids = [str(value).strip() for value in visit_ids if str(value).strip()]
            if normalized_visit_ids:
                stmt = stmt.where(mr.c.visit_id.in_(normalized_visit_ids))

        stmt = stmt.order_by(desc(mr.c.discharge_datetime), desc(mr.c.admission_datetime))
        rows = session.execute(stmt).mappings().all()

        deduped: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            data = _serialize_row(dict(row))
            deduped.setdefault(str(data["visit_id"]), data)
        return list(deduped.values())

    def _load_latest_results(self, session: Session, workflow_type: str, visit_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        qc_results = _table("qc_results", "qc", "public")
        record_ids = [f"{workflow_type}::{visit_id}" for visit_id in visit_ids]
        if not record_ids:
            return {}
        stmt = (
            select(qc_results)
            .where(qc_results.c.record_id.in_(record_ids))
            .order_by(desc(qc_results.c.analysis_date), desc(qc_results.c.created_at))
        )
        rows = session.execute(stmt).mappings().all()
        latest: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            data = _serialize_row(dict(row))
            visit_id = _safe_text(data.get("visit_id")) or self._visit_id_from_record_id(_safe_text(data.get("record_id")))
            if visit_id and visit_id not in latest:
                latest[visit_id] = data
        return latest

    def _load_result_history(
        self,
        session: Session,
        workflow_type: str,
        visit_id: str,
        *,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        qc_results = _table("qc_results", "qc", "public")
        record_id = f"{workflow_type}::{visit_id}"
        stmt = (
            select(qc_results)
            .where(qc_results.c.record_id == record_id)
            .order_by(desc(qc_results.c.analysis_date), desc(qc_results.c.created_at))
            .limit(limit)
        )
        rows = session.execute(stmt).mappings().all()
        return [_serialize_row(dict(row)) for row in rows]

    def _load_active_defects(
        self,
        session: Session,
        workflow_type: str,
        visit_ids: Iterable[str],
    ) -> Dict[str, List[Dict[str, Any]]]:
        defects = _table("qc_defects", "qc", "public")
        record_ids = [f"{workflow_type}::{visit_id}" for visit_id in visit_ids]
        if not record_ids:
            return {}
        stmt = (
            select(defects)
            .where(
                and_(
                    defects.c.record_id.in_(record_ids),
                    defects.c.status != "completed",
                )
            )
            .order_by(desc(defects.c.updated_at), desc(defects.c.created_at))
        )
        rows = session.execute(stmt).mappings().all()
        result: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            data = _serialize_row(dict(row))
            visit_id = self._visit_id_from_record_id(_safe_text(data.get("record_id")))
            if not visit_id:
                continue
            result.setdefault(visit_id, []).append(data)

        for visit_id, items in result.items():
            items.sort(key=self._defect_sort_key)
        return result

    def _load_latest_notifications(
        self,
        session: Session,
        workflow_type: str,
        visit_ids: Iterable[str],
        *,
        recipient_id: Optional[str],
    ) -> Dict[str, Dict[str, Any]]:
        notifications = _table("notifications", "qc", "public")
        record_ids = [f"{workflow_type}::{visit_id}" for visit_id in visit_ids]
        if not record_ids:
            return {}
        stmt = (
            select(notifications)
            .where(
                and_(
                    notifications.c.record_id.in_(record_ids),
                    notifications.c.type == NOTIFICATION_TYPES[workflow_type],
                )
            )
            .order_by(desc(notifications.c.created_at))
        )
        if recipient_id:
            stmt = stmt.where(notifications.c.recipient_id == recipient_id)
        rows = session.execute(stmt).mappings().all()
        latest: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            data = _serialize_row(dict(row))
            visit_id = self._visit_id_from_record_id(_safe_text(data.get("record_id")))
            if visit_id and visit_id not in latest:
                latest[visit_id] = data
        return latest

    def _load_queue_state_map(self, *, workflow_type: str, visit_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        queue_workflow = WORKFLOW_TO_QUEUE_WORKFLOW.get(workflow_type)
        if not queue_workflow:
            return {}
        visit_list = [str(v).strip() for v in visit_ids if str(v).strip()]
        if not visit_list:
            return {}

        states = default_workflow_queue_state_service.get_state_map(
            workflow_type=queue_workflow,
            visit_ids=visit_list,
        )
        if states:
            return states

        try:
            default_workflow_queue_state_service.backfill_from_existing_data(
                workflow_type=queue_workflow,
                visit_ids=visit_list,
            )
            return default_workflow_queue_state_service.get_state_map(
                workflow_type=queue_workflow,
                visit_ids=visit_list,
            )
        except Exception:
            return states

    def _resolve_queue_state(
        self,
        *,
        workflow_type: str,
        queue_state: Optional[Dict[str, Any]],
    ) -> tuple[str, str, Optional[str]]:
        fallback = QUEUE_STATUS_FALLBACK.get(workflow_type, "pending")
        if not queue_state:
            return fallback, "backfill", None

        status = _safe_text(queue_state.get("queue_status"), fallback).strip().lower() or fallback
        source = _safe_text(queue_state.get("queue_status_source"), "backfill").strip().lower() or "backfill"
        if status not in QUEUE_STATUS_SORT_RANK:
            status = "unknown"
        if source not in {"backfill", "runtime"}:
            source = "backfill"
        updated_at = queue_state.get("updated_at")
        updated_text = updated_at.isoformat() if isinstance(updated_at, datetime) else _safe_text(updated_at) or None
        return status, source, updated_text

    def _queue_status_matches_filter(self, workflow_type: str, status_code: str, raw_filter: str) -> bool:
        expected = _safe_text(raw_filter).strip()
        if not expected:
            return True
        if expected == status_code:
            return True
        label = QUEUE_STATUS_LABELS.get(workflow_type, {}).get(status_code, "")
        return expected == label

    def _build_risk_reason(self, defects: List[Dict[str, Any]]) -> str:
        if not defects:
            return ""
        top = sorted(defects, key=self._defect_sort_key)[:3]
        first = top[0]
        rule_name = _safe_text(first.get("rule_name")).strip()
        description = _safe_text(first.get("description")).strip()
        lead = f"{rule_name}: {description}".strip(": ").strip()
        if len(top) == 1:
            return lead
        return f"{lead} 等 {len(top)} 条问题"

    def _top_severity(self, defects: List[Dict[str, Any]]) -> str:
        if not defects:
            return "info"
        ordered = sorted(defects, key=self._defect_sort_key)
        return _safe_text(ordered[0].get("severity"), "info")

    def _defect_sort_key(self, defect: Dict[str, Any]) -> tuple[int, float]:
        severity = _safe_text(defect.get("severity"), "info").lower()
        updated_sort = _datetime_sort_number(defect.get("updated_at")) or _datetime_sort_number(defect.get("created_at"))
        return (-SEVERITY_RANK.get(severity, 1), -updated_sort)

    def _sort_items(
        self,
        items: List[Dict[str, Any]],
        *,
        sort_by: Optional[str],
        sort_order: Optional[str],
    ) -> List[Dict[str, Any]]:
        # Default queue order applies only when caller did not explicitly pass sort params.
        if sort_by is None and sort_order is None:
            def default_sort_key(item: Dict[str, Any]) -> tuple[int, float]:
                status = _safe_text(item.get("queue_status"), "unknown")
                rank = QUEUE_STATUS_SORT_RANK.get(status, 5)
                updated_sort = _datetime_sort_number(item.get("queue_updated_at"))
                return rank, -updated_sort

            return sorted(items, key=default_sort_key)

        field = sort_by if sort_by in ALLOWED_SORT_FIELDS else DEFAULT_SORT_FIELD
        reverse = str(sort_order).lower() != "asc"

        def sort_key(item: Dict[str, Any]) -> Any:
            value = item.get(field)
            if field in {"admission_date", "discharge_date", "latest_qc_time", "notification_updated_at"}:
                return _datetime_sort_number(value)
            if field == "active_defect_count":
                return int(item.get(field) or 0)
            if field == "latest_qc_score":
                raw = item.get(field)
                return float(raw or 0)
            return _safe_text(value).lower()

        return sorted(items, key=sort_key, reverse=reverse)

    def _build_departments(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        dept_map: Dict[str, Dict[str, Any]] = {}
        warning_total = 0
        for item in items:
            name = _safe_text(item.get("department"), "未分科室") or "未分科室"
            bucket = dept_map.setdefault(name, {"name": name, "total": 0, "warningCount": 0})
            bucket["total"] += 1
            if int(item.get("active_defect_count") or 0) > 0:
                bucket["warningCount"] += 1
                warning_total += 1
        ordered = sorted(dept_map.values(), key=lambda item: (-int(item["total"]), item["name"]))
        return [{"name": "全部科室", "total": len(items), "warningCount": warning_total}, *ordered]

    def _visit_id_from_record_id(self, record_id: str) -> str:
        if "::" not in record_id:
            return ""
        return record_id.split("::", 1)[1]

    def _strip_internal_fields(self, item: Dict[str, Any]) -> Dict[str, Any]:
        payload = dict(item)
        payload.pop("queue_updated_at", None)
        return payload


_ORIGINAL_LOAD_LUXIAN_0609_ANALYTICS_EVENTS = (
    WorkstationAggregationService._load_luxian_0609_analytics_events
)
default_workstation_aggregation_service = WorkstationAggregationService()
