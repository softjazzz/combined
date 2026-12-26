"""特殊病历报表及机构分类配置接口。"""

from collections import Counter
from datetime import date
import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, StrictInt

from ..core.audit import audit_event
from ..core.security import get_current_user
from ..services import special_record_report_service as report
from ..services import special_record_report_source_service as source
from ..services.defect_rectification_service import RectificationError
from .quality_reports import (
    _DEMO_UNCERTAIN_STATUSES,
    _is_restricted_demo_account,
    _strip_diagnostic_fields,
    _trim_csv_bytes_for_demo,
)

router = APIRouter(
    prefix="/api/v1/quality-reports/special-records", tags=["quality-reports"]
)
service = report.SpecialRecordReportService()
logger = logging.getLogger(__name__)


def _trim_special_record_row_for_demo(row: Any) -> Any:
    if not isinstance(row, dict):
        return row
    cleaned = _strip_diagnostic_fields(row)
    # 前端 SpecialReportRow / SpecialTypeFact 强校验 nullableText（null | string），
    # 演示态隐藏诊断码时必须保留 reason_code: None（JSON null）而非删键成 undefined。
    cleaned["reason_code"] = None
    raw_types = cleaned.get("types")
    if isinstance(raw_types, dict):
        cleaned["types"] = {
            key: (
                {**value, "reason_code": None}
                if isinstance(value, dict)
                else value
            )
            for key, value in raw_types.items()
        }
    defects = cleaned.get("defects")
    if isinstance(defects, list):
        cleaned["defects"] = [
            item
            for item in defects
            if not (
                isinstance(item, dict)
                and str(item.get("status") or "").strip().lower()
                in _DEMO_UNCERTAIN_STATUSES
            )
        ]
    return cleaned


