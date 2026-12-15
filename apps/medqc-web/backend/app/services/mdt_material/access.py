"""MDT 准备只开放给具备临床职责的账号，兼任管理角色不能扩大权限。"""

import os
import re

from fastapi import HTTPException, Request

ROOT = "/api/v1/mdt-materials"
PREPARE_PATH = ROOT + "/prepare"
AUTHOR_ROLES = frozenset({"doctor", "dept_director"})


def enabled() -> bool:
    return os.getenv("MEDQC_MDT_PREPARE_ENABLED") == "1"


def generation_enabled() -> bool:
    return enabled() and os.getenv("MEDQC_MDT_GENERATION_ENABLED") == "1"


def review_enabled() -> bool:
    return generation_enabled() and os.getenv("MEDQC_MDT_REVIEW_ENABLED") == "1"


def export_enabled() -> bool:
    return review_enabled() and os.getenv("MEDQC_MDT_EXPORT_ENABLED") == "1"


def is_export(request: Request) -> bool:
    return request.method == "GET" and bool(
        re.fullmatch(ROOT + r"/[A-Za-z0-9_-]{1,128}/export", request.url.path)
    )


def is_review(request: Request) -> bool:
    identifier = r"[A-Za-z0-9_-]{1,128}"
    action = {
        "GET": "(?:evidence|replay-comparison)",
        "PATCH": "blocks/" + identifier,
        "POST": "(?:alerts/acknowledge|review|archive)",
    }.get(request.method)
    return bool(action and re.fullmatch(f"{ROOT}/{identifier}/{action}", request.url.path))


def is_generation(request: Request) -> bool:
    path = request.url.path
    if request.method == "POST":
        return path in {ROOT, ROOT + "/suggestions"}
    return (
        request.method == "GET"
        and path != PREPARE_PATH
        and (path == ROOT or bool(re.fullmatch(ROOT + r"/(?:jobs/)?[A-Za-z0-9_-]{1,128}", path)))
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
    if not roles & AUTHOR_ROLES or scope is None:
        raise HTTPException(403, "无权准备此病例的 MDT 材料")
    scope.require_case(**identity)
    return roles
