"""MDT 准备只开放给具备临床职责的账号，兼任管理角色不能扩大权限。"""

from dataclasses import dataclass
import json
import os
import re
from pathlib import Path
from typing import Any, Mapping

from fastapi import HTTPException, Request

from ...core.demo_policy import is_demo_business_full_access

ROOT = "/api/v1/mdt-materials"
PREPARE_PATH = ROOT + "/prepare"
_IDENTIFIER = r"[A-Za-z0-9_-]{1,128}"
_MATERIAL_ID = r"(?!(?:prepare|jobs|suggestions)(?:/|$))" + _IDENTIFIER
AUTHOR_ROLES = frozenset({"doctor", "dept_director"})


@dataclass(frozen=True)
class DemoMdtCaseScope:
    """仅用于后端可信全业务演示账号的 MDT 机构级隔离范围（严格校验证明与跨机构边界）。"""

    actor: Mapping[str, Any]
    institute_id: str | None
    department: str

    def require_case(self, institute_id: str, patient_id: str, visit_id: str) -> dict[str, str]:
        from ..clinical_demo_ward.clock import get_demo_context

        iid = str(institute_id or "").strip()
        pid = str(patient_id or "").strip()
        vid = str(visit_id or "").strip()
        if not (iid and pid and vid):
            raise HTTPException(422, "病例三键不完整")
        demo_ctx = get_demo_context()
        if demo_ctx is not None:
            if (iid, pid, vid) not in demo_ctx.allowed_cases:
                raise HTTPException(403, "病例不在当前临床演示病区授权范围内")
            return {"institute_id": iid, "patient_id": pid, "visit_id": vid}
        if self.institute_id is not None and iid != self.institute_id:
            from ..medical_records.detail_service import enforce_institute_access
            from ..ordinary_case_owner import verified_current_institute

            try:
                enforce_institute_access(self.institute_id, iid, visit_id=vid, patient_id=pid)
            except HTTPException as exc:
                if exc.status_code != 403:
                    raise
                verified_current_institute(self.actor, self.institute_id, iid, pid, vid)
        return {"institute_id": iid, "patient_id": pid, "visit_id": vid}


def resolve_demo_mdt_scope(user: Mapping[str, Any]) -> DemoMdtCaseScope | None:
    if not is_demo_business_full_access(user):
        return None
    from ..medical_records.detail_service import inspect_institute_scope

    resolved = inspect_institute_scope(dict(user))
    if resolved.kind == "missing":
        return None
    dept = str(user.get("department") or "").strip()
    return DemoMdtCaseScope(
        actor=dict(user),
        institute_id=resolved.institute_id if resolved.kind == "institute" else None,
        department=dept,
    )


_EXPLICIT_DISABLED_VALUES = frozenset({"0", "false", "no", "off", "disabled"})


def _is_explicitly_disabled(env_name: str) -> bool:
    raw = os.getenv(env_name)
    return raw is not None and raw.strip().lower() in _EXPLICIT_DISABLED_VALUES


def enabled() -> bool:
    """MDT 随正式业务授权与账号权限默认开放；仅在显式配置禁用值时关闭。"""
    return not _is_explicitly_disabled("MEDQC_MDT_ENABLED") and not _is_explicitly_disabled(
        "MEDQC_MDT_PREPARE_ENABLED"
    )


def generation_enabled() -> bool:
    return enabled() and not _is_explicitly_disabled("MEDQC_MDT_GENERATION_ENABLED")


def review_enabled() -> bool:
    return generation_enabled() and not _is_explicitly_disabled("MEDQC_MDT_REVIEW_ENABLED")


def export_enabled() -> bool:
    return review_enabled() and not _is_explicitly_disabled("MEDQC_MDT_EXPORT_ENABLED")


def _unique_sites(pairs):
    sites = dict(pairs)
    if len(sites) != len(pairs):
        raise ValueError("duplicate institute")
    return sites


def history_only(scope) -> bool:
    """默认不再要求额外灰度配置（由产品授权、账号角色与机构范围统一控制）。
    若现场显式配置了 MEDQC_MDT_ROLLOUT（如 "{}" 或院科白名单），继续保留其严格禁用/只读语义。
    """
    if not scope:
        return True
    raw_policy = os.getenv("MEDQC_MDT_ROLLOUT")
    if raw_policy is None or not raw_policy.strip():
        return False
    try:
        policy = raw_policy.strip()
        if policy.startswith("@"):
            # API 和独立 worker 可挂载同一份只读配置。逐次读取，故障时不能复用旧的放行结果。
            path = Path(policy[1:])
            if not path.is_absolute():
                return True
            policy = path.read_text(encoding="utf-8")
        sites = json.loads(policy, object_pairs_hook=_unique_sites)
    except (OSError, ValueError, RecursionError):
        return True
    if not isinstance(sites, dict):
        return True
    for site, departments in sites.items():
        if (
            not site.strip()
            or site != site.strip()
            or site == "*"
            or not isinstance(departments, list)
            or any(not isinstance(d, str) or not d.strip() or d != d.strip() for d in departments)
            or ("*" in departments and departments != ["*"])
        ):
            return True
    if not scope.institute_id:
        return True
    allowed = sites.get(scope.institute_id, [])
    if isinstance(scope, DemoMdtCaseScope):
        if allowed == ["*"]:
            return False
        return not scope.department or scope.department not in allowed
    if not scope.department:
        return True
    return allowed != ["*"] and scope.department not in allowed


