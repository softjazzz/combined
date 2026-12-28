"""AI 管床助手 V1.1 权限、临床数据源归一化与病例作用域护栏（fail-closed）。

权限红线：
- 允许个人写操作（状态/备忘/待办/水位线/今日病程起草）：
  `doctor`、`dept_director`、`admin`、`qc_manager`、`super_admin`、`sync_admin`
  （功能演示账号 `is_demo_business_full_access` 自动纳入，按 `actor_id` 隔离，不触发 `require_non_demo_mutation`）。
- 严格拒绝写入（HTTP 403）：`dept_qc`、`qc_staff`、`coder`、`reviewer`。
- 严格拒绝读/写（HTTP 403）：纯 `qc_staff`、`coder`、`reviewer`。
- `dept_qc` 仅允许在本科室范围内只读查看速览/新动态/工作清单，严禁个人写入（403）。
- `qc_staff + doctor` 兼任强制走 `resolve_saved_result_doctor_scope`（`ignore_qc_staff_management=True`），
  严禁借 `qc_staff` 身份绕过本人名下病例隔离。
- 所有非全院管理角色未取得有效病例范围时一律 fail-closed 返回 403。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from fastapi import HTTPException, Request
from sqlalchemy import inspect as sa_inspect, text as sql_text

from ...core.demo_policy import (
    extract_normalized_roles,
    is_demo_business_full_access,
)
from ...core.roles import DEPARTMENT_READONLY_ROLES
from ...database import clinical_connection
from ..doctor_case_scope import (
    DepartmentCaseScope,
    DoctorCaseScope,
    get_case_access_scope,
    get_doctor_case_scope,
    is_department_case_scope,
    resolve_department_case_scope,
    resolve_doctor_case_scope,
    resolve_saved_result_department_scope,
    resolve_saved_result_doctor_scope,
    resolve_strict_doctor_case_scope,
)
from ..medical_records.detail_service import (
    enforce_institute_access,
    inspect_institute_scope,
)

WARD_WRITE_ROLES = frozenset(
    {
        "doctor",
        "dept_director",
        "admin",
        "qc_manager",
        "super_admin",
        "sync_admin",
    }
)
WARD_READ_ROLES = WARD_WRITE_ROLES | frozenset({"dept_qc"})
WARD_FULL_MGMT_ROLES = frozenset({"admin", "qc_manager", "super_admin", "sync_admin"})
_VALID_SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")


def normalize_clinical_source_id(value: str | None) -> str:
    """将临床数据源标识归一化为稳定字符串，空值时从当前上下文推断。"""
    raw = str(value or "").strip().lower()
    if not raw:
        selection = clinical_connection.current_selection()
        if isinstance(selection, Mapping) and str(selection.get("id") or "").strip():
            raw = str(selection.get("id") or "").strip().lower()
        else:
            raw = "independent_cdm" if clinical_connection.configured() else "legacy_pg"
    if not _VALID_SOURCE_ID_RE.fullmatch(raw):
        raise HTTPException(status_code=422, detail="invalid_clinical_source_id")
    return raw


def resolve_request_clinical_source_id(
    request: Request | None,
    explicit: str | None = None,
) -> str:
    """以中间件绑定的 `request.state.clinical_source['id']` 为唯一权威来源，显式冲突一律 422。
    演示模式下统一返回隔离态命名空间 `demo:<mode>:<ward_id>`，严禁混写正式库状态。
    """
    from ..clinical_demo_ward.clock import DEMO_SOURCE_IDS, get_demo_context, is_demo_source_id

    demo_ctx = get_demo_context()
    if demo_ctx is None and request is not None:
        state = getattr(request, "state", None)
        demo_ctx = getattr(state, "demo_ward_context", None) if state is not None else None

    explicit_clean = str(explicit or "").strip().lower()
    if explicit_clean == "default":
        explicit_clean = ""

    if demo_ctx is not None:
        if explicit_clean and explicit_clean not in {demo_ctx.source_id, demo_ctx.state_source_id}:
            raise HTTPException(status_code=422, detail="clinical_source_selection_conflict")
        return normalize_clinical_source_id(demo_ctx.state_source_id)

    if explicit_clean and (explicit_clean in DEMO_SOURCE_IDS or is_demo_source_id(explicit_clean)):
        raise HTTPException(status_code=403, detail="clinical_demo_ward_context_required")

    header = ""
    query = ""
    state_id = ""
    if request is not None:
        headers = getattr(request, "headers", None)
        if headers is not None:
            header = str(headers.get("x-clinical-source") or "").strip().lower()
        query_params = getattr(request, "query_params", None)
        if query_params is not None:
            query = str(query_params.get("source_id") or "").strip().lower()
        state = getattr(request, "state", None)
        state_src = getattr(state, "clinical_source", None) if state is not None else None
        if isinstance(state_src, Mapping):
            state_id = str(state_src.get("id") or "").strip().lower()

    if header and query and header != query:
        raise HTTPException(status_code=422, detail="clinical_source_selection_conflict")

    req_choice = header or query
    if state_id:
        if req_choice and req_choice != state_id:
            raise HTTPException(status_code=422, detail="clinical_source_selection_conflict")
        if explicit_clean and explicit_clean != state_id:
            raise HTTPException(status_code=422, detail="clinical_source_selection_conflict")
        return normalize_clinical_source_id(state_id)

    ctx_selection = clinical_connection.current_selection()
    ctx_id = (
        str(ctx_selection.get("id") or "").strip().lower()
        if isinstance(ctx_selection, Mapping)
        else ""
    )
    if explicit_clean and req_choice and explicit_clean != req_choice:
        raise HTTPException(status_code=422, detail="clinical_source_selection_conflict")
    if ctx_id:
        if req_choice and req_choice != ctx_id:
            raise HTTPException(status_code=422, detail="clinical_source_selection_conflict")
        if explicit_clean and explicit_clean != ctx_id:
            raise HTTPException(status_code=422, detail="clinical_source_selection_conflict")
        return normalize_clinical_source_id(ctx_id)

    chosen = explicit_clean or req_choice or None
    return normalize_clinical_source_id(chosen)


def resolve_ward_assistant_actor(
    current_user: Mapping[str, Any],
    *,
    require_write: bool = True,
) -> dict[str, Any]:
    """校验 AI 管床助手角色与机构范围，返回可信主体上下文（fail-closed）。"""
    if not isinstance(current_user, Mapping):
        raise HTTPException(status_code=401, detail="Authentication required")

    actor_id = str(current_user.get("id") or current_user.get("user_id") or "").strip()
    if not actor_id:
        raise HTTPException(status_code=403, detail="缺少可信账号身份")

    roles = extract_normalized_roles(current_user)
    is_demo_full = is_demo_business_full_access(current_user)

    if require_write:
        if not (roles & WARD_WRITE_ROLES) and not is_demo_full:
            if "dept_qc" in roles:
                raise HTTPException(
                    status_code=403,
                    detail="科室质控员仅可只读查看本科室信息，无权执行管床助手个人写入操作",
                )
            raise HTTPException(status_code=403, detail="当前角色无权执行管床助手写操作")
    else:
        if not (roles & WARD_READ_ROLES) and not is_demo_full:
            raise HTTPException(status_code=403, detail="当前角色无权使用 AI 管床助手")

    is_full_mgmt = bool(roles & WARD_FULL_MGMT_ROLES) or is_demo_full
    if require_write:
        # 写操作仅 dept_director（或全院管理角色）享有科室范围；dept_qc + doctor 兼任必须收窄至个人医生范围
        is_dept_scoped = (not is_full_mgmt) and ("dept_director" in roles)
    else:
        is_dept_scoped = (not is_full_mgmt) and bool(roles & DEPARTMENT_READONLY_ROLES)
    is_doctor_scoped = (
        not is_full_mgmt
        and not is_dept_scoped
        and "doctor" in roles
    )

    from ..clinical_demo_ward.clock import get_demo_context

    demo_ctx = get_demo_context()
    if demo_ctx is not None:
        from ...core.demo_policy import can_use_clinical_demo_ward

        if not can_use_clinical_demo_ward(current_user):
            raise HTTPException(status_code=403, detail="当前账号无权访问临床演示病区")
        return {
            "actor_id": actor_id,
            "roles": roles,
            "is_demo_full_access": True,
            "is_full_mgmt": True,
            "is_dept_scoped": False,
            "is_doctor_scoped": False,
            "is_global_institute": True,
            "institute_id": "",
            "scope_title": "临床演示病区 · 演示数据",
            "can_write": True,
            "display_name": str(
                current_user.get("display_name")
                or current_user.get("name")
                or current_user.get("username")
                or ""
            ).strip(),
            "department": str(current_user.get("department") or "").strip(),
        }

    inst_scope_info = inspect_institute_scope(dict(current_user))
    is_global_institute = inst_scope_info.kind == "global"
    institute_id = ""
    if not is_global_institute:
        if inst_scope_info.kind != "institute" or not str(inst_scope_info.institute_id or "").strip():
            raise HTTPException(status_code=403, detail="账号缺少可信机构范围")
        institute_id = str(inst_scope_info.institute_id).strip()

    if is_doctor_scoped:
        scope_title = "我的在院患者"
    elif is_dept_scoped:
        scope_title = "科室在院患者"
    else:
        scope_title = "在院患者速览"

    return {
        "actor_id": actor_id,
        "roles": roles,
        "is_demo_full_access": is_demo_full,
        "is_full_mgmt": is_full_mgmt,
        "is_dept_scoped": is_dept_scoped,
        "is_doctor_scoped": is_doctor_scoped,
        "is_global_institute": is_global_institute,
        "institute_id": institute_id,
        "scope_title": scope_title,
        "can_write": bool(roles & WARD_WRITE_ROLES) or is_demo_full,
        "display_name": str(
            current_user.get("display_name")
            or current_user.get("name")
            or current_user.get("username")
            or ""
        ).strip(),
        "department": str(current_user.get("department") or "").strip(),
    }


def resolve_ward_case_scope(
    request: Request | None,
    current_user: Mapping[str, Any],
    actor: Mapping[str, Any] | None = None,
    *,
    require_write: bool = False,
) -> DepartmentCaseScope | DoctorCaseScope | None:
    """解析受限病例作用域（管理角色返回 None；非管理角色拿不到 scope 时 fail-closed 403）。"""
    resolved_actor = actor or resolve_ward_assistant_actor(
        current_user, require_write=require_write
    )
    if resolved_actor["is_full_mgmt"]:
        return None

    case_scope = None
    if request is not None:
        case_scope = get_case_access_scope(request) or get_doctor_case_scope(request)

    roles = set(resolved_actor["roles"])
    uid = str(resolved_actor["actor_id"])

    # 兼任写防放大：若当前应受限于医生个人范围（例如 dept_qc + doctor 写操作），绝不沿用中间件残留的科室范围
    if (
        case_scope is not None
        and resolved_actor["is_doctor_scoped"]
        and is_department_case_scope(case_scope)
    ):
        case_scope = None

    if case_scope is None:
        if resolved_actor["is_dept_scoped"]:
            if "qc_staff" in roles:
                case_scope = resolve_saved_result_department_scope(uid)
            else:
                case_scope = resolve_department_case_scope(uid)
        elif resolved_actor["is_doctor_scoped"]:
            if "dept_qc" in roles:
                case_scope = resolve_strict_doctor_case_scope(uid)
            elif "qc_staff" in roles:
                case_scope = resolve_saved_result_doctor_scope(uid)
            else:
                case_scope = resolve_doctor_case_scope(uid)

    if case_scope is None:
        raise HTTPException(status_code=403, detail="未取得可信病历访问范围")

    # 兼任防御：医生写范围不得退化为科室范围；科室角色必须是科室范围
    if resolved_actor["is_doctor_scoped"] and is_department_case_scope(case_scope):
        raise HTTPException(status_code=403, detail="医生写操作必须限定在本人名下病例范围")
    if resolved_actor["is_dept_scoped"] and not is_department_case_scope(case_scope):
        raise HTTPException(status_code=403, detail="科室病历访问范围无效")

    return case_scope


def _enforce_case_institute_access(
    current_user: Mapping[str, Any],
    inst_scope: str,
    target_institute_id: str,
    *,
    patient_id: str,
    visit_id: str,
) -> None:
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
    try:
        from ..ordinary_case_owner import verified_current_institute

        verified_current_institute(
            current_user,
            inst_scope,
            target_institute_id,
            patient_id,
            visit_id,
        )
        return
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=403, detail="无权访问其他机构病历数据") from None


def authorize_ward_case(
    request: Request,
    current_user: Mapping[str, Any],
    *,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    require_write: bool = True,
) -> tuple[str, str, str, str]:
    """对单病例执行角色 + 机构 + 医生/科室作用域核验（fail-closed），返回 (actor_id, institute_id, patient_id, visit_id)。"""
    actor = resolve_ward_assistant_actor(current_user, require_write=require_write)

    iid = str(institute_id or "").strip()
    pid = str(patient_id or "").strip()
    vid = str(visit_id or "").strip()
    if not (iid and pid and vid):
        raise HTTPException(
            status_code=400,
            detail="缺少完整病例三坐标 (institute_id, patient_id, visit_id)",
        )
    if (
        str(institute_id) != iid
        or str(patient_id) != pid
        or str(visit_id) != vid
    ):
        raise HTTPException(status_code=403, detail="病历三坐标参数包含非法空白字符")

    from ..clinical_demo_ward.clock import get_demo_context

    demo_ctx = get_demo_context()
    if demo_ctx is not None:
        if (iid, pid, vid) not in demo_ctx.allowed_cases:
            raise HTTPException(
                status_code=403,
                detail="病例不在当前临床演示病区授权范围内",
            )
        return actor["actor_id"], iid, pid, vid

    if not actor["is_global_institute"] and actor["institute_id"]:
        _enforce_case_institute_access(
            current_user,
            actor["institute_id"],
            iid,
            patient_id=pid,
            visit_id=vid,
        )

    case_scope = resolve_ward_case_scope(
        request,
        current_user,
        actor,
        require_write=require_write,
    )
    if case_scope is not None:
        case_scope.require_case(iid, pid, vid)

    return actor["actor_id"], iid, pid, vid


def _normalize_dept_text(value: Any) -> str:
    raw = str(value or "").replace("\u3000", " ").replace("\t", " ").strip()
    return raw.replace("(", "（").replace(")", "）")


def _resolve_case_department_from_engine(
    engine: Any,
    institute_id: str,
    patient_id: str,
    visit_id: str,
) -> str | None:
    """在显式传入合成引擎时，按三坐标查询病例唯一归属科室（不以在院状态替代授权范围）。"""
    if engine is None:
        return None
    is_pg = getattr(getattr(engine, "dialect", None), "name", "") == "postgresql"
    try:
        from ..clinical_read import clinical_read_schema, clinical_table_sql, filter_pg_readable_columns
        schema = clinical_read_schema()
        with engine.connect() as conn:
            # 与独立 CDM 病历目录（include_frontpage=False）及在院登记口径一致：优先以当前住院登记/出院记录判定科室，
            # 避免患者转科后陈旧病案首页（mr）覆盖在院登记科室造成速览与 /todos 授权口径分裂
            for tbl, dept_cols in (
                ("inpat_registration", ("discharge_dept_name", "admission_dept_name", "dept_name")),
                ("discharge_record", ("dept_name",)),
                ("admission_record", ("dept_name",)),
                ("mr", ("discharge_dept_name", "admission_dept_name")),
            ):
                candidates = ("institute_id", "patient_id", "visit_id", *dept_cols)
                if is_pg:
                    avail = filter_pg_readable_columns(conn, schema or "public", tbl, candidates)
                else:
                    insp = sa_inspect(conn)
                    if not insp.has_table(tbl):
                        avail = []
                    else:
                        existing = {c["name"] for c in insp.get_columns(tbl)}
                        avail = [c for c in candidates if c in existing]
                usable_dept_cols = [c for c in dept_cols if c in avail]
                if not {"institute_id", "patient_id", "visit_id"}.issubset(avail) or not usable_dept_cols:
                    continue
                table_sql = clinical_table_sql(tbl) if is_pg else tbl
                rows = conn.execute(
                    sql_text(
                        f"SELECT {', '.join(usable_dept_cols)} FROM {table_sql} "
                        "WHERE institute_id = :iid AND patient_id = :pid AND visit_id = :vid"
                    ),
                    {"iid": institute_id, "pid": patient_id, "vid": visit_id},
                ).mappings().all()
                depts = set()
                for row in rows:
                    for col in usable_dept_cols:
                        val = _normalize_dept_text(row.get(col))
                        if val:
                            depts.add(val)
                            break
                if len(depts) == 1:
                    return next(iter(depts))
                if len(depts) > 1:
                    return None
    except Exception:
        return None
    return None


def build_case_authorizer(
    *,
    case_scope: DepartmentCaseScope | DoctorCaseScope | None,
    actor: Mapping[str, Any] | None = None,
    engine: Any = None,
) -> Callable[[str, str, str], bool]:
    """构造带三坐标结果缓存的授权判断函数（使用当前 case_scope 核验，严禁以在院列表替代授权范围）。"""
    cache: dict[tuple[str, str, str], bool] = {}
    actor_global = bool(actor.get("is_global_institute")) if isinstance(actor, Mapping) else True
    actor_inst = str(actor.get("institute_id") or "").strip() if isinstance(actor, Mapping) else ""

    def _is_authorized(institute_id: str, patient_id: str, visit_id: str) -> bool:
        iid = str(institute_id or "").strip()
        pid = str(patient_id or "").strip()
        vid = str(visit_id or "").strip()
        if not (iid and pid and vid):
            return False
        tri = (iid, pid, vid)
        cached = cache.get(tri)
        if cached is not None:
            return cached

        if not actor_global and actor_inst and iid != actor_inst:
            cache[tri] = False
            return False

        if case_scope is None:
            cache[tri] = True
            return True

        if is_department_case_scope(case_scope) and engine is not None:
            if iid != str(getattr(case_scope, "institute_id", "") or "").strip():
                cache[tri] = False
                return False
            case_dept = _resolve_case_department_from_engine(engine, iid, pid, vid)
            expected = _normalize_dept_text(case_scope.normalized_department())
            allowed = bool(case_dept and expected and case_dept == expected)
            cache[tri] = allowed
            return allowed

        try:
            case_scope.require_case(iid, pid, vid)
            cache[tri] = True
            return True
        except HTTPException as exc:
            if exc.status_code == 403:
                cache[tri] = False
                return False
            raise

    return _is_authorized


__all__ = [
    "WARD_FULL_MGMT_ROLES",
    "WARD_READ_ROLES",
    "WARD_WRITE_ROLES",
    "authorize_ward_case",
    "build_case_authorizer",
    "normalize_clinical_source_id",
    "resolve_request_clinical_source_id",
    "resolve_ward_assistant_actor",
    "resolve_ward_case_scope",
]