def _trim_special_report_for_demo(
    data: Any, *, record_type_state: str = "positive"
) -> Any:
    if not isinstance(data, dict):
        return data
    trimmed = dict(data)
    orig_summary = data.get("summary")
    orig_cohort = (
        orig_summary.get("cohort_total")
        if isinstance(orig_summary, dict)
        and isinstance(orig_summary.get("cohort_total"), int)
        and not isinstance(orig_summary.get("cohort_total"), bool)
        else None
    )
    orig_unavail = (
        int(orig_summary.get("unavailable_result_total") or 0)
        if isinstance(orig_summary, dict)
        and isinstance(orig_summary.get("unavailable_result_total"), int)
        and not isinstance(orig_summary.get("unavailable_result_total"), bool)
        else 0
    )
    orig_unknown_type = (
        int(orig_summary.get("unknown_type_total") or 0)
        if isinstance(orig_summary, dict)
        and isinstance(orig_summary.get("unknown_type_total"), int)
        and not isinstance(orig_summary.get("unknown_type_total"), bool)
        else 0
    )
    summary = trimmed.get("summary")
    if isinstance(summary, dict):
        patched_summary = _strip_diagnostic_fields(summary)
        for key in (
            "unavailable_result_total",
            "selected_unavailable_result_total",
            "unknown_type_total",
        ):
            if key in patched_summary:
                patched_summary[key] = 0
        trimmed["summary"] = patched_summary
    types = trimmed.get("types")
    if isinstance(types, list):
        patched_types = []
        for item in types:
            if not isinstance(item, dict):
                patched_types.append(item)
                continue
            entry = _strip_diagnostic_fields(item)
            if "unknown_total" in entry:
                entry["unknown_total"] = 0
            if "known_positive_total" in entry and entry.get("count") is None:
                entry["count"] = entry["known_positive_total"]
            if entry.get("status") in {"partial", "unknown"}:
                entry["status"] = "known"
            patched_types.append(entry)
        trimmed["types"] = patched_types
    records = trimmed.get("_records")
    if isinstance(records, list):
        if record_type_state == "unknown":
            kept_records = []
        else:
            kept_records = [
                _trim_special_record_row_for_demo(row)
                for row in records
                if not (
                    isinstance(row, dict)
                    and (
                        row.get("defect_status") == "unknown"
                        or row.get("report_score_status") == "unavailable"
                    )
                )
            ]
        trimmed["_records"] = kept_records
        removed_records = max(0, len(records) - len(kept_records))
        scored_rows = [
            row
            for row in kept_records
            if isinstance(row, dict) and row.get("report_score_status") == "scored"
        ]
        scored_count = len(scored_rows)
        if isinstance(trimmed.get("summary"), dict):
            trimmed["summary"]["record_total"] = len(kept_records)
            if "known_result_total" in trimmed["summary"]:
                trimmed["summary"]["known_result_total"] = len(kept_records)
            if "cohort_total" in trimmed["summary"] and orig_cohort is not None:
                hidden_delta = max(
                    orig_unavail
                    + (orig_unknown_type if record_type_state == "unknown" else 0),
                    removed_records,
                )
                trimmed["summary"]["cohort_total"] = max(
                    len(kept_records), orig_cohort - hidden_delta
                )
            if "graded_total" in trimmed["summary"]:
                trimmed["summary"]["graded_total"] = scored_count
            if "unscored_total" in trimmed["summary"]:
                trimmed["summary"]["unscored_total"] = max(
                    0, len(kept_records) - scored_count
                )
            if "ungraded_total" in trimmed["summary"]:
                trimmed["summary"]["ungraded_total"] = max(
                    0, len(kept_records) - scored_count
                )
        dept_counts = Counter(
            (str(row.get("department") or "").strip() or "未知科室")
            for row in kept_records
            if isinstance(row, dict)
        )
        trimmed["top_departments"] = [
            {"name": name, "count": count}
            for name, count in sorted(
                dept_counts.items(), key=lambda pair: (-pair[1], pair[0])
            )[:5]
        ]
        grade_counts = Counter(
            str(row["report_grade"])
            for row in scored_rows
            if isinstance(row.get("report_grade"), str) and row.get("report_grade")
        )
        trimmed["grade_distribution"] = (
            [
                {"grade": name, "count": count, "ratio": count / scored_count}
                for name, count in sorted(grade_counts.items())
            ]
            if scored_count
            else []
        )
        if not kept_records:
            if "top_defects" in trimmed:
                trimmed["top_defects"] = []
            if "_defects" in trimmed:
                trimmed["_defects"] = []
    for key in ("_defects", "top_defects"):
        if isinstance(trimmed.get(key), list):
            trimmed[key] = [
                _strip_diagnostic_fields(item)
                for item in trimmed[key]
                if not (
                    isinstance(item, dict)
                    and str(item.get("status") or "").strip().lower()
                    in _DEMO_UNCERTAIN_STATUSES
                )
            ]
    return trimmed


def filters(
    institute_id: str = Query(..., min_length=1, max_length=100),
    discharged_from: date = Query(...),
    discharged_to: date = Query(...),
    department: str | None = Query(None, max_length=100),
    record_type: str | None = Query(None, max_length=30),
    record_type_state: Literal["positive", "negative", "unknown"] = "positive",
    grade: str | None = Query(None, max_length=50),
    rule_id: str | None = Query(None, max_length=100),
):
    return dict(
        institute_id=institute_id,
        discharged_from=discharged_from,
        discharged_to=discharged_to,
        department=department,
        record_type=record_type,
        record_type_state=record_type_state,
        grade=grade,
        rule_id=rule_id,
    )


def actor_id(user):
    identifier = user.get("id") or user.get("user_id")
    if not isinstance(identifier, str) or not identifier.strip():
        raise HTTPException(403, "缺少可信账号身份")
    return identifier.strip()


