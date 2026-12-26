"""Workstation V4 aggregated worklist and snapshot APIs."""

from __future__ import annotations

import inspect
import logging
from datetime import datetime
from typing import Any, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from ..core.pagination import HEAVY_MAX_PAGE_SIZE, page_param, page_size_param
from ..core.response import get_trace_id, success_response
from ..core.security import require_roles
from ..services.doctor_case_scope import get_doctor_case_scope
from ..services.medical_records.detail_service import (
    InstituteCaseScope,
    enforce_institute_access,
    resolve_non_global_institute_scope,
)
from ..services.medical_records.query_service import SYNTHETIC_TEST_INSTITUTE_IDS
from ..services.workstation.worklist_service import default_workstation_aggregation_service

_DEFAULT_AGGREGATION_SERVICE = default_workstation_aggregation_service
_DEFAULT_LUXIAN_ANALYTICS_FUNC = getattr(
    default_workstation_aggregation_service.get_luxian_0609_analytics, "__func__", None
)
from ..services.workstation.luxian_0609_result_analysis_service import (
    default_luxian_0609_result_analysis_service,
)
from ..storage.memory import DEFAULT_DEMO_USER_EMAILS

router = APIRouter(prefix="/api/v1/workstation", tags=["workstation"])
logger = logging.getLogger(__name__)
_DEMO_PRIVILEGED_ROLES = frozenset({"sync_admin", "super_admin", "developer"})
_DEMO_HIDDEN_STATUSES = frozenset({"data_gap", "uncertain"})
_DEMO_HIDDEN_RECORD_STATUSES = frozenset({"data_gap", "uncertain", "technical_error"})

_WORKSTATION_HOME_ROLES = (
    "admin",
    "super_admin",
    "qc_manager",
    "qc_staff",
    "dept_qc",
    "dept_director",
    "sync_admin",
    "doctor",
)
_WORKSTATION_ANALYTICS_ROLES = (
    "admin",
    "super_admin",
    "qc_manager",
    "sync_admin",
)
_WORKSTATION_WORKLIST_ROLES = (
    "admin",
    "super_admin",
    "qc_manager",
    "qc_staff",
    "sync_admin",
    "doctor",
    "coder",
)
_SYNTHETIC_INSTITUTE_IDS = tuple(sorted(SYNTHETIC_TEST_INSTITUTE_IDS))


def _current_user_id(current_user: dict | None) -> Optional[str]:
    if not current_user:
        return None
    return current_user.get("id") or current_user.get("user_id")


def _effective_case_scope(request: Request, current_user: dict | None):
    doctor_scope = get_doctor_case_scope(request)
    if doctor_scope is not None:
        return doctor_scope
    inst_scope = resolve_non_global_institute_scope(current_user)
    if inst_scope is not None:
        from ..services.ordinary_case_owner import ordinary_scope_for_actor

        return ordinary_scope_for_actor(current_user, inst_scope) or InstituteCaseScope(inst_scope)
    return None


def _filter_items_by_institute(
    items: object,
    inst_scope: Optional[str],
    case_scope: Any = None,
) -> list:
    if not isinstance(items, list):
        return []
    if inst_scope is None:
        return items
    from ..services.ordinary_case_owner import OrdinaryBrowseScope, verified_ordinary_identities

    verified_aliases: frozenset[tuple[str, str, str]] = frozenset()
    if isinstance(case_scope, OrdinaryBrowseScope):
        alias_identities = [
            (
                str(item.get("institute_id") or "").strip(),
                str(item.get("patient_id") or "").strip(),
                str(item.get("visit_id") or "").strip(),
            )
            for item in items
            if isinstance(item, dict)
            and str(item.get("institute_id") or "").strip() == case_scope.raw_institute
        ]
        if alias_identities:
            verified_aliases = verified_ordinary_identities(case_scope, alias_identities)
    return [
        item for item in items
        if isinstance(item, dict)
        and (
            str(item.get("institute_id") or "") == inst_scope
            or (
                str(item.get("institute_id") or "").strip(),
                str(item.get("patient_id") or "").strip(),
                str(item.get("visit_id") or "").strip(),
            ) in verified_aliases
        )
    ]


def _accepted_scope_kwargs(
    func: Any,
    *,
    case_scope: Any = None,
    institute_id: Optional[str] = None,
) -> dict[str, Any]:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return {}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    extra: dict[str, Any] = {}
    if case_scope is not None and ("case_scope" in params or has_var_kw):
        extra["case_scope"] = case_scope
    if institute_id is not None and ("institute_id" in params or has_var_kw):
        extra["institute_id"] = institute_id
    return extra


def _is_unexpected_kwarg_type_error(exc: TypeError, names: tuple[str, ...]) -> bool:
    msg = str(exc)
    return "unexpected keyword argument" in msg and any(
        f"'{name}'" in msg or name in msg for name in names
    )


def _has_other_institute_records(inst_scope: str) -> bool:
    from ..database import clinical_connection, connection as db_connection
    from ..database.models.cdm import MedicalRecordFrontpage
    from ..services.clinical_read import clinical_query

    if clinical_connection.configured():
        from sqlalchemy import select
        from ..services.clinical_case_catalog import catalog

        try:
            eng = clinical_connection.get_engine()
            source = catalog(eng, include_frontpage=False)
            with eng.connect() as conn:
                other = conn.execute(
                    select(source.c.institute_id)
                    .where(
                        source.c.institute_id.is_not(None),
                        source.c.institute_id != "",
                        source.c.institute_id != inst_scope,
                        source.c.institute_id.notin_(_SYNTHETIC_INSTITUTE_IDS),
                    )
                    .limit(1)
                ).first()
            return other is not None
        except Exception:
            logger.exception(
                "检查独立临床源跨院病历记录失败，按安全默认阻断: inst_scope=%s",
                inst_scope,
            )
            return True

    session_factory = getattr(db_connection, "SessionLocal", None)
    if session_factory is None:
        logger.error(
            "检查跨院病历记录失败：SessionLocal 不可用，按安全默认阻断: inst_scope=%s",
            inst_scope,
        )
        return True
    try:
        with session_factory() as session:
            other = (
                clinical_query(session, MedicalRecordFrontpage.institute_id)
                .filter(
                    MedicalRecordFrontpage.institute_id.is_not(None),
                    MedicalRecordFrontpage.institute_id != "",
                    MedicalRecordFrontpage.institute_id != inst_scope,
                    MedicalRecordFrontpage.institute_id.notin_(_SYNTHETIC_INSTITUTE_IDS),
                )
                .limit(1)
                .first()
            )
            return other is not None
    except Exception:
        logger.exception(
            "检查跨院病历记录失败，按安全默认阻断: inst_scope=%s",
            inst_scope,
        )
        return True


