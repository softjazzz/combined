"""MDT 准备只开放给具备临床职责的账号，兼任管理角色不能扩大权限。"""

import os

from fastapi import HTTPException, Request

PREPARE_PATH = "/api/v1/mdt-materials/prepare"
AUTHOR_ROLES = frozenset({"doctor", "dept_director"})


def enabled() -> bool:
    return os.getenv("MEDQC_MDT_PREPARE_ENABLED") == "1"


def is_prepare(request: Request) -> bool:
    return request.method == "GET" and request.url.path == PREPARE_PATH


def authorize(request: Request, user: dict, identity: dict[str, str]) -> set[str]:
    from ..doctor_case_scope import get_case_access_scope
    from ..medical_records.detail_service import _normalize_user_roles

    if not enabled():
        raise HTTPException(404, "未开放 MDT 材料准备")
    roles = _normalize_user_roles(user)
    scope = get_case_access_scope(request)
    if not roles & AUTHOR_ROLES or scope is None:
        raise HTTPException(403, "无权准备此病例的 MDT 材料")
    scope.require_case(**identity)
    return roles
