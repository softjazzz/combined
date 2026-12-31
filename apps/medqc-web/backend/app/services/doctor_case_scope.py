"""医生个人病历范围与科室质控只读范围（持久账号授权，默认失败关闭）。

- ``DepartmentCaseScope``：面向 ``dept_qc``（科室质控员）与 ``dept_director``（科室主任），
  仅允许只读访问本院区 + 唯一归属科室的全部病历及在院/终末质控结果。列表与统计走 SQL 下推，
  单病历详情现查单条三坐标归属，不把全科病历拉入内存。
- ``DoctorCaseScope``：面向纯 ``doctor``，持久账号机构、科室、姓名与首页主治医师精确匹配。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import and_, func, or_, select, text, tuple_

from ..core.roles import DEPARTMENT_READONLY_ROLES
from ..database.connection import SessionLocal
from ..database.models.cdm import MedicalRecordFrontpage
from ..database.models.v36_reports import SysUser
from .clinical_read import clinical_query
from .mdt_material.access import AUTHOR_ROLES, is_material_request
from .defect_rectification_service import RectificationError, _person, _effective_persistent_roles
from .user_scope_owner import user_owner_options


_MANAGEMENT_ROLES = {"admin", "qc_manager", "qc_staff", "sync_admin", "super_admin"}
_FULL_SAVED_RESULT_MANAGEMENT_ROLES = {"admin", "qc_manager", "sync_admin", "super_admin"}
_SCOPED_ACCESS_ROLES = DEPARTMENT_READONLY_ROLES | {"doctor"}


def is_department_case_scope(case_scope: Any) -> bool:
    return isinstance(case_scope, DepartmentCaseScope) or bool(
        case_scope is not None
        and getattr(case_scope, "is_department_scope", False)
        and not hasattr(case_scope, "doctor_name")
        and getattr(case_scope, "institute_id", None)
        and getattr(case_scope, "department", None)
    )


def _normalized_dept(value: Any) -> str:
    from .medical_records.query_service import normalize_department_name

    return normalize_department_name(str(value or "").strip())


def _resolve_single_case_department(
    institute_id: str,
    patient_id: str,
    visit_id: str,
    *,
    session_factory=None,
) -> str | None:
    """按唯一三坐标查询单份病历在工作台口径下的唯一归属科室。"""

    from ..database import clinical_connection

    if clinical_connection.configured():
        from .clinical_case_catalog import catalog

        engine = clinical_connection.get_engine()
        source = catalog(engine, include_frontpage=False)
        with engine.connect() as connection:
            rows = connection.execute(
                select(source.c.department).where(
                    source.c.institute_id == institute_id,
                    source.c.patient_id == patient_id,
                    source.c.visit_id == visit_id,
                )
            ).all()
        if not rows:
            return None
        departments = {_normalized_dept(row[0]) for row in rows if _normalized_dept(row[0])}
        return next(iter(departments)) if len(departments) == 1 else None

    factory = session_factory or SessionLocal
    if factory is None:
        raise RuntimeError("missing_case_source")
    with factory() as session:
        from .medical_records.query_service import (
            _load_indexed_registration_records,
            _workstation_department_expr,
            _workstation_discharge_join_condition,
            _workstation_discharge_summary_subquery,
        )

        mr = MedicalRecordFrontpage
        discharge = _workstation_discharge_summary_subquery(session)
        dept_expr = _workstation_department_expr(discharge)
        query = clinical_query(session, dept_expr)
        if discharge is not None:
            query = query.outerjoin(discharge, _workstation_discharge_join_condition(discharge))
        rows = (
            query.filter(
                mr.institute_id == institute_id,
                mr.patient_id == patient_id,
                mr.visit_id == visit_id,
            )
            .distinct()
            .all()
        )
        departments = {_normalized_dept(row[0]) for row in rows if _normalized_dept(row[0])}
        if len(departments) == 1:
            return next(iter(departments))
        if len(departments) > 1:
            return None
        indexed = _load_indexed_registration_records(
            session,
            identities={(institute_id, patient_id, visit_id)},
        )
        indexed_depts = {
            _normalized_dept(row.discharge_dept_name or row.admission_dept_name)
            for row in indexed
            if _normalized_dept(row.discharge_dept_name or row.admission_dept_name)
        }
        return next(iter(indexed_depts)) if len(indexed_depts) == 1 else None


@dataclass(frozen=True)
class DepartmentCaseScope:
    """科室质控员 / 科室主任的只读本科室范围（本院区 + 唯一归属科室）。"""

    institute_id: str
    department: str
    is_department_scope: bool = True

    def normalized_department(self) -> str:
        return _normalized_dept(self.department) or self.department.strip()

    def matches_record(self, *, institute_id: Any, department: Any) -> bool:
        inst = str(institute_id or "").strip()
        dept = _normalized_dept(department)
        expected = self.normalized_department()
        return bool(inst and expected and inst == self.institute_id and dept == expected)

    def predicate(self, model: Any, *, discharge_summary: Any = None):
        from .medical_records.query_service import (
            _department_filter_condition,
            _normalize_department_sql_expr,
            _workstation_department_expr,
        )

        expected = self.normalized_department()
        if model is MedicalRecordFrontpage:
            dept_expr = _workstation_department_expr(discharge_summary)
            return and_(
                model.institute_id == self.institute_id,
                _department_filter_condition(dept_expr, expected),
            )
        dept_col = getattr(model, "department", None)
        if dept_col is not None:
            return and_(
                model.institute_id == self.institute_id,
                _normalize_department_sql_expr(dept_col) == expected,
            )
        return model.institute_id == self.institute_id

    def require_filters(self, department: str | None = None, doctor: str | None = None) -> None:
        if department is not None and str(department).strip():
            if _normalized_dept(department) != self.normalized_department():
                raise HTTPException(403, "无权查看其他科室病历")
        # 科室级角色允许在本科室内按医生筛选，不限制 doctor 参数。
        return None

    def require_case(
        self,
        institute_id: Any,
        patient_id: Any,
        visit_id: Any,
        *,
        session_factory=None,
    ) -> dict[str, str]:
        identity = tuple(str(v or "") for v in (institute_id, patient_id, visit_id))
        if (
            any(not v or v != v.strip() for v in identity)
            or identity[0] != self.institute_id
        ):
            raise HTTPException(403, "仅可查看本科室病历")
        try:
            case_dept = _resolve_single_case_department(
                identity[0],
                identity[1],
                identity[2],
                session_factory=session_factory,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(503, "科室病历授权来源暂不可用，未开放其他病历") from exc
        if not case_dept or case_dept != self.normalized_department():
            raise HTTPException(403, "仅可查看本科室病历")
        return dict(zip(("institute_id", "patient_id", "visit_id"), identity))


@dataclass(frozen=True)
class DoctorCaseScope:
    institute_id: str
    department: str
    doctor_name: str
    case_refs: tuple[tuple[str, str, str], ...]

    def predicate(self, model):
        return tuple_(model.institute_id, model.patient_id, model.visit_id).in_(self.case_refs)

    def require_case(self, institute_id, patient_id, visit_id, *, session_factory=None):
        identity = tuple(str(v or "") for v in (institute_id, patient_id, visit_id))
        if any(not v or v != v.strip() for v in identity) or identity not in self.case_refs:
            raise HTTPException(403, "仅可查看本人名下病历")
        return dict(zip(("institute_id", "patient_id", "visit_id"), identity))

    def require_filters(self, department=None, doctor=None):
        if department and _normalized_dept(department) != _normalized_dept(self.department):
            raise HTTPException(403, "无权查看其他科室病历")
        if doctor and doctor.strip() != self.doctor_name:
            raise HTTPException(403, "无权查看其他医生病历")


def resolve_case_access_scope(
    actor_id: str,
    *,
    session_factory=None,
    clinical_author_only: bool = False,
    ignore_qc_staff_management: bool = False,
    ignore_dept_qc_readonly: bool = False,
) -> DepartmentCaseScope | DoctorCaseScope | None:
    """按持久账号解析受限病历范围：管理角色返回 None，科室角色返回 DepartmentCaseScope，纯医生返回 DoctorCaseScope。"""

    factory = session_factory or SessionLocal
    if factory is None:
        raise HTTPException(503, "账号授权来源暂不可用")
    try:
        with factory() as session:
            person = _person(session, actor_id)
            roles = set(person["roles"])
            if clinical_author_only:
                # 取持久账号的临床职责交集，兼任管理员或科室质控员不扩大取材范围。
                roles &= AUTHOR_ROLES
            if ignore_dept_qc_readonly:
                # 仅允许 dept_director 保留科室写范围；dept_qc + doctor 兼任写操作强制收窄到医生个人范围。
                roles.discard("dept_qc")
            mgmt_roles = (
                _FULL_SAVED_RESULT_MANAGEMENT_ROLES
                if ignore_qc_staff_management
                else _MANAGEMENT_ROLES
            )
            if roles & mgmt_roles:
                return None

            if roles & DEPARTMENT_READONLY_ROLES:
                institute = str(person["institute_id"] or "").strip()
                department = str(person["department"] or "").strip()
                if not institute or not department:
                    raise HTTPException(403, "请联系管理员核定科室质控账号的机构和科室")
                return DepartmentCaseScope(institute_id=institute, department=department)

            if "doctor" not in roles:
                return None

            institute, department, name = (
                str(person[key] or "").strip() for key in ("institute_id", "department", "name")
            )
            if not all((institute, department, name)):
                raise HTTPException(403, "请联系管理员核定医生姓名、机构和科室")
            # 同机构同科室的同名医生无法凭姓名区分，必须由管理员消除歧义。
            candidates = session.execute(
                SysUser.__table__.select().where(
                    SysUser.is_active.is_(True), SysUser.institute_id == institute,
                    SysUser.department == department, func.trim(SysUser.display_name) == name,
                ), execution_options=user_owner_options(session),
            ).mappings().all()
            doctors = [
                row for row in candidates
                if "doctor" in _effective_persistent_roles(row["role"], row["roles_json"])
            ]
            if len(doctors) != 1:
                raise HTTPException(403, "存在同名医生账号，暂不能确定本人病历范围，请联系管理员")
            from ..database import clinical_connection
            if clinical_connection.configured():
                from .clinical_case_catalog import catalog, KEYS
                source = catalog(clinical_connection.get_engine(), include_frontpage=False)
                with clinical_connection.get_engine().connect() as connection:
                    rows = connection.execute(select(*[source.c[k] for k in KEYS]).where(
                        source.c.institute_id == institute, func.trim(source.c.department) == department,
                        func.trim(source.c.doctor) == name)).all()
                return DoctorCaseScope(
                    institute,
                    department,
                    name,
                    tuple(sorted(tuple(str(v) for v in row) for row in rows)),
                )
            mr = MedicalRecordFrontpage
            from .medical_records.query_service import (
                _workstation_department_expr, _workstation_discharge_join_condition,
                _workstation_discharge_summary_subquery,
            )
            discharge = _workstation_discharge_summary_subquery(session)
            query = clinical_query(session, mr.institute_id, mr.patient_id, mr.visit_id)
            if discharge is not None:
                query = query.outerjoin(discharge, _workstation_discharge_join_condition(discharge))
            rows = query.filter(
                mr.institute_id == institute, func.trim(_workstation_department_expr(discharge)) == department,
                func.trim(mr.attending_physician_sign) == name,
            ).distinct().all()
            refs = tuple(sorted(
                tuple(str(v) for v in row) for row in rows
                if all(v is not None and str(v) and str(v) == str(v).strip() for v in row)
            ))
            return DoctorCaseScope(institute, department, name, refs)
    except RectificationError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "病历授权来源暂不可用，未开放其他病历") from exc


def resolve_doctor_case_scope(
    actor_id: str,
    *,
    session_factory=None,
) -> DepartmentCaseScope | DoctorCaseScope | None:
    return resolve_case_access_scope(actor_id, session_factory=session_factory)


def resolve_department_case_scope(
    actor_id: str,
    *,
    session_factory=None,
) -> DepartmentCaseScope | None:
    scope = resolve_case_access_scope(actor_id, session_factory=session_factory)
    return scope if isinstance(scope, DepartmentCaseScope) else None


def resolve_saved_result_doctor_scope(
    actor_id: str,
    *,
    session_factory=None,
) -> DepartmentCaseScope | DoctorCaseScope | None:
    """面向 qc_staff + doctor 兼任账号解析受限病历范围，禁止借 qc_staff 绕过个人病历隔离。"""
    return resolve_case_access_scope(
        actor_id,
        session_factory=session_factory,
        ignore_qc_staff_management=True,
    )


def resolve_strict_doctor_case_scope(
    actor_id: str,
    *,
    session_factory=None,
) -> DoctorCaseScope | None:
    """面向 dept_qc + doctor / qc_staff + dept_qc + doctor 兼任写操作，强制收窄至 DoctorCaseScope。"""
    scope = resolve_case_access_scope(
        actor_id,
        session_factory=session_factory,
        ignore_qc_staff_management=True,
        ignore_dept_qc_readonly=True,
    )
    return scope if isinstance(scope, DoctorCaseScope) else None


def resolve_saved_result_department_scope(
    actor_id: str,
    *,
    session_factory=None,
) -> DepartmentCaseScope | None:
    """按“谁授予本次完整结果/冻结材料读取权”判定本科室作用域。

    仅 admin/qc_manager/sync_admin/super_admin 具备非科室受限的完整结果读取权；
    qc_staff 单独并无该权限，因此 qc_staff + dept_qc / dept_director 兼任时仍须按科室角色执行本科室核验。
    """

    factory = session_factory or SessionLocal
    if factory is None:
        raise HTTPException(503, "账号授权来源暂不可用")
    try:
        with factory() as session:
            person = _person(session, actor_id)
            roles = set(person["roles"])
            if roles & _FULL_SAVED_RESULT_MANAGEMENT_ROLES:
                return None
            if roles & DEPARTMENT_READONLY_ROLES:
                institute = str(person["institute_id"] or "").strip()
                department = str(person["department"] or "").strip()
                if not institute or not department:
                    raise HTTPException(403, "请联系管理员核定科室质控账号的机构和科室")
                return DepartmentCaseScope(institute_id=institute, department=department)
            return None
    except HTTPException:
        raise
    except RectificationError as exc:
        raise HTTPException(403, str(exc) or "账号权限无效") from exc
    except Exception as exc:
        raise HTTPException(503, "科室病历授权来源暂不可用，未开放其他病历") from exc


def resolve_record_identity(
    scope: DepartmentCaseScope | DoctorCaseScope,
    record_id: str,
    *,
    session_factory=None,
) -> dict[str, str]:
    """旧单号入口必须唯一解析三坐标；同院/跨院同号也不能取第一条放行。"""
    from ..database import clinical_connection
    if clinical_connection.configured():
        from .clinical_case_catalog import resolve_identity
        return scope.require_case(**resolve_identity(record_id), session_factory=session_factory)
    factory = session_factory or SessionLocal
    try:
        if factory is None:
            raise RuntimeError("missing_case_source")
        with factory() as session:
            mr = MedicalRecordFrontpage
            candidates: set[tuple[str, str, str]] = {
                (
                    str(row[0] or "").strip(),
                    str(row[1] or "").strip(),
                    str(row[2] or "").strip(),
                )
                for row in clinical_query(session, mr.institute_id, mr.patient_id, mr.visit_id)
                .filter(or_(mr.visit_id == record_id, mr.mr_no == record_id, mr.inpat_no == record_id))
                .distinct()
                .limit(2)
                .all()
                if all(str(part or "").strip() for part in row)
            }
            if is_department_case_scope(scope):
                from .medical_records.query_service import _load_indexed_registration_records

                for item in _load_indexed_registration_records(session):
                    if record_id in {
                        str(getattr(item, "visit_id", None) or "").strip(),
                        str(getattr(item, "mr_no", None) or "").strip(),
                        str(getattr(item, "inpat_no", None) or "").strip(),
                    }:
                        identity = (
                            str(getattr(item, "institute_id", None) or "").strip(),
                            str(getattr(item, "patient_id", None) or "").strip(),
                            str(getattr(item, "visit_id", None) or "").strip(),
                        )
                        if all(identity):
                            candidates.add(identity)
                            if len(candidates) > 1:
                                break
            rows = sorted(candidates)[:2]
    except Exception as exc:
        raise HTTPException(503, "病历身份来源暂不可用") from exc
    if len(rows) != 1:
        detail = (
            "病历身份不明确或不在本科室范围内"
            if is_department_case_scope(scope)
            else "病历身份不明确或不在本人名下"
        )
        raise HTTPException(403, detail)
    return scope.require_case(*rows[0], session_factory=factory)


def get_case_access_scope(request: Request) -> DepartmentCaseScope | DoctorCaseScope | None:
    scope = getattr(request.state, "case_access_scope", None)
    if scope is not None:
        return scope
    return getattr(request.state, "doctor_case_scope", None)


def get_doctor_case_scope(request: Request) -> DepartmentCaseScope | DoctorCaseScope | None:
    return get_case_access_scope(request)


_DOCTOR_BATCH_JOB_READ_PATTERNS = (
    re.compile(r"^/api/v1/qc/sichuan/workspace/batch-jobs/(?P<job_id>[^/]+)$"),
    re.compile(r"^/api/v1/qc/sichuan/workspace/batch-jobs/(?P<job_id>[^/]+)/record-identities$"),
    re.compile(r"^/api/v1/qc/sichuan/workspace/batch-jobs/(?P<job_id>[^/]+)/records/[^/]+/result$"),
)


def _match_doctor_batch_job_read_id(path: str, method: str) -> str | None:
    if method != "GET":
        return None
    for pattern in _DOCTOR_BATCH_JOB_READ_PATTERNS:
        matched = pattern.match(path)
        if matched:
            return matched.group("job_id")
    return None


def _require_doctor_owned_batch_job_in_scope(
    *,
    job_id: str,
    actor_id: str,
    scope: DoctorCaseScope,
    session_factory=None,
) -> None:
    from .clinical_sources import _qc_table
    from .qc_workspace.canonical_result_store import CanonicalResultStore

    factory = session_factory or SessionLocal
    if factory is None:
        raise HTTPException(503, "账号授权来源暂不可用")
    with factory() as session:
        jobs_table = _qc_table("custom_qc_batch_jobs", session)
        row = session.execute(
            text(f"SELECT id, created_by, filters_json FROM {jobs_table} WHERE id = :id"),
            {"id": job_id},
        ).mappings().first()
    if row is None:
        raise HTTPException(404, "批量任务不存在或无权限")
    if str(row.get("created_by") or "").strip() != actor_id.strip():
        raise HTTPException(403, "仅可查看本人名下病历")
    try:
        filters = json.loads(row.get("filters_json") or "{}")
    except Exception:
        filters = {}
    if not isinstance(filters, dict):
        filters = {}
    record_refs = CanonicalResultStore._frozen_result_record_refs(filters)
    allowed_refs = set(scope.case_refs)
    if not record_refs or any(
        (ref.institute_id, ref.patient_id, ref.visit_id) not in allowed_refs
        for ref in record_refs
    ):
        raise HTTPException(403, "仅可查看本人名下病历")


async def enforce_doctor_case_access(request: Request, user: dict[str, Any]) -> None:
    """医生与科室只读角色均按默认拒绝放行已接入入口，旧全院入口与写入口失败关闭。"""
    from starlette.concurrency import run_in_threadpool

    # user 由默认认证从持久账号重建，不读取请求体、查询参数或 JWT 中的角色声明。
    user_roles = {
        str(role).strip().lower()
        for role in (user.get("roles") or [])
        if str(role).strip()
    }
    path = request.url.path.rstrip("/")
    if is_material_request(request):
        from ..core.demo_policy import is_demo_business_full_access
        from .mdt_material.access import resolve_demo_mdt_scope

        if not user_roles & AUTHOR_ROLES:
            if is_demo_business_full_access(user):
                demo_scope = await run_in_threadpool(resolve_demo_mdt_scope, user)
                if demo_scope is None:
                    raise HTTPException(403, "未取得演示病例授权范围")
                request.state.case_access_scope = demo_scope
                return
            raise HTTPException(403, "无权准备 MDT 材料")
        scope = await run_in_threadpool(
            resolve_case_access_scope, str(user.get("id") or ""), clinical_author_only=True,
        )
        if scope is None:
            raise HTTPException(403, "未取得临床病例范围")
        request.state.case_access_scope = scope
        return  # 路由在取材前核验完整三键
    if not (user_roles & _SCOPED_ACCESS_ROLES):
        return
    is_dept_readonly = bool(user_roles & DEPARTMENT_READONLY_ROLES)
    is_latest_result_read = (
        is_dept_readonly
        and path.startswith("/api/v1/qc/sichuan/workspace/records/")
        and path.endswith("/latest-result")
        and request.method == "GET"
    )
    is_remediation_copy_settings_read = (
        path == "/api/v1/qc/sichuan/workspace/remediation-copy/settings"
        and request.method == "GET"
    )
    is_remediation_copy_read = (
        path == "/api/v1/qc/sichuan/workspace/remediation-copy"
        and request.method == "POST"
    )
    is_patient_panorama_skeleton_read = (
        path.startswith("/api/v1/patient-panorama/")
        and path.endswith(("/skeleton", "/ward-round"))
        and request.method == "GET"
    )
    is_discharge_request = (
        request.method == "POST"
        and path in {
            "/api/v1/discharge-records/prepare",
            "/api/v1/discharge-records/generate",
            "/api/v1/discharge-records/revise",
            "/api/v1/discharge-records/check",
            "/api/v1/discharge-records/review",
            "/api/v1/discharge-records/draft-session/load",
            "/api/v1/discharge-records/lab-trends",
        }
    ) or (
        request.method == "PUT"
        and path == "/api/v1/discharge-records/draft-session"
    )
    is_patient_panorama_summary_read = (
        path.startswith("/api/v1/patient-panorama/")
        and path.endswith(("/summary", "/ward-round/focus", "/ward-round/ai-briefing"))
        and request.method == "POST"
    )
    is_patient_panorama_batch_signals = (
        path == "/api/v1/patient-panorama/inpatient-signals"
        and request.method == "POST"
    )
    is_ward_assistant_request = (
        path == "/api/v1/ward-assistant"
        or path.startswith("/api/v1/ward-assistant/")
    )
    is_ward_assistant_write = is_ward_assistant_request and (
        request.method in {"PUT", "PATCH", "DELETE"}
        or (
            request.method == "POST"
            and path in {
                "/api/v1/ward-assistant/watermark/mark-viewed",
                "/api/v1/ward-assistant/todos",
                "/api/v1/ward-assistant/daily-note/generate",
                "/api/v1/ward-assistant/daily-note/rewrite",
            }
        )
    )
    is_running_qc_read = request.method == "GET" and (
        path in {
            "/api/v1/qc/running/overview",
            "/api/v1/qc/running/records",
            "/api/v1/qc/running/rules-matrix",
            "/api/v1/qc/running/analytics/dashboard",
            "/api/v1/qc/running/analytics/drilldown",
            "/api/v1/qc/running/analytics/export",
            "/api/v1/qc/running/tasks",
        }
        or (
            path.startswith("/api/v1/qc/running/records/")
            and path.endswith(("/tracking", "/snapshot-result", "/snapshot-documents"))
        )
    )
    is_running_qc_manual_write = (
        request.method == "POST" and path == "/api/v1/qc/running/jobs/manual"
    )
    is_running_qc_request = is_running_qc_read or is_running_qc_manual_write
    if user_roles & _MANAGEMENT_ROLES:
        # qc_staff 单独无权读取完整结果；qc_staff + dept_qc/dept_director 访问 latest-result / remediation-copy / patient-panorama / ward-assistant / running-qc 仍须按本科室核验。
        if (
            is_latest_result_read
            or (
                is_dept_readonly
                and (
                    is_remediation_copy_read
                    or is_patient_panorama_skeleton_read
                    or is_patient_panorama_summary_read
                    or is_patient_panorama_batch_signals
                    or is_discharge_request
                    or is_ward_assistant_request
                    or is_running_qc_request
                )
            )
        ) and not (
            user_roles & _FULL_SAVED_RESULT_MANAGEMENT_ROLES
        ):
            if (
                (is_ward_assistant_write or is_running_qc_manual_write)
                and "dept_director" not in user_roles
                and "doctor" not in user_roles
            ):
                raise HTTPException(
                    403,
                    "科室质控员仅可只读查看本科室信息，无权执行个人写入或手动运行质控操作",
                )
            if (
                (is_ward_assistant_write or is_running_qc_manual_write)
                and "dept_director" not in user_roles
                and "doctor" in user_roles
            ):
                # qc_staff + dept_qc + doctor 兼任写操作不得借 dept_qc 放大到本科室，必须收窄至本人名下 DoctorCaseScope
                scope = await run_in_threadpool(
                    resolve_strict_doctor_case_scope, str(user.get("id") or "")
                )
                if scope is None:
                    raise HTTPException(403, "未取得医生个人病历范围")
            else:
                scope = await run_in_threadpool(
                    resolve_saved_result_department_scope, str(user.get("id") or "")
                )
            request.state.doctor_case_scope = scope
            request.state.case_access_scope = scope
            if scope is not None and (is_latest_result_read or is_patient_panorama_skeleton_read):
                parts = path.strip("/").split("/")
                visit_id = parts[-2] if len(parts) >= 2 else ""
                institute_id = str(request.query_params.get("institute_id") or "").strip()
                patient_id = str(request.query_params.get("patient_id") or "").strip()
                if not all((institute_id, patient_id, visit_id)):
                    raise HTTPException(403, "仅可查看本科室病历")
                request.state.doctor_case_identity = await run_in_threadpool(
                    scope.require_case, institute_id, patient_id, visit_id
                )
        elif (
            "doctor" in user_roles
            and not is_dept_readonly
            and not (user_roles & _FULL_SAVED_RESULT_MANAGEMENT_ROLES)
            and (
                is_patient_panorama_skeleton_read
                or is_patient_panorama_summary_read
                or is_patient_panorama_batch_signals
                or is_discharge_request
                or is_ward_assistant_request
                or is_running_qc_request
            )
        ):
            # qc_staff + doctor 兼任访问临床全景/在院信号/出院记录/管床助手时，仍须按医生个人病历范围核验，不得借 qc_staff 越权。
            scope = await run_in_threadpool(
                resolve_saved_result_doctor_scope, str(user.get("id") or "")
            )
            if scope is None:
                raise HTTPException(403, "未取得医生个人病历范围")
            request.state.doctor_case_scope = scope
            request.state.case_access_scope = scope
            if is_patient_panorama_skeleton_read:
                parts = path.strip("/").split("/")
                visit_id = parts[-2] if len(parts) >= 2 else ""
                institute_id = str(request.query_params.get("institute_id") or "").strip()
                patient_id = str(request.query_params.get("patient_id") or "").strip()
                if not all((institute_id, patient_id, visit_id)):
                    raise HTTPException(403, "仅可查看本人名下病历")
                request.state.doctor_case_identity = await run_in_threadpool(
                    scope.require_case, institute_id, patient_id, visit_id
                )
        return

    if is_dept_readonly:
        # 科室质控员与科室主任纯只读：仅放行认证/健康/只读开关状态基础入口，不放行任何写/审批/整改业务前缀。
        if path.startswith("/api/v1/auth/") or is_remediation_copy_settings_read or path in {
            "/api/v1/runtime-build",
            "/api/v1/health",
            "/api/v1/clinical-sources/options",
        }:
            return
    else:
        # 普通医生既有个人待办/申诉/整改/消息 owner 入口保持原合同不变。
        owned_prefixes = (
            "/api/v1/auth/", "/api/v1/notifications", "/api/v1/record-reviews",
            "/api/v1/modern-appeals", "/api/v1/defect-rectifications", "/api/v1/case-communications",
        )
        if path.startswith(owned_prefixes) or is_remediation_copy_settings_read or path in {
            "/api/v1/runtime-build",
            "/api/v1/health",
            "/api/v1/clinical-sources/options",
        }:
            return

    query_paths = {
        "/api/medical-records/workstation",
        "/api/medical-records/list",
        "/api/medical-records/stats",
        "/api/medical-records/departments",
    }
    doctor_batch_job_id = (
        None if is_dept_readonly else _match_doctor_batch_job_read_id(path, request.method)
    )
    if (
        (is_ward_assistant_write or is_running_qc_manual_write)
        and is_dept_readonly
        and "dept_director" not in user_roles
        and "doctor" not in user_roles
    ):
        raise HTTPException(
            403,
            "科室质控员仅可只读查看本科室信息，无权执行个人写入或手动运行质控操作",
        )

    is_eligible_path = (
        (path in query_paths and request.method == "GET")
        or (path == "/api/medical-records/workstation/qc-summary" and request.method == "POST")
        or (path in {"/api/v1/workstation/qc-home", "/api/v1/records", "/api/v1/records/final"} and request.method == "GET")
        or (path.startswith("/api/v1/records/") and path.endswith("/qc-detail") and request.method == "GET")
        or (path.startswith("/api/medical-records/") and request.method == "GET")
        or (path.startswith("/api/v1/emr/") and request.method == "GET")
        or is_latest_result_read
        or is_remediation_copy_read
        or is_patient_panorama_skeleton_read
        or is_patient_panorama_summary_read
        or is_patient_panorama_batch_signals
        or is_discharge_request
        or is_ward_assistant_request
        or is_running_qc_request
        or doctor_batch_job_id is not None
    )
    if not is_eligible_path:
        if is_dept_readonly:
            raise HTTPException(403, "科室质控员/科室主任仅可只读查看本科室病历与质控结果")
        raise HTTPException(403, "当前入口未开放医生个人病历范围，请从病历池或本人待办进入")

    if (
        (is_ward_assistant_write or is_running_qc_manual_write)
        and is_dept_readonly
        and "dept_director" not in user_roles
        and "doctor" in user_roles
    ):
        # dept_qc + doctor 兼任写操作强制收窄至 DoctorCaseScope，禁止写本科室他人名下病例
        scope = await run_in_threadpool(
            resolve_strict_doctor_case_scope, str(user.get("id") or "")
        )
        if scope is None:
            raise HTTPException(403, "未取得医生个人病历范围")
        request.state.doctor_case_scope = scope
        request.state.case_access_scope = scope
        return

    resolver = resolve_department_case_scope if is_dept_readonly else resolve_doctor_case_scope
    scope = await run_in_threadpool(resolver, str(user.get("id") or ""))
    request.state.doctor_case_scope = scope
    request.state.case_access_scope = scope
    if scope is None:
        return

    if (
        is_remediation_copy_read
        or is_patient_panorama_summary_read
        or is_patient_panorama_batch_signals
        or is_discharge_request
        or is_ward_assistant_request
        or is_running_qc_request
    ):
        # 逐病历三坐标或批量 SQL 范围由路由层在任何数据读写前立即校验。
        return

    if doctor_batch_job_id is not None and isinstance(scope, DoctorCaseScope):
        await run_in_threadpool(
            _require_doctor_owned_batch_job_in_scope,
            job_id=doctor_batch_job_id,
            actor_id=str(user.get("id") or ""),
            scope=scope,
        )
        return

    if is_patient_panorama_skeleton_read:
        parts = path.strip("/").split("/")
        visit_id = str(request.path_params.get("visit_id") or (parts[-2] if len(parts) >= 2 else "")).strip()
        provided = {
            "institute_id": str(request.query_params.get("institute_id") or "").strip(),
            "patient_id": str(request.query_params.get("patient_id") or "").strip(),
        }
        if all((provided["institute_id"], provided["patient_id"], visit_id)):
            identity = await run_in_threadpool(
                scope.require_case,
                provided["institute_id"],
                provided["patient_id"],
                visit_id,
            )
        else:
            identity = await run_in_threadpool(resolve_record_identity, scope, visit_id)
            for key, value in provided.items():
                if value and identity.get(key) != value:
                    raise HTTPException(403, "病历三坐标与授权范围不符")
        request.state.doctor_case_identity = identity
        return

    is_dept_scope = is_department_case_scope(scope)
    forbidden_case_detail = "仅可查看本科室病历" if is_dept_scope else "仅可查看本人名下病历"
    if (path in query_paths and request.method == "GET") or (
        path == "/api/medical-records/workstation/qc-summary" and request.method == "POST"
    ):
        scope.require_filters(request.query_params.get("dept"), request.query_params.get("doctor"))
        return
    if path in {"/api/v1/workstation/qc-home", "/api/v1/records", "/api/v1/records/final"} and request.method == "GET":
        scope.require_filters(request.query_params.get("department"))
        return
    if is_latest_result_read:
        request.state.doctor_case_identity = await run_in_threadpool(
            scope.require_case,
            request.query_params.get("institute_id"),
            request.query_params.get("patient_id"),
            request.path_params.get("record_id"),
        )
        return
    if path.startswith("/api/v1/records/") and path.endswith("/qc-detail") and request.method == "GET":
        record_id = str(request.path_params.get("record_id") or "")
        provided: dict[str, str] = {}
        for key in ("institute_id", "patient_id", "visit_id"):
            if key in request.query_params:
                raw_value = str(request.query_params.get(key) or "")
                if raw_value != raw_value.strip():
                    raise HTTPException(403, "病历三坐标参数无效")
                provided[key] = raw_value
        if provided.get("visit_id") and provided["visit_id"] != record_id:
            raise HTTPException(403, "病历路径与三坐标不符")
        if provided.get("institute_id") and provided.get("patient_id") and record_id:
            identity = await run_in_threadpool(
                scope.require_case,
                provided["institute_id"],
                provided["patient_id"],
                record_id,
            )
        else:
            identity = await run_in_threadpool(resolve_record_identity, scope, record_id)
            for key, value in identity.items():
                if provided.get(key) and provided[key] != value:
                    raise HTTPException(403, "病历三坐标与授权范围不符")
        request.state.doctor_case_identity = identity
        return
    if path.startswith("/api/medical-records/") and request.method == "GET":
        parameters = request.path_params
        if all(parameters.get(k) for k in ("institute_id", "patient_id", "visit_id")):
            request.state.doctor_case_identity = await run_in_threadpool(
                scope.require_case,
                parameters["institute_id"],
                parameters["patient_id"],
                parameters["visit_id"],
            )
            return
        if path.startswith("/api/medical-records/frontpage-sheet/"):
            patient_id = parameters.get("patient_id")
            visit_id = parameters.get("visit_id")
            query_institute = request.query_params.get("institute_id")
            if patient_id and visit_id and query_institute:
                identity = await run_in_threadpool(
                    scope.require_case,
                    query_institute,
                    patient_id,
                    visit_id,
                )
            else:
                identity = await run_in_threadpool(
                    resolve_record_identity, scope, str(visit_id or ""),
                )
                if patient_id and patient_id != identity["patient_id"]:
                    raise HTTPException(403, forbidden_case_detail)
            if (
                (patient_id and patient_id != identity["patient_id"])
                or (visit_id and visit_id != identity["visit_id"])
            ):
                raise HTTPException(403, "病历路径与三坐标不符")
            for key, value in identity.items():
                query_value = request.query_params.get(key)
                if (
                    query_value is not None
                    and (key != "institute_id" or query_value != "")
                    and query_value != value
                ):
                    raise HTTPException(403, "病历三坐标与授权范围不符")
            request.state.doctor_case_identity = identity
            return
        if path.startswith((
            "/api/medical-records/documents/",
            "/api/medical-records/frontpage-by-mr/",
        )):
            key = parameters.get("mr_no") or parameters.get("visit_id")
            identity = await run_in_threadpool(resolve_record_identity, scope, str(key or ""))
            if parameters.get("patient_id") and parameters["patient_id"] != identity["patient_id"]:
                raise HTTPException(403, forbidden_case_detail)
            request.state.doctor_case_identity = identity
            return
    if path.startswith("/api/v1/emr/") and request.method == "GET":
        record_id = str(request.path_params.get("record_id") or "")
        provided = {k: request.query_params.get(k) for k in ("institute_id", "patient_id", "visit_id")}
        if all(provided.values()):
            identity = await run_in_threadpool(
                scope.require_case,
                provided["institute_id"],
                provided["patient_id"],
                provided["visit_id"],
            )
            if record_id != identity["visit_id"]:
                raise HTTPException(403, "病历路径与三坐标不符")
        else:
            identity = await run_in_threadpool(resolve_record_identity, scope, record_id)
        for key, value in identity.items():
            if request.query_params.get(key) and request.query_params[key] != value:
                raise HTTPException(403, "病历三坐标与授权范围不符")
        request.state.doctor_case_identity = identity
        return

    if is_dept_scope:
        raise HTTPException(403, "科室质控员/科室主任仅可只读查看本科室病历与质控结果")
    # 未接入逐病历授权的全院统计、旧缓存、客户样本和通用表导出不向医生放行。
    raise HTTPException(403, "当前入口未开放医生个人病历范围，请从病历池或本人待办进入")


enforce_case_access_scope = enforce_doctor_case_access