def _filter_worklist_payload(data: dict, inst_scope: Optional[str], case_scope: Any = None) -> dict:
    if inst_scope is None or not isinstance(data, dict):
        return data
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return data
    filtered = _filter_items_by_institute(raw_items, inst_scope, case_scope=case_scope)
    if len(filtered) == len(raw_items):
        return data
    updated = dict(data)
    updated["items"] = filtered
    updated["total"] = len(filtered)
    return updated


def _filter_home_payload(data: dict, inst_scope: Optional[str], case_scope: Any = None) -> dict:
    if inst_scope is None or not isinstance(data, dict):
        return data
    updated = dict(data)
    for key in ("hotspots", "my_todo_items", "items"):
        if isinstance(updated.get(key), list):
            filtered = _filter_items_by_institute(updated[key], inst_scope, case_scope=case_scope)
            updated[key] = filtered
            if key == "items" and "total" in updated:
                updated["total"] = len(filtered)
    for list_key in ("priority_items", "priority_records"):
        if isinstance(updated.get(list_key), list):
            updated[list_key] = _filter_items_by_institute(
                updated[list_key], inst_scope, case_scope=case_scope
            )
    clinical_qc = updated.get("clinical_qc")
    if isinstance(clinical_qc, dict):
        patched_clinical_qc = dict(clinical_qc)
        changed = False
        for list_key in ("priority_items", "priority_records"):
            if isinstance(patched_clinical_qc.get(list_key), list):
                patched_clinical_qc[list_key] = _filter_items_by_institute(
                    patched_clinical_qc[list_key], inst_scope, case_scope=case_scope
                )
                changed = True
        if changed:
            updated["clinical_qc"] = patched_clinical_qc
    return updated


def _validate_snapshot_scope(
    *,
    visit_id: str,
    institute_id: Optional[str],
    patient_id: Optional[str],
    current_user: dict | None,
) -> tuple[Optional[str], Optional[str]]:
    from ..database import clinical_connection, connection as db_connection
    from ..database.models.cdm import MedicalRecordFrontpage
    from ..services.clinical_read import clinical_query

    inst_scope = resolve_non_global_institute_scope(current_user)
    if inst_scope is not None and institute_id:
        enforce_institute_access(inst_scope, institute_id)
    effective_inst = inst_scope or (str(institute_id).strip() if institute_id else None)
    effective_pat = str(patient_id).strip() if patient_id else None

    if clinical_connection.configured():
        from sqlalchemy import select
        from ..services.clinical_case_catalog import KEYS, catalog

        try:
            eng = clinical_connection.get_engine()
            source = catalog(eng, include_frontpage=False)
            cond = source.c.visit_id == visit_id
            if effective_inst:
                cond &= source.c.institute_id == effective_inst
            if effective_pat:
                cond &= source.c.patient_id == effective_pat
            with eng.connect() as conn:
                rows = conn.execute(select(*[source.c[k] for k in KEYS]).where(cond).limit(2)).all()
                if len(rows) > 1:
                    raise HTTPException(
                        status_code=409,
                        detail="就诊号命中多份跨院或重复病历，请提供完整三坐标",
                    )
                if not rows and inst_scope is not None:
                    any_other = conn.execute(
                        select(source.c.institute_id).where(source.c.visit_id == visit_id).limit(1)
                    ).first()
                    if any_other is not None:
                        raise HTTPException(status_code=403, detail="无权访问其他机构病历快照")
        except HTTPException:
            raise
        except Exception:
            logger.exception("校验独立临床源病历快照机构范围失败: visit_id=%s", visit_id)
            raise HTTPException(
                status_code=503,
                detail="病历快照机构范围校验服务暂不可用，请稍后重试",
            ) from None
        return effective_inst, effective_pat

    session_factory = getattr(db_connection, "SessionLocal", None)
    if session_factory is None:
        logger.error("校验病历快照机构范围失败：SessionLocal 不可用: visit_id=%s", visit_id)
        raise HTTPException(
            status_code=503,
            detail="病历快照机构范围校验服务暂不可用，请稍后重试",
        )
    try:
        with session_factory() as session:
            query = clinical_query(
                session,
                MedicalRecordFrontpage.institute_id,
                MedicalRecordFrontpage.patient_id,
                MedicalRecordFrontpage.visit_id,
            ).filter(MedicalRecordFrontpage.visit_id == visit_id)
            if effective_inst:
                query = query.filter(MedicalRecordFrontpage.institute_id == effective_inst)
            if effective_pat:
                query = query.filter(MedicalRecordFrontpage.patient_id == effective_pat)
            rows = query.distinct().limit(2).all()
            if len(rows) > 1:
                raise HTTPException(
                    status_code=409,
                    detail="就诊号命中多份跨院或重复病历，请提供完整三坐标",
                )
            if not rows and inst_scope is not None:
                any_other = (
                    clinical_query(session, MedicalRecordFrontpage.institute_id)
                    .filter(MedicalRecordFrontpage.visit_id == visit_id)
                    .limit(1)
                    .first()
                )
                if any_other is not None:
                    raise HTTPException(status_code=403, detail="无权访问其他机构病历快照")
    except HTTPException:
        raise
    except Exception:
        logger.exception("校验病历快照机构范围失败: visit_id=%s", visit_id)
        raise HTTPException(
            status_code=503,
            detail="病历快照机构范围校验服务暂不可用，请稍后重试",
        ) from None
    return effective_inst, effective_pat