def require_active(scope) -> None:
    if not generation_enabled() or history_only(scope):
        raise HTTPException(403, "MDT 已停用，仅允许查看历史材料")


def reauthorize(actor_id, case, *, director=False, history_read=False):
    """慢操作之后用持久授权重查，不能沿用请求开始时的账号范围。"""
    from ...core.demo_policy import can_use_clinical_demo_ward
    from ..clinical_demo_ward.clock import get_demo_context
    from ..doctor_case_scope import DepartmentCaseScope, resolve_case_access_scope

    demo_ctx = get_demo_context()
    if demo_ctx is not None:
        from ..auth_store import resolve_user_by_subject

        user = resolve_user_by_subject(actor_id)
        if (
            user is None
            or not user.get("is_active", True)
            or not can_use_clinical_demo_ward(user)
        ):
            raise HTTPException(403, "当前账号已无临床演示病区权限")
        tri = (
            str(case.get("institute_id") or "").strip(),
            str(case.get("patient_id") or "").strip(),
            str(case.get("visit_id") or "").strip(),
        )
        if tri not in demo_ctx.allowed_cases:
            raise HTTPException(403, "病例不在当前临床演示病区授权范围内")
        return DemoMdtCaseScope(
            actor=dict(user),
            institute_id=None,
            department=str(user.get("department") or "").strip(),
        )

    scope = resolve_case_access_scope(actor_id, clinical_author_only=True)
    if scope is None:
        from ..auth_store import resolve_user_by_subject

        user = resolve_user_by_subject(actor_id)
        if user is not None and is_demo_business_full_access(user):
            scope = resolve_demo_mdt_scope(user)
    if scope is None or (
        director and not isinstance(scope, (DepartmentCaseScope, DemoMdtCaseScope))
    ):
        raise HTTPException(403, "无权访问此病例的 MDT 材料")
    scope.require_case(**case)
    if not history_read:
        require_active(scope)
    return scope


def is_export(request: Request) -> bool:
    return request.method == "GET" and bool(re.fullmatch(f"{ROOT}/{_MATERIAL_ID}/export", request.url.path))


def is_review(request: Request) -> bool:
    action = {
        "GET": "(?:evidence|replay-comparison)",
        "PATCH": "blocks/" + _IDENTIFIER,
        "POST": "(?:alerts/acknowledge|sections/confirm|review|archive)",
    }.get(request.method)
    return bool(action and re.fullmatch(f"{ROOT}/{_MATERIAL_ID}/{action}", request.url.path))


def is_generation(request: Request) -> bool:
    path = request.url.path
    if request.method == "POST":
        return path in {ROOT, ROOT + "/suggestions"}
    return request.method == "GET" and (
        path == ROOT or bool(re.fullmatch(f"{ROOT}/(?:jobs/{_IDENTIFIER}|{_MATERIAL_ID})", path))
    )


def is_material_request(request: Request) -> bool:
    return is_prepare(request) or is_generation(request) or is_review(request) or is_export(request)


def is_prepare(request: Request) -> bool:
    return request.method == "GET" and request.url.path == PREPARE_PATH


def require_open_route(request: Request) -> None:
    if not (
        (is_prepare(request) and enabled())
        or (is_generation(request) and generation_enabled())
        or (is_review(request) and review_enabled())
        or (is_export(request) and export_enabled())
    ):
        raise HTTPException(404, "未开放 MDT 材料入口")


def authorize(request: Request, user: dict, identity: dict[str, str]) -> set[str]:
    from ...core.demo_policy import can_use_clinical_demo_ward
    from ..doctor_case_scope import get_case_access_scope
    from ..medical_records.detail_service import _normalize_user_roles

    require_open_route(request)
    if any(request.query_params.getlist(k) != [v] for k, v in identity.items()):
        raise HTTPException(422, "病例三键不一致")
    roles = _normalize_user_roles(user)
    demo_ctx = getattr(request.state, "demo_ward_context", None)
    if demo_ctx is not None:
        if not can_use_clinical_demo_ward(user):
            raise HTTPException(403, "当前账号无权在演示病区准备 MDT 材料")
        tri = (
            str(identity.get("institute_id") or "").strip(),
            str(identity.get("patient_id") or "").strip(),
            str(identity.get("visit_id") or "").strip(),
        )
        if tri not in demo_ctx.allowed_cases:
            raise HTTPException(403, "病例不在当前临床演示病区授权范围内")
        return roles
    scope = get_case_access_scope(request)
    is_demo_mdt = is_demo_business_full_access(user) and isinstance(scope, DemoMdtCaseScope)
    if (not (roles & AUTHOR_ROLES) and not is_demo_mdt) or scope is None:
        raise HTTPException(403, "无权准备此病例的 MDT 材料")
    scope.require_case(**identity)
    if request.method != "GET" or is_review(request) or is_export(request):
        require_active(scope)
    return roles
