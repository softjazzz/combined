"""临床演示病区核心编排服务：模式切换、演示时钟解析、时点切片引擎分发与病例作用域裁决。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal, Mapping

from fastapi import HTTPException
from sqlalchemy.engine import Engine

from ...core.demo_policy import can_use_clinical_demo_ward
from ...database.clinical_connection import build_demo_source_binding
from .clock import (
    DEMO_HISTORICAL_SOURCE_ID,
    DEMO_STANDARD_SOURCE_ID,
    DemoMode,
    DemoWardContext,
    build_demo_state_source_id,
    parse_demo_state_source_id,
)
from .historical_loader import (
    DemoHistoricalSourceUnavailableError,
    HistoricalSourceInspection,
    inspect_historical_demo_source,
    load_historical_ward_tables,
)
from .pack_contract import DemoPackManifest, DemoWardDefinition, parse_demo_clock
from .session_store import (
    get_actor_demo_session,
    reset_actor_demo_ward_state,
    save_actor_demo_session,
)
from .standard_dataset import get_standard_demo_manifest, get_standard_ward_tables
from .time_slicer import build_readonly_sliced_sqlite_engine

# 允许携带演示来源访问的临床工作台路径白名单（严格排除一切质控/评分/统计/医院报表/同步接口）
ALLOWED_DEMO_API_PREFIXES: tuple[str, ...] = (
    "/api/v1/clinical-demo-ward",
    "/api/v1/ward-assistant",
    "/api/v1/patient-panorama",
    "/api/v1/discharge-records",
    "/api/v1/mdt-materials",
    "/api/v1/emr",
)
ALLOWED_DEMO_EXACT_GET_PATHS: frozenset[str] = frozenset(
    {
        "/api/medical-records/workstation",
        "/api/medical-records/list",
        "/api/medical-records/departments",
    }
)


BLOCKED_DEMO_API_PREFIXES: tuple[str, ...] = (
    "/api/v1/discharge-records/style-profiles",
)


def is_path_allowed_for_demo_source(path: str, method: str) -> bool:
    clean_path = str(path or "").strip()
    clean_method = str(method or "GET").strip().upper()
    if any(clean_path == prefix or clean_path.startswith(prefix + "/") for prefix in BLOCKED_DEMO_API_PREFIXES):
        return False
    if any(clean_path == prefix or clean_path.startswith(prefix + "/") for prefix in ALLOWED_DEMO_API_PREFIXES):
        return True
    if clean_method == "GET" and clean_path in ALLOWED_DEMO_EXACT_GET_PATHS:
        return True
    return False


def require_demo_ward_permission(current_user: Mapping[str, Any] | None) -> str:
    """强校验临床演示病区授权（fail-closed，普通医生/科室质控员等无权账号一律 403）。"""
    if not isinstance(current_user, Mapping):
        raise HTTPException(status_code=401, detail="Authentication required")
    actor_id = str(current_user.get("id") or current_user.get("user_id") or "").strip()
    if not actor_id or not can_use_clinical_demo_ward(current_user):
        raise HTTPException(
            status_code=403,
            detail={
                "code": "clinical_demo_ward_permission_required",
                "message": "当前账号未开通临床演示病区权限，仅限授权演示账号使用。",
            },
        )
    return actor_id


def _load_manifest_for_mode(
    mode: Literal["standard", "historical"],
) -> tuple[DemoPackManifest, HistoricalSourceInspection | None]:
    if mode == "standard":
        return get_standard_demo_manifest(), None
    inspection = inspect_historical_demo_source()
    if not inspection.available or inspection.manifest is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "demo_historical_source_unavailable",
                "reason_code": inspection.reason_code or "demo_historical_source_unavailable",
                "message": inspection.message,
                "fallback_blocked": True,
            },
        )
    return inspection.manifest, inspection


def _pick_ward(manifest: DemoPackManifest, ward_id: str | None) -> DemoWardDefinition:
    clean = str(ward_id or "").strip().lower()
    if not clean:
        return manifest.wards[0]
    for ward in manifest.wards:
        if ward.ward_id == clean:
            return ward
    raise HTTPException(
        status_code=422,
        detail={"code": "unknown_demo_ward", "message": f"未找到指定的演示病区：{clean}"},
    )


def _resolve_clamped_clock(ward: DemoWardDefinition, raw_clock: str | None) -> datetime:
    min_dt = parse_demo_clock(ward.min_demo_clock)
    max_dt = parse_demo_clock(ward.max_demo_clock)
    if not raw_clock or not str(raw_clock).strip():
        return parse_demo_clock(ward.default_demo_clock)
    try:
        dt = parse_demo_clock(raw_clock)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_demo_clock", "message": "演示日期时间格式不正确"},
        ) from None
    if dt < min_dt:
        return min_dt
    if dt > max_dt:
        return max_dt
    return dt


def _serialize_ward(ward: DemoWardDefinition) -> dict[str, Any]:
    return {
        "ward_id": ward.ward_id,
        "ward_name": ward.ward_name,
        "department": ward.department,
        "description": ward.description,
        "default_demo_clock": ward.default_demo_clock,
        "min_demo_clock": ward.min_demo_clock,
        "max_demo_clock": ward.max_demo_clock,
        "case_count": len(ward.cases),
        "timeline_milestones": [m.model_dump() for m in ward.timeline_milestones],
    }


def _describe_milestone(ward: DemoWardDefinition, demo_now: datetime) -> dict[str, Any] | None:
    best = None
    for m in ward.timeline_milestones:
        m_dt = parse_demo_clock(m.demo_clock)
        if m_dt <= demo_now:
            best = m
    return best.model_dump() if best is not None else None


def build_demo_ward_status(
    current_user: Mapping[str, Any] | None,
    *,
    session: Any = None,
) -> dict[str, Any]:
    """返回当前账号的演示病区权限、可用模式/病区列表与当前活跃会话（默认 official 关闭）。"""
    allowed = can_use_clinical_demo_ward(current_user)
    if not allowed or not isinstance(current_user, Mapping):
        return {
            "allowed": False,
            "banner_text": "演示数据·仅供体验",
            "active_session": {
                "demo_mode": "official",
                "source_id": None,
                "state_source_id": None,
                "ward_id": "",
                "demo_clock": "",
                "active_milestone": None,
            },
            "standard_wards": [],
            "historical_source": {
                "available": False,
                "reason_code": "permission_denied",
                "message": "",
                "wards": [],
            },
        }

    actor_id = str(current_user.get("id") or current_user.get("user_id") or "").strip()
    saved = get_actor_demo_session(actor_id, session=session)
    std_manifest = get_standard_demo_manifest()
    hist_info = inspect_historical_demo_source()

    demo_mode = saved.get("demo_mode") or "official"
    ward_id = saved.get("ward_id") or ""
    demo_clock_str = saved.get("demo_clock") or ""
    source_id: str | None = None
    state_source_id: str | None = None
    active_milestone: dict[str, Any] | None = None

    if demo_mode == "standard":
        ward = next((w for w in std_manifest.wards if w.ward_id == ward_id), std_manifest.wards[0])
        resolved_dt = _resolve_clamped_clock(ward, demo_clock_str)
        ward_id = ward.ward_id
        demo_clock_str = resolved_dt.isoformat(timespec="seconds")
        source_id = DEMO_STANDARD_SOURCE_ID
        state_source_id = build_demo_state_source_id("standard", ward.ward_id, std_manifest.fingerprint())
        active_milestone = _describe_milestone(ward, resolved_dt)
    elif demo_mode == "historical":
        source_id = DEMO_HISTORICAL_SOURCE_ID
        if hist_info.available and hist_info.manifest is not None:
            ward = next(
                (w for w in hist_info.manifest.wards if w.ward_id == ward_id),
                hist_info.manifest.wards[0],
            )
            resolved_dt = _resolve_clamped_clock(ward, demo_clock_str)
            ward_id = ward.ward_id
            demo_clock_str = resolved_dt.isoformat(timespec="seconds")
            state_source_id = build_demo_state_source_id("historical", ward.ward_id, hist_info.manifest.fingerprint())
            active_milestone = _describe_milestone(ward, resolved_dt)

    return {
        "allowed": True,
        "banner_text": "演示数据·仅供体验",
        "active_session": {
            "demo_mode": demo_mode,
            "source_id": source_id,
            "state_source_id": state_source_id,
            "ward_id": ward_id,
            "demo_clock": demo_clock_str,
            "active_milestone": active_milestone,
        },
        "standard_wards": [_serialize_ward(w) for w in std_manifest.wards],
        "historical_source": {
            "available": hist_info.available,
            "source_kind": hist_info.source_kind,
            "reason_code": hist_info.reason_code,
            "message": hist_info.message,
            "pack_name": hist_info.manifest.pack_name if hist_info.manifest else "",
            "wards": [_serialize_ward(w) for w in hist_info.manifest.wards]
            if hist_info.manifest
            else [],
        },
    }


def update_demo_ward_session(
    *,
    current_user: Mapping[str, Any],
    demo_mode: DemoMode,
    ward_id: str | None = None,
    demo_clock: str | None = None,
    session: Any = None,
) -> dict[str, Any]:
    actor_id = require_demo_ward_permission(current_user)
    if demo_mode == "official":
        save_actor_demo_session(
            actor_id=actor_id,
            demo_mode="official",
            ward_id="",
            demo_clock="",
            session=session,
        )
        return build_demo_ward_status(current_user, session=session)

    manifest, _hist_info = _load_manifest_for_mode(demo_mode)
    ward = _pick_ward(manifest, ward_id)
    resolved_dt = _resolve_clamped_clock(ward, demo_clock)
    save_actor_demo_session(
        actor_id=actor_id,
        demo_mode=demo_mode,
        ward_id=ward.ward_id,
        demo_clock=resolved_dt.isoformat(timespec="seconds"),
        session=session,
    )
    return build_demo_ward_status(current_user, session=session)


def advance_demo_ward_day(
    *,
    current_user: Mapping[str, Any],
    days: int = 1,
    ward_id: str | None = None,
    current_clock: str | None = None,
    demo_mode: Literal["standard", "historical"] | None = None,
    session: Any = None,
) -> dict[str, Any]:
    actor_id = require_demo_ward_permission(current_user)
    saved = get_actor_demo_session(actor_id, session=session)
    active_mode = demo_mode or saved.get("demo_mode")
    if active_mode not in {"standard", "historical"}:
        raise HTTPException(
            status_code=409,
            detail={"code": "demo_mode_not_active", "message": "当前处于正式业务模式，请先进入演示病区再推进时间。"},
        )
    manifest, _ = _load_manifest_for_mode(active_mode)
    ward = _pick_ward(manifest, ward_id or saved.get("ward_id"))
    base_dt = _resolve_clamped_clock(ward, current_clock or saved.get("demo_clock"))
    next_dt = _resolve_clamped_clock(ward, (base_dt + timedelta(days=days)).isoformat(timespec="seconds"))
    at_max_bound = next_dt == parse_demo_clock(ward.max_demo_clock)
    save_actor_demo_session(
        actor_id=actor_id,
        demo_mode=active_mode,
        ward_id=ward.ward_id,
        demo_clock=next_dt.isoformat(timespec="seconds"),
        session=session,
    )
    status = build_demo_ward_status(current_user, session=session)
    status["advanced_from"] = base_dt.isoformat(timespec="seconds")
    status["advanced_to"] = next_dt.isoformat(timespec="seconds")
    status["at_max_bound"] = at_max_bound
    return status


def reset_demo_ward_scenario(
    *,
    current_user: Mapping[str, Any],
    demo_mode: Literal["standard", "historical"] | None = None,
    ward_id: str | None = None,
    session: Any = None,
) -> dict[str, Any]:
    actor_id = require_demo_ward_permission(current_user)
    saved = get_actor_demo_session(actor_id, session=session)
    active_mode = demo_mode or saved.get("demo_mode")
    if active_mode not in {"standard", "historical"}:
        raise HTTPException(
            status_code=409,
            detail={"code": "demo_mode_not_active", "message": "当前处于正式业务模式，无法执行演示重置。"},
        )
    manifest, _ = _load_manifest_for_mode(active_mode)
    ward = _pick_ward(manifest, ward_id or saved.get("ward_id"))
    state_source_id = build_demo_state_source_id(active_mode, ward.ward_id, manifest.fingerprint())
    deleted = reset_actor_demo_ward_state(
        actor_id=actor_id,
        state_source_id=state_source_id,
        session=session,
    )
    save_actor_demo_session(
        actor_id=actor_id,
        demo_mode=active_mode,
        ward_id=ward.ward_id,
        demo_clock=ward.default_demo_clock,
        session=session,
    )
    status = build_demo_ward_status(current_user, session=session)
    status["reset_deleted"] = deleted
    return status


def resolve_demo_request_context(
    *,
    current_user: Mapping[str, Any] | None,
    requested_source_id: str,
    requested_ward_id: str | None = None,
    requested_clock: str | None = None,
) -> tuple[DemoWardContext, dict[str, Any]]:
    """为单次请求解析权威演示上下文与 clinical_connection selection 快照（含严格权限与历史源校验）。"""
    actor_id = require_demo_ward_permission(current_user)
    clean_source = str(requested_source_id or "").strip().lower()
    if clean_source == DEMO_STANDARD_SOURCE_ID:
        mode: Literal["standard", "historical"] = "standard"
    elif clean_source == DEMO_HISTORICAL_SOURCE_ID:
        mode = "historical"
    else:
        raise HTTPException(status_code=422, detail="unknown_demo_clinical_source")

    manifest, hist_info = _load_manifest_for_mode(mode)
    saved = get_actor_demo_session(actor_id)
    fallback_ward = saved.get("ward_id") if saved.get("demo_mode") == mode else ""
    fallback_clock = saved.get("demo_clock") if saved.get("demo_mode") == mode else ""

    ward = _pick_ward(manifest, requested_ward_id or fallback_ward)
    demo_now = _resolve_clamped_clock(ward, requested_clock or fallback_clock)
    pack_fp = manifest.fingerprint()
    state_source_id = build_demo_state_source_id(mode, ward.ward_id, pack_fp)
    allowed_cases = frozenset(
        (c.institute_id, c.patient_id, c.visit_id) for c in ward.cases
    )
    demo_clock_iso = demo_now.isoformat(timespec="seconds")
    binding = build_demo_source_binding(clean_source, ward.ward_id, demo_clock_iso, pack_fp)

    ctx = DemoWardContext(
        mode=mode,
        source_id=clean_source,
        state_source_id=state_source_id,
        ward_id=ward.ward_id,
        demo_now=demo_now,
        binding=binding,
        pack_fingerprint=pack_fp,
        allowed_cases=allowed_cases,
    )
    selection = {
        "id": clean_source,
        "version": 1,
        "name": f"演示病区 · {ward.ward_name}",
        "binding": binding,
        "demo_mode": mode,
        "demo_ward_id": ward.ward_id,
        "demo_clock": demo_clock_iso,
        "demo_state_source_id": state_source_id,
        "demo_pack_fingerprint": pack_fp,
        "demo_hist_source_kind": hist_info.source_kind if hist_info else "synthetic",
    }
    return ctx, selection


def resolve_demo_worker_context(
    *,
    source_id: str,
    binding: str | None = None,
    demo_meta: Mapping[str, Any] | None = None,
    actor_id: str | None = None,
) -> tuple[DemoWardContext, dict[str, Any]]:
    """供 MDT 后台消费器（内嵌与独立进程）按提交时固化的演示病区、时钟与包版本恢复只读上下文。"""
    parsed = parse_demo_state_source_id(source_id)
    if parsed is None:
        raise HTTPException(409, "mdt_source_changed")
    mode, ward_id, state_fp = parsed
    clean_source = DEMO_STANDARD_SOURCE_ID if mode == "standard" else DEMO_HISTORICAL_SOURCE_ID

    if isinstance(demo_meta, Mapping):
        meta_mode = str(demo_meta.get("mode") or "").strip().lower()
        meta_ward = str(demo_meta.get("ward_id") or "").strip().lower()
        if (meta_mode and meta_mode != mode) or (meta_ward and meta_ward != ward_id):
            raise HTTPException(409, "mdt_source_changed")

    manifest, hist_info = _load_manifest_for_mode(mode)
    pack_fp = manifest.fingerprint()
    if state_fp and not pack_fp.startswith(state_fp):
        raise HTTPException(409, "mdt_source_changed")
    if isinstance(demo_meta, Mapping):
        meta_fp = str(demo_meta.get("pack_fingerprint") or "").strip().lower()
        if meta_fp and meta_fp != pack_fp:
            raise HTTPException(409, "mdt_source_changed")

    ward = next((w for w in manifest.wards if w.ward_id == ward_id), None)
    if ward is None:
        raise HTTPException(409, "mdt_source_changed")

    requested_clock = None
    if isinstance(demo_meta, Mapping) and demo_meta.get("demo_clock"):
        requested_clock = str(demo_meta.get("demo_clock")).strip()
    elif actor_id:
        try:
            saved = get_actor_demo_session(str(actor_id).strip())
            if saved.get("demo_mode") == mode and saved.get("ward_id") == ward.ward_id:
                requested_clock = saved.get("demo_clock") or None
        except Exception:
            requested_clock = None
    demo_now = _resolve_clamped_clock(ward, requested_clock)
    demo_clock_iso = demo_now.isoformat(timespec="seconds")
    expected_binding = build_demo_source_binding(clean_source, ward.ward_id, demo_clock_iso, pack_fp)
    if binding and str(binding).strip() != expected_binding:
        raise HTTPException(409, "mdt_source_changed")

    resolved_state_source_id = build_demo_state_source_id(mode, ward.ward_id, pack_fp)
    if str(source_id).strip().lower() != resolved_state_source_id and state_fp:
        raise HTTPException(409, "mdt_source_changed")

    allowed_cases = frozenset((c.institute_id, c.patient_id, c.visit_id) for c in ward.cases)
    ctx = DemoWardContext(
        mode=mode,
        source_id=clean_source,
        state_source_id=resolved_state_source_id,
        ward_id=ward.ward_id,
        demo_now=demo_now,
        binding=expected_binding,
        pack_fingerprint=pack_fp,
        allowed_cases=allowed_cases,
    )
    selection = {
        "id": clean_source,
        "version": 1,
        "name": f"演示病区 · {ward.ward_name}",
        "binding": expected_binding,
        "demo_mode": mode,
        "demo_ward_id": ward.ward_id,
        "demo_clock": demo_clock_iso,
        "demo_state_source_id": resolved_state_source_id,
        "demo_pack_fingerprint": pack_fp,
        "demo_hist_source_kind": hist_info.source_kind if hist_info else "synthetic",
    }
    return ctx, selection


def get_demo_clinical_engine(selection: Mapping[str, Any]) -> Engine:
    """按 selection 快照构造或命中缓存的物理时点切片只读 SQLite 引擎（严禁回退生产库）。"""
    mode = str(selection.get("demo_mode") or "").strip().lower()
    ward_id = str(selection.get("demo_ward_id") or "").strip().lower()
    clock_str = str(selection.get("demo_clock") or "").strip()
    source_id = str(selection.get("id") or "").strip().lower()
    pack_fp = str(selection.get("demo_pack_fingerprint") or "").strip()

    if mode not in {"standard", "historical"} or not ward_id or not clock_str:
        raise HTTPException(status_code=503, detail="demo_clinical_source_context_invalid")

    demo_now = parse_demo_clock(clock_str)
    # 按秒粒度隔离引擎缓存，避免同分钟内回拨时钟（如 09:30:45 -> 09:30:00）误命中旧缓存
    cache_key = (source_id, ward_id, demo_now.isoformat(timespec="seconds"), pack_fp)

    if mode == "standard":
        manifest = get_standard_demo_manifest()
        ward = _pick_ward(manifest, ward_id)
        allowed = {(c.institute_id, c.patient_id, c.visit_id) for c in ward.cases}
        raw_tables = get_standard_ward_tables(ward.ward_id)
        return build_readonly_sliced_sqlite_engine(
            raw_tables,
            demo_now=demo_now,
            cache_key=cache_key,
            allowed_cases=allowed,
        )

    inspection = inspect_historical_demo_source()
    if not inspection.available or inspection.manifest is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "demo_historical_source_unavailable",
                "reason_code": inspection.reason_code or "demo_historical_source_unavailable",
                "message": inspection.message,
                "fallback_blocked": True,
            },
        )
    ward = _pick_ward(inspection.manifest, ward_id)
    allowed = {(c.institute_id, c.patient_id, c.visit_id) for c in ward.cases}
    try:
        raw_tables = load_historical_ward_tables(ward, inspection=inspection)
    except DemoHistoricalSourceUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "demo_historical_source_unavailable",
                "reason_code": exc.code,
                "message": exc.message,
                "fallback_blocked": True,
            },
        ) from None
    return build_readonly_sliced_sqlite_engine(
        raw_tables,
        demo_now=demo_now,
        cache_key=cache_key,
        allowed_cases=allowed,
    )


def query_demo_workstation_records(
    *,
    dept: str | None = None,
    doctor: str | None = None,
    keyword: str | None = None,
    hospital_status: str = "all",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """在演示模式下，从当前物理时点切片 SQLite 引擎返回患者选择器与在院切换栏数据。"""
    from sqlalchemy import text
    from ...database import clinical_connection
    from .clock import get_demo_context

    ctx = get_demo_context()
    selection = clinical_connection.current_selection()
    if ctx is None or not selection:
        raise HTTPException(status_code=503, detail="demo_clinical_source_context_invalid")
    engine = get_demo_clinical_engine(selection)

    with engine.connect() as conn:
        registrations: list[dict[str, Any]] = []
        try:
            registrations = [
                dict(row)
                for row in conn.execute(text("SELECT * FROM inpat_registration")).mappings().all()
            ]
        except Exception:
            registrations = []

        diag_map: dict[tuple[str, str, str], str] = {}
        try:
            diag_rows = [
                dict(row)
                for row in conn.execute(text("SELECT * FROM diagnosis")).mappings().all()
            ]
            diag_rows.sort(
                key=lambda r: (
                    0 if str(r.get("diagnosis_main") or r.get("main_diag_flag") or "") == "1" else 1,
                    str(r.get("diagnosis_time") or r.get("diagnosis_datetime") or ""),
                )
            )
            for drow in diag_rows:
                key = (
                    str(drow.get("institute_id") or ""),
                    str(drow.get("patient_id") or ""),
                    str(drow.get("visit_id") or ""),
                )
                dname = str(drow.get("diagnosis_name") or "").strip()
                if key not in diag_map and dname:
                    diag_map[key] = dname
        except Exception:
            pass

    registrations.sort(
        key=lambda r: (
            str(r.get("bed_no") or r.get("admission_bed_no") or ""),
            str(r.get("admission_datetime") or r.get("admission_time") or ""),
        )
    )

    dept_counts: dict[str, int] = {}
    doctor_counts: dict[str, int] = {}
    all_records: list[dict[str, Any]] = []
    for row in registrations:
        inst = str(row.get("institute_id") or "")
        pid = str(row.get("patient_id") or "")
        vid = str(row.get("visit_id") or "")
        if ctx.allowed_cases and (inst, pid, vid) not in ctx.allowed_cases:
            continue
        disch = str(row.get("discharge_datetime") or row.get("discharge_time") or "").strip()
        is_discharged = bool(disch)
        h_status = "discharged" if is_discharged else "inpatient"
        dept_name = str(
            row.get("discharge_dept_name")
            or row.get("admission_dept_name")
            or row.get("dept_name")
            or ""
        ).strip()
        doc_name = str(
            row.get("attending_doctor")
            or row.get("attending_doctor_name")
            or row.get("resident_doctor")
            or ""
        ).strip()
        name = str(row.get("patient_name") or row.get("name") or "").strip()
        adm_dt = str(row.get("admission_datetime") or row.get("admission_time") or "").strip()
        bed_no = str(row.get("bed_no") or row.get("admission_bed_no") or "").strip()
        diag = diag_map.get((inst, pid, vid)) or ""
        dept_counts[dept_name] = dept_counts.get(dept_name, 0) + 1
        if doc_name:
            doctor_counts[doc_name] = doctor_counts.get(doc_name, 0) + 1
        raw_age = row.get("age") or row.get("age_year") or 0
        try:
            age_num: int | str = int(float(str(raw_age)))
        except (TypeError, ValueError):
            age_num = str(raw_age or "")
        all_records.append(
            {
                "id": vid,
                "visit_id": vid,
                "visitId": vid,
                "patient_id": pid,
                "patientId": pid,
                "institute_id": inst,
                "instituteId": inst,
                "name": name,
                "patient_name": name,
                "sex": str(row.get("sex") or row.get("sex_name") or ""),
                "age": age_num,
                "department": dept_name,
                "bed_no": bed_no,
                "admissionDate": adm_dt,
                "admission_date": adm_dt,
                "dischargeDate": disch,
                "discharge_date": disch,
                "hospitalizationStatus": h_status,
                "hospitalization_status": h_status,
                "diagnosis": diag,
                "doctor": doc_name,
                "status": "pending",
                "isDemoRecord": True,
                "is_demo_record": True,
            }
        )

    kw = str(keyword or "").strip().lower()
    dept_filter = str(dept or "").strip()
    doc_filter = str(doctor or "").strip()
    filtered: list[dict[str, Any]] = []
    for item in all_records:
        if hospital_status in {"inpatient", "discharged"} and item["hospitalization_status"] != hospital_status:
            continue
        if dept_filter and dept_filter != "全部科室" and item["department"] != dept_filter:
            continue
        if doc_filter and doc_filter != "全部主管医师" and item["doctor"] != doc_filter:
            continue
        if kw:
            haystack = " ".join(
                [item["name"], item["visit_id"], item["patient_id"], item["department"], item["diagnosis"], item["bed_no"]]
            ).lower()
            if kw not in haystack:
                continue
        filtered.append(item)

    total = len(filtered)
    safe_page_size = max(1, int(page_size or 50))
    safe_page = max(1, int(page or 1))
    start = (safe_page - 1) * safe_page_size
    page_records = filtered[start : start + safe_page_size]
    total_pages = (total + safe_page_size - 1) // safe_page_size if total else 0

    departments = [{"name": "全部科室", "total": len(all_records), "warningCount": 0}] + [
        {"name": d_name, "total": cnt, "warningCount": 0}
        for d_name, cnt in sorted(dept_counts.items())
        if d_name
    ]
    doctors = [{"name": "全部主管医师", "total": len(all_records)}] + [
        {"name": d_name, "total": cnt}
        for d_name, cnt in sorted(doctor_counts.items())
        if d_name
    ]
    return {
        "departments": departments,
        "doctors": doctors,
        "records": page_records,
        "total": total,
        "page": safe_page,
        "pageSize": safe_page_size,
        "totalPages": total_pages,
        "qc_summary": {
            "total_records": total,
            "ready_records": 0,
            "not_run_records": total,
            "technical_error_records": 0,
            "status_counts": {},
            "running_state": "idle",
        },
    }


def query_demo_departments() -> list[dict[str, Any]]:
    data = query_demo_workstation_records(page=1, page_size=200)
    return data["departments"]