def _verify_snapshot_result(
    data: dict,
    *,
    effective_inst: Optional[str],
    effective_pat: Optional[str],
) -> dict:
    if not isinstance(data, dict):
        return data
    actual_inst = data.get("institute_id")
    if effective_inst is not None and actual_inst is not None and str(actual_inst) != effective_inst:
        raise HTTPException(status_code=403, detail="无权访问其他机构病历快照")
    actual_pat = data.get("patient_id")
    if effective_pat is not None and actual_pat is not None and str(actual_pat) != effective_pat:
        raise HTTPException(status_code=404, detail="病历患者身份不匹配")
    return data


def _is_restricted_demo_account(current_user: dict | None) -> bool:
    from ..services.qc_workspace.result_role_projection import is_restricted_result_viewer

    return is_restricted_result_viewer(current_user)


def _trim_luxian_home_for_demo(data: Any) -> Any:
    """演示账号质控首页仅展示客户面向已确认结论，清零工程态部分失败、数据不足、技术异常与不适用计数。"""

    if not isinstance(data, dict):
        return data
    clinical_qc = data.get("clinical_qc")
    if not isinstance(clinical_qc, dict):
        return data
    trimmed = dict(data)
    qc = dict(clinical_qc)

    kpis = qc.get("kpis")
    if isinstance(kpis, dict):
        patched_kpis = dict(kpis)
        partial_total = int(patched_kpis.get("qc_partial_failed_total") or 0)
        records_total = patched_kpis.get("records_total")
        if "qc_completed_total" in patched_kpis and partial_total > 0:
            merged = int(patched_kpis.get("qc_completed_total") or 0) + partial_total
            patched_kpis["qc_completed_total"] = (
                min(int(records_total), merged)
                if isinstance(records_total, int) and records_total >= 0
                else merged
            )
        for hidden_kpi in (
            "qc_partial_failed_total",
            "qc_failed_total",
            "records_with_data_gap",
            "canonical_invalid_or_missing_total",
        ):
            if hidden_kpi in patched_kpis:
                patched_kpis[hidden_kpi] = 0
        # 演示视角隐藏工程态执行失败后，将未产出有效结果的病历并入待质控，确保 已完成 + 待质控 == 纳入病历
        if (
            isinstance(records_total, int)
            and records_total >= 0
            and "qc_completed_total" in patched_kpis
            and "qc_pending_total" in patched_kpis
        ):
            completed_val = max(0, int(patched_kpis.get("qc_completed_total") or 0))
            patched_kpis["qc_pending_total"] = max(0, int(records_total) - completed_val)
        qc["kpis"] = patched_kpis

    status_counts = qc.get("canonical_status_counts")
    if isinstance(status_counts, dict):
        nc = status_counts.get("non_compliant")
        qc["canonical_status_counts"] = (
            {"non_compliant": int(nc)} if isinstance(nc, int) and nc > 0 else {}
        )

    seven_counts = qc.get("seven_state_counts")
    if isinstance(seven_counts, dict):
        s02 = seven_counts.get("S02")
        qc["seven_state_counts"] = {"S02": int(s02)} if isinstance(s02, int) and s02 > 0 else {}

    data_health = qc.get("data_health")
    if isinstance(data_health, dict):
        patched_health = dict(data_health)
        for hidden_health in (
            "technical_error_total",
            "source_error_total",
            "canonical_invalid_or_missing_total",
        ):
            if hidden_health in patched_health:
                patched_health[hidden_health] = 0
        qc["data_health"] = patched_health

    for dist_key in ("department_distribution", "physician_distribution", "rule_family_distribution"):
        rows = qc.get(dist_key)
        if not isinstance(rows, list):
            continue
        patched_rows = []
        for item in rows:
            if not isinstance(item, dict):
                patched_rows.append(item)
                continue
            row = dict(item)
            partial_row = int(row.get("partial_failed_record_total") or 0)
            if "completed_record_total" in row and partial_row > 0:
                merged = int(row.get("completed_record_total") or 0) + partial_row
                rec_total = row.get("records_total") or row.get("record_total")
                row["completed_record_total"] = (
                    min(int(rec_total), merged)
                    if isinstance(rec_total, int) and rec_total >= 0
                    else merged
                )
            for hidden_field in (
                "partial_failed_record_total",
                "failed_record_total",
                "data_gap_record_total",
                "data_gap_count",
                "uncertain_record_total",
                "uncertain_count",
                "primary_data_gap_record_total",
                "primary_uncertain_record_total",
                "canonical_invalid_or_missing_total",
            ):
                if hidden_field in row:
                    row[hidden_field] = 0
            patched_rows.append(row)
        qc[dist_key] = patched_rows

    priority_items = qc.get("priority_items")
    if isinstance(priority_items, list):
        scrubbed_priority = []
        for item in priority_items:
            if not isinstance(item, dict):
                continue
            if item.get("priority_kind") != "non_compliant":
                continue
            patched_item = dict(item)
            item_counts = patched_item.get("status_counts")
            if isinstance(item_counts, dict):
                patched_counts = dict(item_counts)
                for hidden_key in (
                    "data_gap",
                    "uncertain",
                    "technical_error",
                    "not_applicable",
                    "not_executed",
                ):
                    if hidden_key in patched_counts:
                        patched_counts[hidden_key] = 0
                patched_item["status_counts"] = patched_counts
            scrubbed_priority.append(patched_item)
        qc["priority_items"] = scrubbed_priority

    trimmed["clinical_qc"] = qc
    return trimmed


