"""会话内标准出院记录。各入口均先核验病例，自检和审核重取材料且不重跑模型。"""
from hmac import compare_digest
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from ..core.response import success_response
from ..core.security import get_current_user, require_roles
from ..services.discharge_record_gen.draft import prepare
from ..services.discharge_record_gen.export import export_review
from ..services.discharge_record_gen.qwen import compose_qwen, QwenModel
from ..services.discharge_record_gen.selector import select_facts
from ..services.discharge_record_gen.sources import load_material
from ..services.discharge_record_gen.style_extractor import (
    DEFAULT_EXTRACTOR_MODEL,
    extract_department_style,
)
from ..services.discharge_record_gen.style_guard import StyleValidationError
from ..services.discharge_record_gen.style_store import (
    RevisionConflictError,
    delete_department_profile,
    get_style_catalog,
    save_default_profile,
    upsert_department_profile,
)
from ..services.discharge_record_gen.verification import preflight
from ..services.doctor_case_scope import DoctorCaseScope, get_case_access_scope
from ..services.medical_records.detail_service import inspect_institute_scope
from ..services.qc_workspace.result_role_projection import is_restricted_demo_account
from .patient_panorama import _resolve_authorized_tri_key

router = APIRouter(prefix="/api/v1/discharge-records", tags=["出院记录起草"])
Coordinate = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    institute_id: Coordinate
    patient_id: Coordinate
    visit_id: Coordinate


class Generate(Case):
    model: QwenModel | None = None


class Check(Case):
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    values: dict[str, Annotated[str, Field(max_length=20000)]] = Field(max_length=7)
    medication_decision: Literal["pending", "verify", "none"] = "pending"
    none_reason: str = Field(default="", max_length=300)


class Review(Check):
    confirmed: Literal[True]
    check_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    acknowledged: list[Annotated[str, Field(max_length=40)]] = Field(max_length=500)


def _read(request, user, payload):
    identity = {k: getattr(payload, k) for k in ("institute_id", "patient_id", "visit_id")}
    _, _, _, roles = _resolve_authorized_tri_key(request, user, **identity)
    if roles.intersection({"admin", "super_admin"}):
        institute = inspect_institute_scope(user)
        if institute.kind != "global" and institute.institute_id != payload.institute_id:
            raise HTTPException(403, "无权访问该院区病历")
    scope = get_case_access_scope(request)
    if scope is None and not roles.intersection({"admin", "super_admin", "qc_manager", "sync_admin"}):
        raise HTTPException(403, "无法核验当前病例范围")
    can_review = "doctor" in roles and isinstance(scope, DoctorCaseScope)
    if isinstance(payload, Check) and not can_review:
        raise HTTPException(403, "仅限本人名下病历的主管医生审核")
    try:
        material = load_material(identity)
        return material, prepare(material), can_review
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "当前病历材料读取失败，请稍后重试") from None


@router.post("/generate")
async def generate(request: Request, response: Response, payload: Generate, user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    material, draft, can_review = await run_in_threadpool(_read, request, user, payload)
    if payload.model:
        data = await compose_qwen(material, draft, payload.model)
        return success_response({**data, "can_review": can_review})
    selection, status = await select_facts(material, draft)
    return success_response({**draft.render(selection), "method": status, "can_review": can_review})


def _check(request, user, payload):
    _, draft, _ = _read(request, user, payload)
    if draft.meta["version"] != payload.version:
        raise HTTPException(409, "病例材料已变化，请重新生成并核对")
    return draft, preflight(draft, payload, user["id"])


@router.post("/check")
def check(request: Request, response: Response, payload: Check, user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    _, result = _check(request, user, payload)
    return success_response(result)


@router.post("/review")
def review(request: Request, response: Response, payload: Review, user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    draft, result = _check(request, user, payload)
    if result["pending"]:
        return success_response({**result, "issues": [*result["issues"], "请先核定拟稿的出院诊断"]})
    if result["issues"]:
        return success_response(result)
    if not compare_digest(result["check_id"], payload.check_id):
        raise HTTPException(409, "正文或核对内容已变化，请重新运行自检")
    if set(payload.acknowledged) != set(result["tasks"]):
        return success_response({"issues": ["请完成全部定向核对后再审核"]})
    return success_response({"issues": [], "output": export_review(draft.meta, payload.values)})


_STYLE_CONFIG_ROLES = ("admin", "qc_manager", "sync_admin", "super_admin")
_require_style_roles = require_roles(*_STYLE_CONFIG_ROLES)


async def _require_style_config_user(user=Depends(_require_style_roles)) -> dict:
    if is_restricted_demo_account(user):
        raise HTTPException(403, "受限演示账号无权访问科室写法配置")
    return user


class StyleDefaultUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    detail_level: Literal["concise", "standard", "detailed"] = "standard"
    sections: dict[str, str] = Field(default_factory=dict)
    focus_keywords: list[str] = Field(default_factory=list)
    expected_revision: int | None = Field(default=None, ge=0)


class DepartmentStyleUpsert(StyleDefaultUpdate):
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    aliases: list[str] = Field(default_factory=list)
    enabled: bool = True


class StyleExtractRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    department_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    examples: list[str] = Field(min_length=1, max_length=3)
    model: QwenModel = DEFAULT_EXTRACTOR_MODEL


@router.get("/style-profiles")
def list_style_profiles(response: Response, _user=Depends(_require_style_config_user)):
    response.headers["Cache-Control"] = "no-store"
    return success_response(get_style_catalog())


@router.put("/style-profiles/default")
def update_default_style_profile(
    response: Response,
    payload: StyleDefaultUpdate,
    user=Depends(_require_style_config_user),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        catalog = save_default_profile(
            detail_level=payload.detail_level,
            sections=payload.sections,
            focus_keywords=payload.focus_keywords,
            expected_revision=payload.expected_revision,
            updated_by=str(user.get("username") or user.get("id") or "system"),
        )
        return success_response(catalog)
    except StyleValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    except RevisionConflictError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/style-profiles/extract")
async def extract_style_profile(
    response: Response,
    payload: StyleExtractRequest,
    _user=Depends(_require_style_config_user),
):
    response.headers["Cache-Control"] = "no-store"
    result = await extract_department_style(
        department_name=payload.department_name,
        examples=payload.examples,
        model=payload.model,
    )
    return success_response(result)


@router.put("/style-profiles/{profile_key:path}")
def upsert_style_profile(
    profile_key: str,
    response: Response,
    payload: DepartmentStyleUpsert,
    user=Depends(_require_style_config_user),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        catalog = upsert_department_profile(
            profile_key=profile_key,
            display_name=payload.display_name,
            aliases=payload.aliases,
            enabled=payload.enabled,
            detail_level=payload.detail_level,
            sections=payload.sections,
            focus_keywords=payload.focus_keywords,
            expected_revision=payload.expected_revision,
            updated_by=str(user.get("username") or user.get("id") or "system"),
        )
        return success_response(catalog)
    except StyleValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    except RevisionConflictError as exc:
        raise HTTPException(409, str(exc)) from None


@router.delete("/style-profiles/{profile_key:path}")
def remove_style_profile(
    profile_key: str,
    response: Response,
    expected_revision: int | None = Query(default=None, ge=0),
    user=Depends(_require_style_config_user),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        catalog = delete_department_profile(
            profile_key=profile_key,
            expected_revision=expected_revision,
            updated_by=str(user.get("username") or user.get("id") or "system"),
        )
        return success_response(catalog)
    except RevisionConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except KeyError:
        raise HTTPException(404, "未找到该科室写法配置") from None
