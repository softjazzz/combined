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
        iid = str(institute_id or "").strip()
        pid = str(patient_id or "").strip()
        vid = str(visit_id or "").strip()
        if not (iid and pid and vid):
            raise HTTPException(422, "病例三键不完整")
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
    dept = str(user.get("department") or "").strip() or "*"
    return DemoMdtCaseScope(
        actor=dict(user),
        institute_id=resolved.institute_id if resolved.kind == "institute" else None,
        department=dept,
    )


def enabled() -> bool:
    return os.getenv("MEDQC_MDT_PREPARE_ENABLED") == "1"


def generation_enabled() -> bool:
    return enabled() and os.getenv("MEDQC_MDT_GENERATION_ENABLED") == "1"


def review_enabled() -> bool:
    return generation_enabled() and os.getenv("MEDQC_MDT_REVIEW_ENABLED") == "1"


def export_enabled() -> bool:
    return review_enabled() and os.getenv("MEDQC_MDT_EXPORT_ENABLED") == "1"


def _unique_sites(pairs):
    sites = dict(pairs)
    if len(sites) != len(pairs):
        raise ValueError("duplicate institute")
    return sites


def history_only(scope) -> bool:
    """灰度范围只认持久账号的授权机构和科室。没有明确放行时保留历史只读。"""
    try:
        policy = os.getenv("MEDQC_MDT_ROLLOUT", "{}")
        if policy.startswith("@"):
            # API 和独立 worker 可挂载同一份只读配置。逐次读取，故障时不能复用旧的放行结果。
            path = Path(policy[1:])
            if not path.is_absolute():
                return True
            policy = path.read_text(encoding="utf-8")
        sites = json.loads(policy, object_pairs_hook=_unique_sites)
    except (OSError, ValueError, RecursionError):
        return True
    if not isinstance(sites, dict) or not scope:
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
    if isinstance(scope, DemoMdtCaseScope):
        if not sites:
            return True
        if scope.institute_id is None:
            return not any(bool(depts) for depts in sites.values())
        allowed = sites.get(scope.institute_id, [])
        return not bool(allowed)
    if not scope.department or not scope.institute_id:
        return True
    allowed = sites.get(scope.institute_id, [])
    return allowed != ["*"] and scope.department not in allowed


def require_active(scope) -> None:
    if not generation_enabled() or history_only(scope):
        raise HTTPException(403, "MDT 已停用，仅允许查看历史材料")


def reauthorize(actor_id, case, *, director=False, history_read=False):
    """慢操作之后用持久授权重查，不能沿用请求开始时的账号范围。"""
    from ..auth_store import resolve_auth_store_user_by_subject
    from ..doctor_case_scope import DepartmentCaseScope, resolve_case_access_scope

    scope = resolve_case_access_scope(actor_id, clinical_author_only=True)
    if scope is None:
        user = resolve_auth_store_user_by_subject(actor_id)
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
    from ..doctor_case_scope import get_case_access_scope
    from ..medical_records.detail_service import _normalize_user_roles

    require_open_route(request)
    if any(request.query_params.getlist(k) != [v] for k, v in identity.items()):
        raise HTTPException(422, "病例三键不一致")
    roles = _normalize_user_roles(user)
    scope = get_case_access_scope(request)
    is_demo_mdt = is_demo_business_full_access(user) and isinstance(scope, DemoMdtCaseScope)
    if (not (roles & AUTHOR_ROLES) and not is_demo_mdt) or scope is None:
        raise HTTPException(403, "无权准备此病例的 MDT 材料")
    scope.require_case(**identity)
    if request.method != "GET" or is_review(request) or is_export(request):
        require_active(scope)
    return roles