def _trim_luxian_period_stats_for_demo(data: Any) -> Any:
    """演示账号统一隐藏部分失败计数，并对齐已完成数与总数，避免通过差值反推隐藏数。"""

    if not isinstance(data, dict):
        return data
    trimmed = dict(data)
    kpis = trimmed.get("kpis")
    if isinstance(kpis, dict):
        patched_kpis = dict(kpis)
        if "qc_record_total" in patched_kpis and "qc_completed_total" in patched_kpis:
            patched_kpis["qc_completed_total"] = int(patched_kpis.get("qc_record_total") or 0)
        if "qc_partial_failed_total" in patched_kpis:
            patched_kpis["qc_partial_failed_total"] = 0
        trimmed["kpis"] = patched_kpis
    dept_dist = trimmed.get("department_distribution")
    if isinstance(dept_dist, list):
        patched_depts = []
        for item in dept_dist:
            if not isinstance(item, dict):
                patched_depts.append(item)
                continue
            row = dict(item)
            if "record_total" in row and "completed_record_total" in row:
                row["completed_record_total"] = int(row.get("record_total") or 0)
            if "partial_failed_record_total" in row:
                row["partial_failed_record_total"] = 0
            patched_depts.append(row)
        trimmed["department_distribution"] = patched_depts
    return trimmed


def _trim_luxian_analytics_for_demo(data: Any) -> Any:
    """演示账号只展示确定问题统计，清零非确定计数与数据健康排障数字。"""

    if not isinstance(data, dict):
        return data
    trimmed = dict(data)
    kpis = trimmed.get("kpis")
    if isinstance(kpis, dict):
        patched_kpis = dict(kpis)
        if "records_with_data_gap" in patched_kpis:
            patched_kpis["records_with_data_gap"] = 0
        if "canonical_invalid_or_missing_total" in patched_kpis:
            patched_kpis["canonical_invalid_or_missing_total"] = 0
        trimmed["kpis"] = patched_kpis
    data_health = trimmed.get("data_health")
    if isinstance(data_health, dict):
        patched_health = dict(data_health)
        if "canonical_invalid_or_missing_total" in patched_health:
            patched_health["canonical_invalid_or_missing_total"] = 0
        trimmed["data_health"] = patched_health
    status_dist = trimmed.get("status_distribution")
    if isinstance(status_dist, list):
        trimmed["status_distribution"] = [
            {**item, "count": 0}
            if isinstance(item, dict) and item.get("status") in _DEMO_HIDDEN_STATUSES
            else item
            for item in status_dist
        ]
    seven_counts = trimmed.get("seven_state_counts")
    if isinstance(seven_counts, dict):
        trimmed["seven_state_counts"] = {
            code: (0 if code in {"S04", "S05", "S06", "S07"} else int(val or 0))
            for code, val in seven_counts.items()
        }
    seven_dist = trimmed.get("seven_state_distribution")
    if isinstance(seven_dist, list):
        trimmed["seven_state_distribution"] = [
            {**item, "count": 0}
            if isinstance(item, dict) and item.get("code") in {"S04", "S05", "S06", "S07"}
            else item
            for item in seven_dist
        ]
    dept_dist = trimmed.get("department_distribution")
    if isinstance(dept_dist, list):
        patched_depts = []
        for item in dept_dist:
            if not isinstance(item, dict):
                continue
            nc_total = int(item.get("non_compliant_record_total") or 0)
            row = {
                **item,
                "data_gap_record_total": 0,
                "uncertain_record_total": 0,
            }
            if "canonical_invalid_or_missing_total" in row:
                row["canonical_invalid_or_missing_total"] = 0
            if "problem_record_total" in row:
                row["problem_record_total"] = nc_total
            if "primary_non_compliant_record_total" in row:
                row["primary_non_compliant_record_total"] = nc_total
            if "primary_data_gap_record_total" in row:
                row["primary_data_gap_record_total"] = 0
            if "primary_uncertain_record_total" in row:
                row["primary_uncertain_record_total"] = 0
            patched_depts.append(row)
        patched_depts.sort(
            key=lambda row: (
                -int(row.get("non_compliant_record_total") or 0),
                str(row.get("department") or ""),
            )
        )
        trimmed["department_distribution"] = patched_depts
    phys_dist = trimmed.get("physician_distribution")
    if isinstance(phys_dist, list):
        patched_phys = []
        for item in phys_dist:
            if not isinstance(item, dict):
                continue
            nc_total = int(item.get("non_compliant_record_total") or 0)
            row = {
                **item,
                "data_gap_record_total": 0,
                "uncertain_record_total": 0,
            }
            if "problem_record_total" in row:
                row["problem_record_total"] = nc_total
            if "primary_non_compliant_record_total" in row:
                row["primary_non_compliant_record_total"] = nc_total
            if "primary_data_gap_record_total" in row:
                row["primary_data_gap_record_total"] = 0
            if "primary_uncertain_record_total" in row:
                row["primary_uncertain_record_total"] = 0
            patched_phys.append(row)
        patched_phys.sort(
            key=lambda row: (
                -int(row.get("non_compliant_record_total") or 0),
                str(row.get("physician") or ""),
            )
        )
        trimmed["physician_distribution"] = patched_phys
    rule_dist = trimmed.get("rule_distribution")
    if isinstance(rule_dist, list):
        patched_rules = []
        for item in rule_dist:
            if not isinstance(item, dict):
                continue
            nc_count = int(item.get("non_compliant_count") or 0)
            if nc_count <= 0:
                continue
            patched_item = {
                **item,
                "data_gap_count": 0,
                "uncertain_count": 0,
            }
            if (
                "distinct_record_count" in item
                or "non_compliant_record_count" in item
                or "data_gap_record_count" in item
                or "uncertain_record_count" in item
            ):
                nc_record_count = int(
                    item.get("non_compliant_record_count")
                    if item.get("non_compliant_record_count") is not None
                    else item.get("distinct_record_count") or 0
                )
                patched_item["distinct_record_count"] = nc_record_count
                patched_item["non_compliant_record_count"] = nc_record_count
                patched_item["data_gap_record_count"] = 0
                patched_item["uncertain_record_count"] = 0
            patched_rules.append(patched_item)
        patched_rules.sort(
            key=lambda row: (
                -int(row.get("non_compliant_count") or 0),
                str(row.get("rule_id") or ""),
            )
        )
        trimmed["rule_distribution"] = patched_rules
    return trimmed