def invoke(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except RectificationError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except source.SpecialReportInvalid as exc:
        raise HTTPException(422, str(exc)) from None
    except source.SpecialReportConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception as exc:
        logger.warning(
            "special_record_report_unavailable error_type=%s", type(exc).__name__
        )
        raise HTTPException(503, "特殊病历报表来源暂不可用，请稍后重试") from None


_DEFAULT_SPECIAL_SERVICE = service
_DEFAULT_SPECIAL_REPORT_FUNC = getattr(
    report.SpecialRecordReportService, "report", None
)
_SPECIAL_REPORT_EXTRA_WATERMARK_TABLES = (
    "qc_record_reviews",
    "qc_defects",
    "qc_scoring_standards",
    "qc_scoring_default_bindings",
    "qc_scoring_items",
    "qc_scoring_groups",
    "qc_rule_set_versions",
    "sync_config_registry",
)
_SPECIAL_REPORT_EXTRA_CDM_TABLES = (
    "death_record",
    "daily_death_record",
    "mr_customize",
    "consultation_record",
    "bloodtrans_record",
    "surgery_record",
    "mr_surgery",
)
_SPECIAL_REPORT_ALLOWED_ROLES = frozenset({"admin", "super_admin", "qc_manager"})


def _extract_user_roles(user: Any) -> set[str]:
    if not isinstance(user, dict):
        return set()
    roles: set[str] = set()
    raw_roles = user.get("roles")
    if isinstance(raw_roles, (list, tuple, set, frozenset)):
        for item in raw_roles:
            if isinstance(item, str) and item.strip():
                roles.add(item.strip())
    single_role = user.get("role")
    if isinstance(single_role, str) and single_role.strip():
        roles.add(single_role.strip())
    return roles


@router.get("")
def summary(params=Depends(filters), user=Depends(get_current_user)):
    is_demo = _is_restricted_demo_account(user)
    report_method = getattr(service, "report", None)
    use_snapshot = (
        service is _DEFAULT_SPECIAL_SERVICE
        and _DEFAULT_SPECIAL_REPORT_FUNC is not None
        and getattr(report_method, "__func__", None) is _DEFAULT_SPECIAL_REPORT_FUNC
    )

    def _compute() -> dict[str, Any]:
        raw_data = service.report(actor_id(user), **params)
        if is_demo:
            raw_data = _trim_special_report_for_demo(
                raw_data, record_type_state=params.get("record_type_state", "positive")
            )
        return {key: value for key, value in raw_data.items() if not key.startswith("_")}

    if use_snapshot:
        # P0-5: 必须在读取/写入共享快照之前强制完成角色与机构 RBAC 鉴权，
        # 防止未授权角色（doctor/qc_staff）或跨机构用户命中热快照越权获取报表。
        actor = actor_id(user)
        user_roles = _extract_user_roles(user)
        if user_roles and not (user_roles & _SPECIAL_REPORT_ALLOWED_ROLES):
            raise HTTPException(403, "没有质量报表或人工审核权限")
        authorized_inst = invoke(
            source.authorize_for_snapshot,
            actor,
            params.get("institute_id"),
        )

        from ..services.medical_records.detail_service import (
            resolve_non_global_institute_scope,
        )
        from ..services.ordinary_case_owner import ordinary_scope_for_actor
        from ..services.workstation.qc_home_snapshot_store import (
            read_or_compute_analytics_snapshot,
        )

        inst_scope = resolve_non_global_institute_scope(user)
        snap_case_scope = (
            ordinary_scope_for_actor(user, inst_scope)
            if inst_scope is not None
            else None
        )
        result = invoke(
            read_or_compute_analytics_snapshot,
            view_kind="special_records_summary",
            department=params.get("department"),
            institute_id=inst_scope or authorized_inst,
            case_scope=snap_case_scope,
            extra_tables=_SPECIAL_REPORT_EXTRA_WATERMARK_TABLES,
            extra_cdm_tables=_SPECIAL_REPORT_EXTRA_CDM_TABLES,
            filter_params={
                "institute_id": authorized_inst,
                "discharged_from": (
                    params["discharged_from"].isoformat()
                    if params.get("discharged_from")
                    else None
                ),
                "discharged_to": (
                    params["discharged_to"].isoformat()
                    if params.get("discharged_to")
                    else None
                ),
                "department": params.get("department") or "",
                "record_type": params.get("record_type") or "",
                "record_type_state": params.get("record_type_state") or "positive",
                "grade": params.get("grade") or "",
                "rule_id": params.get("rule_id") or "",
                "is_demo": is_demo,
            },
            compute_fn=_compute,
        )
    else:
        result = invoke(_compute)
    return {
        "success": True,
        "data": result,
    }


@router.get("/records")
def records(
    params=Depends(filters),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user=Depends(get_current_user),
):
    data = invoke(service.report, actor_id(user), **params)
    is_demo = _is_restricted_demo_account(user)
    if is_demo:
        data = _trim_special_report_for_demo(
            data, record_type_state=params.get("record_type_state", "positive")
        )
    paged = invoke(report.page, data, page=page, page_size=page_size)
    if is_demo and isinstance(paged, dict) and isinstance(paged.get("items"), list):
        paged = {
            **paged,
            "items": [_trim_special_record_row_for_demo(row) for row in paged["items"]],
        }
    return {
        "success": True,
        "data": paged,
    }


@router.get("/defects")
def defects(
    params=Depends(filters),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user=Depends(get_current_user),
):
    data = invoke(service.report, actor_id(user), **params)
    is_demo = _is_restricted_demo_account(user)
    if is_demo:
        data = _trim_special_report_for_demo(
            data, record_type_state=params.get("record_type_state", "positive")
        )
    paged = invoke(report.page, data, kind="defects", page=page, page_size=page_size)
    if is_demo:
        paged = _strip_diagnostic_fields(paged)
    return {
        "success": True,
        "data": paged,
    }


@router.get("/export")
def export(
    request: Request,
    params=Depends(filters),
    kind: Literal["records", "defects", "summary"] = "summary",
    user=Depends(get_current_user),
):
    data = invoke(service.report, actor_id(user), **params)
    is_demo = _is_restricted_demo_account(user)
    if is_demo:
        data = _trim_special_report_for_demo(
            data, record_type_state=params.get("record_type_state", "positive")
        )
    content = invoke(report.export_csv, data, kind=kind)
    if is_demo and isinstance(content, bytes):
        content = _trim_csv_bytes_for_demo(
            content,
            drop_headers=frozenset({"reason_code"}),
            drop_row=(
                (lambda row: row.get("字段") in {
                    "unavailable_result_total",
                    "selected_unavailable_result_total",
                    "unknown_type_total",
                } or str(row.get("字段") or "").endswith(".unknown_total"))
                if kind == "summary"
                else None
            ),
        )
    audit_event(
        request,
        action="quality_reports.special_records.export",
        resource=router.prefix + "/export",
        outcome="success",
        current_user=user,
        details={"kind": kind, "row_count": data["summary"]["record_total"]},
    )
    return Response(
        content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="special-records-{kind}.csv"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Special-Classification-Version": str(
                data["scope"]["classification_version_seq"]
            ),
            "X-Special-Standard-Id": str(
                data["score_standard"].get("standard_id") or ""
            ),
            "X-Special-Standard-Version": str(
                data["score_standard"].get("standard_version_seq") or ""
            ),
            "X-Special-Binding-Version": str(
                data["score_standard"].get("binding_version_seq") or ""
            ),
        },
    )


class ConfigBody(BaseModel):
    version_seq: StrictInt
    config: dict[str, Any]


@router.get("/config")
def config(
    institute_id: str = Query(..., min_length=1, max_length=100),
    user=Depends(get_current_user),
):
    return {
        "success": True,
        "data": invoke(source.read_config, actor_id(user), institute_id),
    }


@router.put("/config")
def save_config(
    request: Request,
    body: ConfigBody,
    institute_id: str = Query(..., min_length=1, max_length=100),
    user=Depends(get_current_user),
):
    data = invoke(
        source.write_config,
        actor_id(user),
        institute_id,
        version_seq=body.version_seq,
        config=body.config,
    )
    audit_event(
        request,
        action="quality_reports.special_records.config",
        resource=router.prefix + "/config",
        outcome="success",
        current_user=user,
        details={"version_seq": data["version_seq"]},
    )
    return {"success": True, "data": data}
