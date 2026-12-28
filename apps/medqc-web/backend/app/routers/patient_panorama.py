"""患者全病程「30 秒诊疗全景时间轴」只读路由。

- GET  /api/v1/patient-panorama/{visit_id}/skeleton：纯确定性按天骨架（0 LLM，缓存命中直接内嵌 ai_summary）；
- POST /api/v1/patient-panorama/{visit_id}/summary：单次受控轻量 LLM 提炼 + 两级哈希缓存 + 出站隐私门禁。

严格遵守三坐标权限、医生/科室作用域、东华结果回执隔离与只读原则，不写任何业务/质控表。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import inspect as sa_inspect, text as sql_text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..core.demo_policy import is_demo_business_full_access
from ..core.response import get_trace_id, success_response
from ..core.security import get_current_user
from ..database import clinical_connection
from ..database.connection import engine
from ..database.models.cdm import MedicalRecordFrontpage
from ..services.clinical_read import (
    clinical_query,
    clinical_read_schema,
    clinical_table_sql,
    filter_pg_readable_columns,
    optional_frontpage_unavailable,
)
from ..services.mdt_material import access as mdt_access
from ..services.doctor_case_scope import (
    DEPARTMENT_READONLY_ROLES,
    get_case_access_scope,
    get_doctor_case_scope,
    is_department_case_scope,
    resolve_department_case_scope,
    resolve_doctor_case_scope,
    resolve_saved_result_department_scope,
    resolve_saved_result_doctor_scope,
)
from ..services.medical_records.detail_service import (
    _GLOBAL_INSTITUTE_ROLES,
    _normalize_user_roles,
    enforce_institute_access,
    inspect_institute_scope,
    resolve_non_global_institute_scope,
)
from ..services.patient_panorama_cache import get_patient_panorama_cache
from ..services.ward_round_briefing import MissingRound, Window, build_brief_context
from ..services.ward_round_briefing.ai_briefing import AiBriefingMode, generate_ai_briefing
from ..services.ward_round_briefing.focus import focus_from_context
from ..services.ward_round_briefing.render import render_brief
from ..services.ward_round_overview import (
    MAX_OVERVIEW_BATCH_SIZE,
    collect_inpatient_batch_signals_with_status,
)
from ..services.patient_panorama_service import (
    build_panorama_skeleton,
    collect_case_identity_values,
    generate_panorama_summary,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/patient-panorama", tags=["patient-panorama"])

# 与 emr_render.py 一致：仅允许有权查阅病历原文的角色，拒绝独立 qc_staff / coder / reviewer
_PANORAMA_READ_ROLES = frozenset(
    {
        "admin",
        "super_admin",
        "sync_admin",
        "qc_manager",
        "dept_qc",
        "dept_director",
        "doctor",
    }
)
_PANORAMA_FORCE_REFRESH_ROLES = frozenset(
    {
        "admin",
        "super_admin",
        "sync_admin",
        "qc_manager",
    }
)
_FULL_SAVED_RESULT_ROLES = frozenset(
    {
        "admin",
        "super_admin",
        "sync_admin",
        "qc_manager",
    }
)


class PanoramaSummaryRequest(BaseModel):
    institute_id: str = Field(default="", max_length=128, description="机构标识")
    patient_id: str = Field(default="", max_length=128, description="患者标识")
    force_refresh: bool = Field(default=False, description="是否忽略缓存重新提炼（仅管理角色可用）")


def _actor_id(current_user: Mapping[str, Any]) -> str:
    return str(current_user.get("id") or current_user.get("user_id") or "").strip()


def _active_clinical_engine():
    return clinical_connection.get_engine() or engine


def _enforce_panorama_institute_access(
    current_user: Mapping[str, Any],
    inst_scope: Optional[str],
    target_institute_id: Optional[str],
    *,
    patient_id: str = "",
    visit_id: str = "",
) -> None:
    if inst_scope is None:
        return
    try:
        enforce_institute_access(
            inst_scope,
            target_institute_id,
            visit_id=visit_id,
            patient_id=patient_id,
        )
        return
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
    if target_institute_id and patient_id and visit_id:
        from ..services.ordinary_case_owner import verified_current_institute

        verified_current_institute(
            current_user,
            inst_scope,
            target_institute_id,
            patient_id,
            visit_id,
        )
        return
    raise HTTPException(status_code=403, detail="无权访问其他机构病历数据")


def _resolve_authorized_tri_key(
    request: Request,
    current_user: Dict[str, Any],
    *,
    visit_id: str,
    patient_id: str = "",
    institute_id: str = "",
    require_force_refresh: bool = False,
) -> tuple[str, str, str, set[str]]:
    """校验角色、机构范围与医生/科室作用域，返回完整非空三坐标 (institute_id, patient_id, visit_id) 与角色集合。"""
    if not isinstance(current_user, dict):
        raise HTTPException(status_code=401, detail="Authentication required")

    roles = _normalize_user_roles(current_user)
    if not (roles & _PANORAMA_READ_ROLES):
        raise HTTPException(status_code=403, detail="当前角色无权查看诊疗全景时间轴")

    if require_force_refresh and not (roles & _PANORAMA_FORCE_REFRESH_ROLES):
        raise HTTPException(status_code=403, detail="仅质控管理角色可强制刷新 AI 提炼缓存")

    vid = str(visit_id or "").strip()
    pid = str(patient_id or "").strip()
    iid = str(institute_id or "").strip()
    if not vid:
        raise HTTPException(status_code=400, detail="visit_id 不能为空")

    # 若中间件已核验并写入 doctor_case_identity，确保参数与之一致
    own_identity = getattr(request.state, "doctor_case_identity", None)
    if isinstance(own_identity, Mapping):
        if iid and iid != own_identity.get("institute_id"):
            raise HTTPException(status_code=403, detail="病历三坐标与授权范围不符")
        if pid and pid != own_identity.get("patient_id"):
            raise HTTPException(status_code=403, detail="病历三坐标与授权范围不符")
        if vid != own_identity.get("visit_id"):
            raise HTTPException(status_code=403, detail="病历路径与三坐标不符")
        iid = str(own_identity.get("institute_id") or "").strip()
        pid = str(own_identity.get("patient_id") or "").strip()
        vid = str(own_identity.get("visit_id") or "").strip()

    demo_ctx = getattr(request.state, "demo_ward_context", None)
    if demo_ctx is not None:
        if not (iid and pid):
            matched = [
                tri
                for tri in demo_ctx.allowed_cases
                if tri[2] == vid and (not iid or tri[0] == iid) and (not pid or tri[1] == pid)
            ]
            if len(matched) == 1:
                iid, pid, vid = matched[0]
            elif len(matched) > 1:
                raise HTTPException(status_code=409, detail="演示病区存在多例同就诊号，请提供完整三坐标")
            else:
                raise HTTPException(status_code=403, detail="病例不在当前临床演示病区授权范围内")
        elif (iid, pid, vid) not in demo_ctx.allowed_cases:
            raise HTTPException(status_code=403, detail="病例不在当前临床演示病区授权范围内")
        return iid, pid, vid, roles

    resolved_inst_scope = inspect_institute_scope(current_user)
    is_global = resolved_inst_scope.kind == "global"
    inst_scope: Optional[str] = None
    institute_verified = False
    if not is_global:
        if resolved_inst_scope.kind != "institute" or not resolved_inst_scope.institute_id:
            raise HTTPException(status_code=403, detail="账号缺少可信机构范围")
        inst_scope = resolved_inst_scope.institute_id
        if iid and pid:
            _enforce_panorama_institute_access(
                current_user,
                inst_scope,
                iid,
                patient_id=pid,
                visit_id=vid,
            )
            institute_verified = True
        elif not iid:
            iid = inst_scope

    # 缺省三坐标时在授权院区内唯一解析，多院/多患者重号 fail-closed 409
    if not (iid and pid):
        active_engine = _active_clinical_engine()
        if active_engine is None:
            raise HTTPException(
                status_code=400,
                detail="缺少完整病例三坐标 (institute_id, patient_id, visit_id)",
            )
        with Session(active_engine) as session:
            rows = []
            try:
                q = clinical_query(
                    session,
                    MedicalRecordFrontpage.institute_id,
                    MedicalRecordFrontpage.patient_id,
                    MedicalRecordFrontpage.visit_id,
                ).filter(MedicalRecordFrontpage.visit_id == vid)
                if iid:
                    q = q.filter(MedicalRecordFrontpage.institute_id == iid)
                if pid:
                    q = q.filter(MedicalRecordFrontpage.patient_id == pid)
                rows = q.distinct().limit(2).all()
            except ProgrammingError as exc:
                if not optional_frontpage_unavailable(exc):
                    raise
                session.rollback()
                rows = []
            if len(rows) > 1:
                raise HTTPException(
                    status_code=409,
                    detail="同一 visit_id 存在多院区或多患者重号，请显式传入 institute_id 和 patient_id",
                )
            if len(rows) == 1:
                iid = str(rows[0][0] or "").strip()
                pid = str(rows[0][1] or "").strip()
            else:
                clauses = ["visit_id = :vid"]
                params: Dict[str, Any] = {"vid": vid}
                if iid:
                    clauses.append("institute_id = :iid")
                    params["iid"] = iid
                if pid:
                    clauses.append("patient_id = :pid")
                    params["pid"] = pid
                try:
                    reg_rows = (
                        session.execute(
                            sql_text(
                                f"SELECT DISTINCT institute_id, patient_id, visit_id "
                                f"FROM {clinical_table_sql('inpat_registration')} "
                                f"WHERE {' AND '.join(clauses)} LIMIT 2"
                            ),
                            params,
                        )
                        .mappings()
                        .all()
                    )
                except Exception as exc:
                    session.rollback()
                    logger.warning(
                        "patient_panorama_tri_key_reg_fallback_failed error_type=%s",
                        type(exc).__name__,
                    )
                    reg_rows = []
                if len(reg_rows) > 1:
                    raise HTTPException(
                        status_code=409,
                        detail="同一 visit_id 存在多院区或多患者重号，请显式传入 institute_id 和 patient_id",
                    )
                if len(reg_rows) == 1:
                    iid = str(reg_rows[0].get("institute_id") or "").strip()
                    pid = str(reg_rows[0].get("patient_id") or "").strip()

    if not (iid and pid and vid):
        raise HTTPException(
            status_code=400,
            detail="无法唯一确定完整病例三坐标 (institute_id, patient_id, visit_id)",
        )

    if not is_global and inst_scope and not institute_verified:
        _enforce_panorama_institute_access(
            current_user,
            inst_scope,
            iid,
            patient_id=pid,
            visit_id=vid,
        )

    # 纵深防御：科室只读角色与医生角色强制校验逐病例范围（含 qc_staff + dept_qc 兼任）
    case_scope = get_case_access_scope(request) or get_doctor_case_scope(request)
    is_full_mgmt = bool(roles & _FULL_SAVED_RESULT_ROLES)
    is_dept_readonly = bool(roles & DEPARTMENT_READONLY_ROLES)
    if case_scope is None and not is_full_mgmt:
        uid = _actor_id(current_user)
        if not uid:
            raise HTTPException(status_code=403, detail="缺少可信账号身份")
        if is_dept_readonly:
            if "qc_staff" in roles:
                case_scope = resolve_saved_result_department_scope(uid)
            else:
                case_scope = resolve_department_case_scope(uid)
        elif "doctor" in roles:
            if "qc_staff" in roles:
                case_scope = resolve_saved_result_doctor_scope(uid)
            else:
                case_scope = resolve_doctor_case_scope(uid)
    if not is_full_mgmt and case_scope is None:
        raise HTTPException(status_code=403, detail="未取得可信病历访问范围")
    if case_scope is not None:
        case_scope.require_case(iid, pid, vid)

    return iid, pid, vid, roles


def _load_case_documents_and_registration(
    *,
    institute_id: str,
    patient_id: str,
    visit_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """只读加载病例全套文书与登记基础信息（兼容主 CDM 与样本池 bundle）。"""
    from .emr_render import _load_documents_from_bundle
    from ..services.bundles.current_view import load_current_documents

    documents: list[dict[str, Any]] = []
    try:
        payload = _load_documents_from_bundle(
            record_id=visit_id,
            institute_id=institute_id,
            patient_id=patient_id,
            visit_id=visit_id,
            allow_current_fallback=False,
        )
        raw_docs = payload.get("documents") if isinstance(payload, Mapping) else None
        if isinstance(raw_docs, list):
            documents = [dict(d) for d in raw_docs if isinstance(d, Mapping)]
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("诊疗全景读取 bundle 文书失败，尝试回退当前文书: error=%s", type(exc).__name__)

    if not documents:
        try:
            current_payload = load_current_documents(
                institute_id=institute_id,
                patient_id=patient_id,
                visit_id=visit_id,
            )
            raw_docs = current_payload.get("documents") if isinstance(current_payload, Mapping) else None
            if isinstance(raw_docs, list):
                documents = [dict(d) for d in raw_docs if isinstance(d, Mapping)]
        except Exception as exc:
            logger.warning("诊疗全景回退读取当前文书失败: error=%s", type(exc).__name__)

    registration: dict[str, Any] = {}
    active_engine = _active_clinical_engine()
    if active_engine is not None:
        safe_reg_columns = (
            "institute_id",
            "patient_id",
            "visit_id",
            "name",
            "sex",
            "age",
            "age_year",
            "age_month",
            "mr_no",
            "inpat_no",
            "id_card_no",
            "phone",
            "mobile",
            "admission_datetime",
            "discharge_datetime",
            "admission_dept_name",
            "discharge_dept_name",
        )
        safe_mr_columns = (
            "institute_id",
            "patient_id",
            "visit_id",
            "name",
            "mr_no",
            "inpat_no",
            "id_card_no",
            "contact_number",
            "contact_telephone",
            "contact_name",
            "currentaddress",
            "admission_datetime",
            "discharge_datetime",
            "admission_dept_name",
            "discharge_dept_name",
        )
        schema_name = clinical_read_schema()

        def _select_safe_columns(session: Session, table_name: str, candidates: tuple[str, ...]) -> list[str]:
            conn = session.connection()
            if getattr(getattr(conn, "dialect", None), "name", "") == "postgresql":
                return filter_pg_readable_columns(conn, schema_name or "public", table_name, candidates)
            inspector = sa_inspect(conn)
            if not inspector.has_table(table_name, schema=schema_name):
                return []
            existing = {col["name"] for col in inspector.get_columns(table_name, schema=schema_name)}
            return [col for col in candidates if col in existing]

        try:
            with Session(active_engine) as session:
                reg_cols = _select_safe_columns(session, "inpat_registration", safe_reg_columns)
                if {"institute_id", "patient_id", "visit_id"}.issubset(reg_cols):
                    reg_row = (
                        session.execute(
                            sql_text(
                                f"SELECT {', '.join(reg_cols)} "
                                f"FROM {clinical_table_sql('inpat_registration')} "
                                "WHERE institute_id = :iid AND patient_id = :pid AND visit_id = :vid LIMIT 1"
                            ),
                            {"iid": institute_id, "pid": patient_id, "vid": visit_id},
                        )
                        .mappings()
                        .first()
                    )
                    if reg_row:
                        registration.update(dict(reg_row))
        except Exception as exc:
            logger.warning(
                "patient_panorama_registration_read_failed error_type=%s",
                type(exc).__name__,
            )

        if not registration:
            try:
                with Session(active_engine) as session:
                    mr_cols = _select_safe_columns(session, "mr", safe_mr_columns)
                    if {"institute_id", "patient_id", "visit_id"}.issubset(mr_cols):
                        fp_row = (
                            session.execute(
                                sql_text(
                                    f"SELECT {', '.join(mr_cols)} "
                                    f"FROM {clinical_table_sql('mr')} "
                                    "WHERE institute_id = :iid AND patient_id = :pid AND visit_id = :vid LIMIT 1"
                                ),
                                {"iid": institute_id, "pid": patient_id, "vid": visit_id},
                            )
                            .mappings()
                            .first()
                        )
                        if fp_row:
                            registration.update(dict(fp_row))
            except ProgrammingError as exc:
                if not optional_frontpage_unavailable(exc):
                    logger.warning(
                        "patient_panorama_frontpage_read_failed error_type=%s",
                        type(exc).__name__,
                    )
            except Exception as exc:
                logger.warning(
                    "patient_panorama_frontpage_read_failed error_type=%s",
                    type(exc).__name__,
                )

        # 兼容样本池病例（pdfv_*）：补充基础科室及脱敏身份字段，不对外回传患者姓名
        if visit_id.startswith("pdfv_") and (
            not registration.get("name")
            or not (
                registration.get("discharge_dept_name")
                or registration.get("admission_dept_name")
                or registration.get("department")
            )
        ):
            try:
                with Session(engine) as session:
                    sample_row = (
                        session.execute(
                            sql_text(
                                "SELECT patient_name, mr_no, department "
                                "FROM qc.manual_problem_sample_pool_items "
                                "WHERE matched_institute_id = :iid "
                                "AND matched_patient_id = :pid "
                                "AND matched_visit_id = :vid LIMIT 1"
                            ),
                            {"iid": institute_id, "pid": patient_id, "vid": visit_id},
                        )
                        .mappings()
                        .first()
                    )
                    if sample_row:
                        if sample_row.get("patient_name") and not registration.get("name"):
                            registration["name"] = sample_row["patient_name"]
                        if sample_row.get("mr_no") and not registration.get("mr_no"):
                            registration["mr_no"] = sample_row["mr_no"]
                        if sample_row.get("department") and not registration.get("department"):
                            registration["department"] = sample_row["department"]
            except Exception:
                pass

    return documents, registration


def _load_authorized_qc_result(
    *,
    current_user: Mapping[str, Any],
    roles: set[str],
    institute_id: str,
    patient_id: str,
    visit_id: str,
) -> dict[str, Any] | None:
    """只读读取当前病例最新客户安全质控结果（严格复用东华回执证明校验，无权或缺失返回 None）。"""
    from ..services.clinical_demo_ward.clock import is_demo_active

    if is_demo_active():
        return None
    from ..services.custom_qc_workspace_service import CustomQCWorkspaceService
    from ..services.saved_result_access import result_view_needs_donghua_proof

    allowed_qc_roles = _FULL_SAVED_RESULT_ROLES | DEPARTMENT_READONLY_ROLES | {"doctor"}
    if not (roles & allowed_qc_roles):
        return None
    try:
        needs_proof = result_view_needs_donghua_proof(
            _actor_id(current_user),
            institute_id,
            visit_id=visit_id,
            patient_id=patient_id,
        )
        workspace = CustomQCWorkspaceService(readonly=True)
        latest = workspace.get_latest_luxian_0609_record_result(
            institute_id=institute_id,
            patient_id=patient_id,
            visit_id=visit_id,
            require_donghua_proof=needs_proof,
        )
        return dict(latest) if isinstance(latest, Mapping) else None
    except HTTPException:
        return None
    except Exception as exc:
        logger.warning("诊疗全景读取已保存质控结果失败，已降级忽略: error=%s", type(exc).__name__)
        return None


def _try_build_llm_client() -> Any | None:
    try:
        from ..services.qc_llm_client import SichuanQCLLMClient

        client = SichuanQCLLMClient()
        if not getattr(client, "api_endpoint", None) and not getattr(client, "allow_mock_when_unconfigured", False):
            return None
        return client
    except Exception:
        return None


@router.get("/{visit_id}/skeleton")
async def get_patient_panorama_skeleton(
    request: Request,
    visit_id: str,
    institute_id: str = Query("", description="机构标识"),
    patient_id: str = Query("", description="患者标识"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """返回患者全病程确定性时间轴骨架（0 LLM）；若内容哈希命中缓存则直接内嵌 ai_summary。"""
    iid, pid, vid, roles = await run_in_threadpool(
        _resolve_authorized_tri_key,
        request,
        current_user,
        visit_id=visit_id,
        patient_id=patient_id,
        institute_id=institute_id,
        require_force_refresh=False,
    )
    documents, registration = await run_in_threadpool(
        _load_case_documents_and_registration,
        institute_id=iid,
        patient_id=pid,
        visit_id=vid,
    )
    qc_result = await run_in_threadpool(
        _load_authorized_qc_result,
        current_user=current_user,
        roles=roles,
        institute_id=iid,
        patient_id=pid,
        visit_id=vid,
    )
    llm_client = await run_in_threadpool(_try_build_llm_client)
    skeleton = build_panorama_skeleton(
        institute_id=iid,
        patient_id=pid,
        visit_id=vid,
        documents=documents,
        registration=registration,
        qc_result=qc_result,
        can_force_refresh=bool(roles & _PANORAMA_FORCE_REFRESH_ROLES),
        llm_available=llm_client is not None,
        cache=get_patient_panorama_cache(),
    )
    if mdt_access.enabled() and (
        bool(roles & mdt_access.AUTHOR_ROLES) or is_demo_business_full_access(current_user)
    ):
        skeleton["can_prepare_mdt"] = True
    return success_response(
        data=skeleton,
        message="已加载诊疗全景时间轴骨架",
        trace_id=get_trace_id(request),
    )


@router.post("/{visit_id}/summary")
async def generate_patient_panorama_summary_api(
    request: Request,
    visit_id: str,
    payload: PanoramaSummaryRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """按内容哈希命中缓存或执行一次受控脱敏 LLM 提炼，返回 30 秒总览、诊断演变与三角色视角。"""
    iid, pid, vid, _roles = await run_in_threadpool(
        _resolve_authorized_tri_key,
        request,
        current_user,
        visit_id=visit_id,
        patient_id=payload.patient_id,
        institute_id=payload.institute_id,
        require_force_refresh=bool(payload.force_refresh),
    )
    documents, registration = await run_in_threadpool(
        _load_case_documents_and_registration,
        institute_id=iid,
        patient_id=pid,
        visit_id=vid,
    )
    llm_client = await run_in_threadpool(_try_build_llm_client)
    summary_payload = await generate_panorama_summary(
        institute_id=iid,
        patient_id=pid,
        visit_id=vid,
        documents=documents,
        registration=registration,
        llm_client=llm_client,
        identity_provider=lambda: collect_case_identity_values(
            patient_id=pid,
            visit_id=vid,
            registration=registration,
            documents=documents,
        ),
        force_refresh=bool(payload.force_refresh),
        cache=get_patient_panorama_cache(),
    )
    return success_response(
        data=summary_payload,
        message="已生成诊疗全景摘要",
        trace_id=get_trace_id(request),
    )


async def _authorized_brief_context(
    request: Request,
    current_user: Dict[str, Any],
    visit_id: str,
    institute_id: str,
    patient_id: str,
    window: Window,
    replay_at: str,
):
    iid, pid, vid, _ = await run_in_threadpool(
        _resolve_authorized_tri_key,
        request,
        current_user,
        visit_id=visit_id,
        institute_id=institute_id,
        patient_id=patient_id,
    )
    case = (iid, pid, vid)
    try:
        ctx = await run_in_threadpool(build_brief_context, case, window, replay_at)
    except MissingRound:
        raise HTTPException(status_code=422, detail="选定的查房记录不可用，请刷新后重试") from None
    return ctx


@router.get("/{visit_id}/ward-round")
async def read_ward_round(
    request: Request,
    visit_id: str,
    institute_id: str,
    patient_id: str,
    window: Window = "round",
    replay_at: str = Query("", max_length=40),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """单病例只读事实，零模型调用，出口投影为 RoundBrief。"""
    ctx = await _authorized_brief_context(
        request,
        current_user,
        visit_id,
        institute_id,
        patient_id,
        window,
        replay_at,
    )
    return success_response(data=render_brief(ctx), message="已加载查房事实", trace_id=get_trace_id(request))


class WardRoundFocusRequest(BaseModel):
    institute_id: str = Field(min_length=1, max_length=128)
    patient_id: str = Field(min_length=1, max_length=128)
    window: Window = "round"
    replay_at: str = Field(default="", max_length=40)
    version: str = Field(min_length=64, max_length=64)


class WardRoundAiBriefingRequest(WardRoundFocusRequest):
    force_refresh: bool = False
    mode: AiBriefingMode = "auto"


class InpatientSignalCase(BaseModel):
    institute_id: str = Field(min_length=1, max_length=128)
    patient_id: str = Field(min_length=1, max_length=128)
    visit_id: str = Field(min_length=1, max_length=128)


class InpatientSignalsRequest(BaseModel):
    cases: list[InpatientSignalCase] = Field(default_factory=list, max_length=MAX_OVERVIEW_BATCH_SIZE)
    lookback_hours: int = Field(default=24, ge=1, le=72)


def _resolve_authorized_inpatient_batch(
    request: Request,
    current_user: Dict[str, Any],
    cases: list[InpatientSignalCase],
) -> tuple[list[tuple[str, str, str]], str]:
    """批量校验权限与机构/科室/医生范围，返回授权三坐标与诚实分组标题。"""
    if not isinstance(current_user, dict):
        raise HTTPException(status_code=401, detail="Authentication required")
    roles = _normalize_user_roles(current_user)
    if not (roles & _PANORAMA_READ_ROLES):
        raise HTTPException(status_code=403, detail="当前角色无权查看在院患者临床信号")

    demo_ctx = getattr(request.state, "demo_ward_context", None)
    if demo_ctx is not None:
        authorized: list[tuple[str, str, str]] = []
        for item in cases:
            tri = (
                str(item.institute_id or "").strip(),
                str(item.patient_id or "").strip(),
                str(item.visit_id or "").strip(),
            )
            if tri not in demo_ctx.allowed_cases:
                raise HTTPException(status_code=403, detail="病例不在当前临床演示病区授权范围内")
            authorized.append(tri)
        return authorized, "临床演示病区 · 演示数据"

    resolved_inst_scope = inspect_institute_scope(current_user)
    is_global = resolved_inst_scope.kind == "global"
    inst_scope: Optional[str] = None
    if not is_global:
        if resolved_inst_scope.kind != "institute" or not resolved_inst_scope.institute_id:
            raise HTTPException(status_code=403, detail="账号缺少可信机构范围")
        inst_scope = resolved_inst_scope.institute_id

    case_scope = get_case_access_scope(request) or get_doctor_case_scope(request)
    is_full_mgmt = bool(roles & _FULL_SAVED_RESULT_ROLES)
    is_dept_readonly = bool(roles & DEPARTMENT_READONLY_ROLES)
    if case_scope is None and not is_full_mgmt:
        uid = _actor_id(current_user)
        if not uid:
            raise HTTPException(status_code=403, detail="缺少可信账号身份")
        if is_dept_readonly:
            if "qc_staff" in roles:
                case_scope = resolve_saved_result_department_scope(uid)
            else:
                case_scope = resolve_department_case_scope(uid)
        elif "doctor" in roles:
            if "qc_staff" in roles:
                case_scope = resolve_saved_result_doctor_scope(uid)
            else:
                case_scope = resolve_doctor_case_scope(uid)
    if not is_full_mgmt and case_scope is None:
        raise HTTPException(status_code=403, detail="未取得可信病历访问范围")

    if (
        "doctor" in roles
        and not is_full_mgmt
        and not is_dept_readonly
        and case_scope is not None
        and not is_department_case_scope(case_scope)
    ):
        scope_title = "我的在院患者"
    elif is_dept_readonly or (case_scope is not None and is_department_case_scope(case_scope)):
        scope_title = "科室在院患者"
    else:
        scope_title = "在院患者速览"

    authorized: list[tuple[str, str, str]] = []
    for item in cases[:MAX_OVERVIEW_BATCH_SIZE]:
        iid = item.institute_id.strip()
        pid = item.patient_id.strip()
        vid = item.visit_id.strip()
        if not (iid and pid and vid):
            continue
        try:
            if not is_global and inst_scope:
                _enforce_panorama_institute_access(
                    current_user,
                    inst_scope,
                    iid,
                    patient_id=pid,
                    visit_id=vid,
                )
            if case_scope is not None:
                case_scope.require_case(iid, pid, vid)
        except HTTPException as exc:
            if exc.status_code >= 500:
                raise
            continue
        authorized.append((iid, pid, vid))
    return authorized, scope_title


@router.post("/inpatient-signals")
async def batch_inpatient_signals(
    request: Request,
    payload: InpatientSignalsRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """在院患者速览轻量批量信号（0 LLM，仅查当前页 ≤25 例确定性聚合计数）。"""
    authorized, scope_title = await run_in_threadpool(
        _resolve_authorized_inpatient_batch,
        request,
        current_user,
        payload.cases,
    )
    active_engine = _active_clinical_engine()
    batch_result = await run_in_threadpool(
        collect_inpatient_batch_signals_with_status,
        engine=active_engine,
        cases=authorized,
        lookback_hours=payload.lookback_hours,
    )
    from ..services.clinical_demo_ward.clock import effective_hospital_now_naive

    now_str = effective_hospital_now_naive().isoformat(timespec="seconds")
    return success_response(
        data={
            "scope_title": scope_title,
            "data_updated_at": now_str if batch_result.signal_status != "unavailable" else "",
            "lookback_hours": payload.lookback_hours,
            "signal_status": batch_result.signal_status,
            "unavailable_sources": list(batch_result.unavailable_sources),
            "metric_availability": dict(batch_result.metric_availability),
            "signals": batch_result.signals,
        },
        message=(
            "在院患者临床信号暂不可用"
            if batch_result.signal_status == "unavailable"
            else "已加载在院患者临床信号（部分来源不可用）"
            if batch_result.signal_status == "partial"
            else "已加载在院患者临床信号"
        ),
        trace_id=get_trace_id(request),
    )


@router.post("/{visit_id}/ward-round/focus")
async def generate_ward_round_focus(
    request: Request,
    visit_id: str,
    payload: WardRoundFocusRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """直接消费内部结构化 BriefContext，以零模型本地确定性排序（版本 B）返回查房重点。"""
    ctx = await _authorized_brief_context(
        request,
        current_user,
        visit_id,
        payload.institute_id,
        payload.patient_id,
        payload.window,
        payload.replay_at,
    )
    if payload.version != ctx.version:
        raise HTTPException(status_code=409, detail="查房资料已更新，请刷新")
    result = focus_from_context(ctx)
    return success_response(data=result, message="查房提炼已返回", trace_id=get_trace_id(request))


@router.post("/{visit_id}/ward-round/ai-briefing")
async def generate_ward_round_ai_briefing(
    request: Request,
    visit_id: str,
    payload: WardRoundAiBriefingRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """基于同一份 BriefContext 异步调用院内私有模型综合提炼查房前要点，经程序溯源验真后返回。"""
    ctx = await _authorized_brief_context(
        request,
        current_user,
        visit_id,
        payload.institute_id,
        payload.patient_id,
        payload.window,
        payload.replay_at,
    )
    if payload.version != ctx.version:
        raise HTTPException(status_code=409, detail="查房资料已更新，请刷新")
    result = await generate_ai_briefing(
        ctx,
        get_patient_panorama_cache(),
        _try_build_llm_client,
        force_refresh=payload.force_refresh,
        mode=payload.mode,
    )
    return success_response(data=result, message="AI 查房要点已返回", trace_id=get_trace_id(request))