def _trim_result_analysis_rule_for_demo(rule: Any) -> Any:
    if not isinstance(rule, dict):
        return rule
    nc_count = int(rule.get("non_compliant_count") or 0)
    patched = {
        **rule,
        "data_gap_count": 0,
        "uncertain_count": 0,
    }
    if "issue_count" in patched:
        patched["issue_count"] = nc_count
    dept_dist = patched.get("department_distribution")
    if isinstance(dept_dist, list):
        patched["department_distribution"] = [
            {**row, "data_gap_count": 0, "uncertain_count": 0}
            if isinstance(row, dict)
            else row
            for row in dept_dist
        ]
    return patched


def _trim_result_analysis_for_demo(data: Any, *, requested_status: Optional[str] = None) -> Any:
    if not isinstance(data, dict):
        return data
    trimmed = dict(data)
    hide_requested_status = requested_status in _DEMO_HIDDEN_STATUSES
    kpis = trimmed.get("kpis")
    if isinstance(kpis, dict):
        patched_kpis = dict(kpis)
        if "unavailable_result_total" in patched_kpis:
            patched_kpis["unavailable_result_total"] = 0
        trimmed["kpis"] = patched_kpis
    status_dist = trimmed.get("status_distribution")
    if isinstance(status_dist, list):
        trimmed["status_distribution"] = [
            {**item, "count": 0}
            if isinstance(item, dict) and item.get("status") in _DEMO_HIDDEN_STATUSES
            else item
            for item in status_dist
        ]
    seven_counts = trimmed.get("seven_state_counts")
    if isinstance(seven_counts, dict):
        trimmed["seven_state_counts"] = {
            code: (0 if code in {"S04", "S05", "S06", "S07"} else int(val or 0))
            for code, val in seven_counts.items()
        }
    seven_dist = trimmed.get("seven_state_distribution")
    if isinstance(seven_dist, list):
        trimmed["seven_state_distribution"] = [
            {**item, "count": 0}
            if isinstance(item, dict) and item.get("code") in {"S04", "S05", "S06", "S07"}
            else item
            for item in seven_dist
        ]
    rule_dist = trimmed.get("rule_distribution")
    if isinstance(rule_dist, list):
        if hide_requested_status:
            trimmed["rule_distribution"] = []
        else:
            trimmed["rule_distribution"] = [
                _trim_result_analysis_rule_for_demo(item)
                for item in rule_dist
                if isinstance(item, dict)
            ]
    if isinstance(trimmed.get("selected_rule"), dict):
        trimmed["selected_rule"] = _trim_result_analysis_rule_for_demo(trimmed["selected_rule"])
    phys_dist = trimmed.get("physician_distribution")
    if isinstance(phys_dist, list):
        if hide_requested_status:
            trimmed["physician_distribution"] = []
        else:
            trimmed["physician_distribution"] = [
                {**item, "data_gap_count": 0, "uncertain_count": 0}
                if isinstance(item, dict)
                else item
                for item in phys_dist
            ]
    record_page = trimmed.get("record_page")
    if isinstance(record_page, dict) and isinstance(record_page.get("items"), list):
        if hide_requested_status:
            trimmed["record_page"] = {
                **record_page,
                "items": [],
                **({"total": 0} if "total" in record_page else {}),
            }
        else:
            raw_items = record_page["items"]
            kept_items = [
                item
                for item in raw_items
                if not (isinstance(item, dict) and item.get("status") in _DEMO_HIDDEN_RECORD_STATUSES)
            ]
            if len(kept_items) != len(raw_items):
                removed = len(raw_items) - len(kept_items)
                patched_page = {**record_page, "items": kept_items}
                if isinstance(record_page.get("total"), int):
                    patched_page["total"] = max(0, record_page["total"] - removed)
                trimmed["record_page"] = patched_page
    return trimmed


def _raise_workstation_http_error(exc: Exception) -> None:
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, HTTPException):
        raise exc
    logger.exception("工作台聚合接口异常: %s", exc)
    raise HTTPException(status_code=500, detail="工作台聚合失败，请稍后重试")


@router.get("/home")
async def get_workstation_home(
    request: Request,
    date: Optional[str] = Query(None, description="统计日期 YYYY-MM-DD"),
    department: Optional[str] = Query(None, description="科室筛选"),
    severity: Optional[str] = Query(None, description="严重度筛选"),
    workflow_type: Optional[str] = Query(None, description="workflow 类型筛选"),
    keyword: Optional[str] = Query(None, description="患者姓名/病案号/住院号/visit 搜索"),
    hotspot_limit: int = Query(50, ge=1, le=200),
    todo_limit: int = Query(12, ge=1, le=100),
    current_user: dict = Depends(require_roles(*_WORKSTATION_HOME_ROLES)),
):
    try:
        effective_scope = _effective_case_scope(request, current_user)
        inst_scope = (
            getattr(effective_scope, "institute_id", None)
            if effective_scope is not None
            else None
        )
        kwargs = dict(
            target_date=date,
            department=department,
            severity=severity,
            workflow_type=workflow_type,
            keyword=keyword,
            recipient_id=_current_user_id(current_user),
            hotspot_limit=hotspot_limit,
            todo_limit=todo_limit,
        )
        scope_kwargs = (
            _accepted_scope_kwargs(
                default_workstation_aggregation_service.get_home,
                case_scope=effective_scope,
                institute_id=inst_scope,
            )
            if effective_scope is not None
            else {}
        )
        if scope_kwargs:
            try:
                data = await run_in_threadpool(
                    default_workstation_aggregation_service.get_home,
                    **kwargs,
                    **scope_kwargs,
                )
            except TypeError as exc:
                if not _is_unexpected_kwarg_type_error(exc, ("institute_id", "case_scope")):
                    raise
                data = await run_in_threadpool(
                    default_workstation_aggregation_service.get_home,
                    **kwargs,
                )
        else:
            data = await run_in_threadpool(
                default_workstation_aggregation_service.get_home,
                **kwargs,
            )
        data = _filter_home_payload(data, inst_scope, case_scope=effective_scope)
        if _is_restricted_demo_account(current_user):
            data = _trim_luxian_home_for_demo(data)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/qc-home")
async def get_luxian_0609_home(
    request: Request,
    department: Optional[str] = Query(None, description="科室筛选"),
    keyword: Optional[str] = Query(None, description="患者姓名/病案号/住院号/visit 搜索"),
    priority_limit: int = Query(20, ge=0, le=200),
    current_user: dict = Depends(require_roles(*_WORKSTATION_HOME_ROLES)),
):
    """当前全病历质控首页的轻量读取入口。"""

    try:
        effective_scope = _effective_case_scope(request, current_user)
        inst_scope = (
            getattr(effective_scope, "institute_id", None)
            if effective_scope is not None
            else None
        )
        kwargs = {
            "department": department,
            "keyword": keyword,
            "priority_limit": priority_limit,
        }
        if effective_scope is not None:
            kwargs["case_scope"] = effective_scope
        data = await run_in_threadpool(
            default_workstation_aggregation_service.get_luxian_0609_home,
            **kwargs,
        )
        data = _filter_home_payload(data, inst_scope, case_scope=effective_scope)
        if _is_restricted_demo_account(current_user):
            data = _trim_luxian_home_for_demo(data)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/qc-home/period-stats")
async def get_luxian_0609_home_period_stats(
    request: Request,
    period: Literal["today", "last_7d"] = Query("last_7d", description="统计窗口：today（今日）/ last_7d（近7天）"),
    department: Optional[str] = Query(None, description="科室筛选"),
    current_user: dict = Depends(require_roles(*_WORKSTATION_ANALYTICS_ROLES)),
):
    """管理员质控首页「今日 / 近7天」周期统计（按质控完成时间，复用首页权威摘要口径）。"""

    try:
        inst_scope = resolve_non_global_institute_scope(current_user)
        kwargs: dict[str, Any] = {
            "period": period,
            "department": department,
        }
        if inst_scope is not None:
            from ..services.ordinary_case_owner import ordinary_scope_for_actor

            ordinary_scope = await run_in_threadpool(
                ordinary_scope_for_actor, current_user, inst_scope
            )
            scope_kwargs: dict[str, Any] = {"institute_id": inst_scope}
            try:
                params = inspect.signature(
                    default_workstation_aggregation_service.get_luxian_0609_home_period_stats
                ).parameters
            except (TypeError, ValueError):
                params = {}
            if ordinary_scope is not None and "case_scope" in params:
                scope_kwargs = {"case_scope": ordinary_scope}
                if "institute_id" in params:
                    scope_kwargs["institute_id"] = inst_scope
            elif "case_scope" in params and "institute_id" not in params:
                scope_kwargs = {"case_scope": InstituteCaseScope(inst_scope)}
            try:
                data = await run_in_threadpool(
                    default_workstation_aggregation_service.get_luxian_0609_home_period_stats,
                    **kwargs,
                    **scope_kwargs,
                )
            except TypeError as exc:
                if not _is_unexpected_kwarg_type_error(exc, ("institute_id", "case_scope")):
                    raise
                if await run_in_threadpool(_has_other_institute_records, inst_scope):
                    raise HTTPException(
                        status_code=403,
                        detail="多院区环境下当前统计接口未开启分院隔离，无权跨院读取",
                    )
                data = await run_in_threadpool(
                    default_workstation_aggregation_service.get_luxian_0609_home_period_stats,
                    **kwargs,
                )
        else:
            data = await run_in_threadpool(
                default_workstation_aggregation_service.get_luxian_0609_home_period_stats,
                **kwargs,
            )
        if _is_restricted_demo_account(current_user):
            data = _trim_luxian_period_stats_for_demo(data)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/analytics/luxian-0609")
async def get_luxian_0609_analytics(
    request: Request,
    completed_from: Optional[datetime] = Query(None, description="质控完成时间起点（闭区间）"),
    completed_to: Optional[datetime] = Query(None, description="质控完成时间终点（闭区间）"),
    department: Optional[str] = Query(None, description="科室筛选"),
    job_id: Optional[UUID] = Query(None, description="已完成根任务 ID"),
    current_user: dict = Depends(require_roles(*_WORKSTATION_ANALYTICS_ROLES)),
):
    """全院临时范围内的泸县 Canonical 终末质控统计。"""

    try:
        inst_scope = resolve_non_global_institute_scope(current_user)
        kwargs = dict(
            completed_from=completed_from,
            completed_to=completed_to,
            department=department,
            job_id=str(job_id) if job_id else None,
        )
        is_demo = _is_restricted_demo_account(current_user)
        analytics_method = getattr(
            default_workstation_aggregation_service, "get_luxian_0609_analytics", None
        )
        is_default_analytics = (
            default_workstation_aggregation_service is _DEFAULT_AGGREGATION_SERVICE
            and _DEFAULT_LUXIAN_ANALYTICS_FUNC is not None
            and getattr(analytics_method, "__func__", None) is _DEFAULT_LUXIAN_ANALYTICS_FUNC
        )

        def _compute_analytics() -> dict[str, Any]:
            if inst_scope is not None:
                from ..services.ordinary_case_owner import ordinary_scope_for_actor

                ordinary_scope = ordinary_scope_for_actor(current_user, inst_scope)
                scope_kwargs: dict[str, Any] = {"institute_id": inst_scope}
                try:
                    params = inspect.signature(
                        default_workstation_aggregation_service.get_luxian_0609_analytics
                    ).parameters
                except (TypeError, ValueError):
                    params = {}
                if ordinary_scope is not None and "case_scope" in params:
                    scope_kwargs = {"case_scope": ordinary_scope}
                    if "institute_id" in params:
                        scope_kwargs["institute_id"] = inst_scope
                elif "case_scope" in params and "institute_id" not in params:
                    scope_kwargs = {"case_scope": InstituteCaseScope(inst_scope)}
                try:
                    raw = default_workstation_aggregation_service.get_luxian_0609_analytics(
                        **kwargs,
                        **scope_kwargs,
                    )
                except TypeError as exc:
                    if not _is_unexpected_kwarg_type_error(exc, ("institute_id", "case_scope")):
                        raise
                    if _has_other_institute_records(inst_scope):
                        raise HTTPException(
                            status_code=403,
                            detail="多院区环境下当前统计接口未开启分院隔离，无权跨院读取",
                        )
                    raw = default_workstation_aggregation_service.get_luxian_0609_analytics(
                        **kwargs,
                    )
            else:
                raw = default_workstation_aggregation_service.get_luxian_0609_analytics(
                    **kwargs,
                )
            return _trim_luxian_analytics_for_demo(raw) if is_demo else raw

        if is_default_analytics:
            from ..services.ordinary_case_owner import ordinary_scope_for_actor
            from ..services.workstation.qc_home_snapshot_store import (
                read_or_compute_analytics_snapshot,
            )

            snap_case_scope = (
                await run_in_threadpool(ordinary_scope_for_actor, current_user, inst_scope)
                if inst_scope is not None
                else None
            )
            data = await run_in_threadpool(
                read_or_compute_analytics_snapshot,
                view_kind="luxian_0609_analytics",
                department=department,
                institute_id=inst_scope,
                case_scope=snap_case_scope,
                filter_params={
                    "completed_from": completed_from.isoformat() if completed_from else None,
                    "completed_to": completed_to.isoformat() if completed_to else None,
                    "department": department or "",
                    "job_id": str(job_id) if job_id else "",
                    "is_demo": is_demo,
                },
                compute_fn=_compute_analytics,
            )
            return success_response(data=data, trace_id=get_trace_id(request))

        data = await run_in_threadpool(_compute_analytics)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/qc-result-analysis/luxian-0609")
async def get_luxian_0609_result_analysis(
    request: Request,
    care_phase: Literal["inpatient", "discharged"] = Query(..., description="病历范围：在院/已出院"),
    department: Optional[str] = Query(None, description="科室筛选"),
    doctor: Optional[str] = Query(None, description="主管医师筛选"),
    rule_id: Optional[str] = Query(None, description="LX0609 质控点编码"),
    result_status: Optional[
        Literal[
            "non_compliant",
            "data_gap",
            "uncertain",
            "compliant",
            "not_applicable",
            "not_executed",
        ]
    ] = Query(None, description="客户可见的质控结果状态"),
    completed_from: Optional[datetime] = Query(None, description="质控完成时间起点（闭区间）"),
    completed_to: Optional[datetime] = Query(None, description="质控完成时间终点（闭区间）"),
    page: int = Query(1, ge=1, description="病历下钻页码"),
    page_size: int = Query(20, ge=1, le=100, description="病历下钻每页条数"),
    current_user: dict = Depends(require_roles(*_WORKSTATION_ANALYTICS_ROLES)),
):
    """读取当前范围中每份病历最新 Canonical 结果的规则下钻统计。"""

    try:
        inst_scope = resolve_non_global_institute_scope(current_user)
        kwargs = dict(
            care_phase=care_phase,
            department=department,
            doctor=doctor,
            rule_id=rule_id,
            result_status=result_status,
            completed_from=completed_from,
            completed_to=completed_to,
            page=page,
            page_size=page_size,
        )
        if inst_scope is not None:
            scope_kwargs: dict[str, Any] = {"institute_id": inst_scope}
            try:
                params = inspect.signature(
                    default_luxian_0609_result_analysis_service.get_analysis
                ).parameters
            except (TypeError, ValueError):
                params = {}
            if "case_scope" in params and "institute_id" not in params:
                scope_kwargs = {"case_scope": InstituteCaseScope(inst_scope)}
            try:
                data = await run_in_threadpool(
                    default_luxian_0609_result_analysis_service.get_analysis,
                    **kwargs,
                    **scope_kwargs,
                )
            except TypeError as exc:
                if not _is_unexpected_kwarg_type_error(exc, ("institute_id", "case_scope")):
                    raise
                if await run_in_threadpool(_has_other_institute_records, inst_scope):
                    raise HTTPException(
                        status_code=403,
                        detail="多院区环境下当前统计下钻接口未开启分院隔离，无权跨院读取",
                    )
                data = await run_in_threadpool(
                    default_luxian_0609_result_analysis_service.get_analysis,
                    **kwargs,
                )
                if isinstance(data, dict) and isinstance(data.get("record_page"), dict):
                    rp = data["record_page"]
                    if isinstance(rp.get("items"), list):
                        filtered_rp_items = _filter_items_by_institute(rp["items"], inst_scope)
                        data = {
                            **data,
                            "record_page": {
                                **rp,
                                "items": filtered_rp_items,
                                **({"total": len(filtered_rp_items)} if "total" in rp else {}),
                            },
                        }
        else:
            data = await run_in_threadpool(
                default_luxian_0609_result_analysis_service.get_analysis,
                **kwargs,
            )
        if _is_restricted_demo_account(current_user):
            data = _trim_result_analysis_for_demo(data, requested_status=result_status)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/home/hotspots")
async def get_workstation_home_hotspots(
    request: Request,
    date: Optional[str] = Query(None, description="统计日期 YYYY-MM-DD"),
    department: Optional[str] = Query(None, description="科室筛选"),
    severity: Optional[str] = Query(None, description="严重度筛选"),
    workflow_type: Optional[str] = Query(None, description="workflow 类型筛选"),
    keyword: Optional[str] = Query(None, description="患者姓名/病案号/住院号/visit 搜索"),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_roles(*_WORKSTATION_HOME_ROLES)),
):
    try:
        inst_scope = resolve_non_global_institute_scope(current_user)
        data = default_workstation_aggregation_service.get_home_hotspots(
            target_date=date,
            department=department,
            severity=severity,
            workflow_type=workflow_type,
            keyword=keyword,
            recipient_id=_current_user_id(current_user),
            limit=limit,
        )
        data = _filter_home_payload(data, inst_scope)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/home/todos")
async def get_workstation_home_todos(
    request: Request,
    department: Optional[str] = Query(None, description="科室筛选"),
    workflow_type: Optional[str] = Query(None, description="workflow 类型筛选"),
    keyword: Optional[str] = Query(None, description="患者姓名/病案号/住院号/visit 搜索"),
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(require_roles(*_WORKSTATION_HOME_ROLES)),
):
    try:
        inst_scope = resolve_non_global_institute_scope(current_user)
        data = default_workstation_aggregation_service.get_home_todos(
            department=department,
            workflow_type=workflow_type,
            keyword=keyword,
            recipient_id=_current_user_id(current_user),
            limit=limit,
        )
        data = _filter_home_payload(data, inst_scope)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/frontpage-qc/worklist")
async def get_frontpage_worklist(
    request: Request,
    department: Optional[str] = Query(None, description="科室筛选"),
    keyword: Optional[str] = Query(None, description="患者姓名/病案号/住院号/visit 搜索"),
    queue_status: Optional[str] = Query(None, description="队列状态筛选"),
    page: int = page_param(description="页码"),
    page_size: int = page_size_param(default=50, max_value=HEAVY_MAX_PAGE_SIZE, description="每页条数"),
    sort_by: Optional[str] = Query(None, description="排序字段"),
    sort_order: Optional[str] = Query(None, description="排序方向 asc/desc"),
    current_user: dict = Depends(require_roles(*_WORKSTATION_WORKLIST_ROLES)),
):
    try:
        inst_scope = resolve_non_global_institute_scope(current_user)
        data = default_workstation_aggregation_service.get_frontpage_worklist(
            department=department,
            keyword=keyword,
            queue_status=queue_status,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
            recipient_id=_current_user_id(current_user),
        )
        data = _filter_worklist_payload(data, inst_scope)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/coding-qc/worklist")
async def get_coding_worklist(
    request: Request,
    department: Optional[str] = Query(None, description="科室筛选"),
    keyword: Optional[str] = Query(None, description="患者姓名/病案号/住院号/visit 搜索"),
    queue_status: Optional[str] = Query(None, description="队列状态筛选"),
    page: int = page_param(description="页码"),
    page_size: int = page_size_param(default=50, max_value=HEAVY_MAX_PAGE_SIZE, description="每页条数"),
    sort_by: Optional[str] = Query(None, description="排序字段"),
    sort_order: Optional[str] = Query(None, description="排序方向 asc/desc"),
    current_user: dict = Depends(require_roles(*_WORKSTATION_WORKLIST_ROLES)),
):
    try:
        inst_scope = resolve_non_global_institute_scope(current_user)
        data = default_workstation_aggregation_service.get_coding_worklist(
            department=department,
            keyword=keyword,
            queue_status=queue_status,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
            recipient_id=_current_user_id(current_user),
        )
        data = _filter_worklist_payload(data, inst_scope)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/settlement-qc/worklist")
async def get_settlement_worklist(
    request: Request,
    department: Optional[str] = Query(None, description="科室筛选"),
    keyword: Optional[str] = Query(None, description="患者姓名/病案号/住院号/visit 搜索"),
    queue_status: Optional[str] = Query(None, description="队列状态筛选"),
    page: int = page_param(description="页码"),
    page_size: int = page_size_param(default=50, max_value=HEAVY_MAX_PAGE_SIZE, description="每页条数"),
    sort_by: Optional[str] = Query(None, description="排序字段"),
    sort_order: Optional[str] = Query(None, description="排序方向 asc/desc"),
    current_user: dict = Depends(require_roles(*_WORKSTATION_WORKLIST_ROLES)),
):
    try:
        inst_scope = resolve_non_global_institute_scope(current_user)
        data = default_workstation_aggregation_service.get_settlement_worklist(
            department=department,
            keyword=keyword,
            queue_status=queue_status,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
            recipient_id=_current_user_id(current_user),
        )
        data = _filter_worklist_payload(data, inst_scope)
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/frontpage-qc/{visit_id}/snapshot")
async def get_frontpage_snapshot(
    request: Request,
    visit_id: str,
    institute_id: Optional[str] = Query(None, description="机构标识"),
    patient_id: Optional[str] = Query(None, description="患者标识"),
    current_user: dict = Depends(require_roles(*_WORKSTATION_WORKLIST_ROLES)),
):
    try:
        effective_inst, effective_pat = _validate_snapshot_scope(
            visit_id=visit_id,
            institute_id=institute_id,
            patient_id=patient_id,
            current_user=current_user,
        )
        data = default_workstation_aggregation_service.get_frontpage_snapshot(
            visit_id,
            recipient_id=_current_user_id(current_user),
        )
        data = _verify_snapshot_result(
            data, effective_inst=effective_inst, effective_pat=effective_pat
        )
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/coding-qc/{visit_id}/snapshot")
async def get_coding_snapshot(
    request: Request,
    visit_id: str,
    institute_id: Optional[str] = Query(None, description="机构标识"),
    patient_id: Optional[str] = Query(None, description="患者标识"),
    current_user: dict = Depends(require_roles(*_WORKSTATION_WORKLIST_ROLES)),
):
    try:
        effective_inst, effective_pat = _validate_snapshot_scope(
            visit_id=visit_id,
            institute_id=institute_id,
            patient_id=patient_id,
            current_user=current_user,
        )
        data = default_workstation_aggregation_service.get_coding_snapshot(
            visit_id,
            recipient_id=_current_user_id(current_user),
        )
        data = _verify_snapshot_result(
            data, effective_inst=effective_inst, effective_pat=effective_pat
        )
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)


@router.get("/settlement-qc/{visit_id}/snapshot")
async def get_settlement_snapshot(
    request: Request,
    visit_id: str,
    institute_id: Optional[str] = Query(None, description="机构标识"),
    patient_id: Optional[str] = Query(None, description="患者标识"),
    current_user: dict = Depends(require_roles(*_WORKSTATION_WORKLIST_ROLES)),
):
    try:
        effective_inst, effective_pat = _validate_snapshot_scope(
            visit_id=visit_id,
            institute_id=institute_id,
            patient_id=patient_id,
            current_user=current_user,
        )
        data = default_workstation_aggregation_service.get_settlement_snapshot(
            visit_id,
            recipient_id=_current_user_id(current_user),
        )
        data = _verify_snapshot_result(
            data, effective_inst=effective_inst, effective_pat=effective_pat
        )
        return success_response(data=data, trace_id=get_trace_id(request))
    except Exception as exc:
        _raise_workstation_http_error(exc)
