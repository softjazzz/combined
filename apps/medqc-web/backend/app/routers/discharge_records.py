"""会话内标准出院记录。各入口均先核验病例，自检和审核重取材料且不重跑模型。"""
from datetime import date, datetime
from hmac import compare_digest
import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from ..core.response import success_response
from ..core.security import get_current_user, require_roles
from ..services.discharge_record_gen.draft import TITLES, prepare
from ..services.discharge_record_gen.draft_store import (
    DraftAccessError,
    DraftRevisionConflictError,
    confirm_review_snapshot,
    load_session,
    save_session,
    undo_session,
)
from ..services.discharge_record_gen.export import export_review
from ..services.discharge_record_gen.privacy import evaluate_identity_readiness
from ..services.discharge_record_gen.qwen import compose_qwen, QwenModel
from ..services.discharge_record_gen.revision import (
    affects_medication_confirmation,
    has_core_clinical_documents,
    revise_section,
)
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
    resolve_department_style,
    save_default_profile,
    upsert_department_profile,
)
from ..services.discharge_record_gen.supplements import (
    SupplementCategory,
    SupplementValidationError,
    classify_and_validate_supplements,
)
from ..services.discharge_record_gen.verification import compute_check_id, preflight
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


class SupplementInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supplement_id: str | None = Field(default=None, max_length=64)
    category: Literal[
        "writing_instruction", "pending_intent", "doctor_confirmed_fact", "emr_derived"
    ] = "doctor_confirmed_fact"
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    field_key: Literal[
        "admission_dx", "entry", "course", "discharge_dx", "condition", "advice", "medication"
    ] | None = None
    confirmed_at: str | None = Field(default=None, max_length=64)


class ManualRangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    field_key: str | None = Field(default=None, max_length=32)
    label: str | None = Field(default=None, max_length=64)


class PrepareRequest(Case):
    only_abnormal: bool = False


class LabTrendsRequest(Case):
    only_abnormal: bool = False


class Generate(Case):
    model: QwenModel | None = None
    style_profile_key: str | None = Field(default=None, max_length=64)
    writing_instructions: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    ] = Field(default_factory=list, max_length=10)
    confirmed_supplements: list[SupplementInput] = Field(default_factory=list, max_length=30)
    draft_diagnosis_overrides: dict[
        Literal["admission_dx", "discharge_dx"], Annotated[str, Field(max_length=4000)]
    ] = Field(default_factory=dict)
    confirm_overwrite_existing: bool = False
    expected_revision: int | None = Field(default=None, ge=0)


class ReviseRequest(Case):
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    field_key: Literal[
        "admission_dx", "entry", "course", "discharge_dx", "condition", "advice", "medication"
    ]
    values: dict[str, Annotated[str, Field(max_length=20000)]] = Field(max_length=7)
    instruction: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    selection_start: int | None = Field(default=None, ge=0)
    selection_end: int | None = Field(default=None, ge=0)
    confirmed_supplements: list[SupplementInput] = Field(default_factory=list, max_length=30)
    manual_ranges: list[ManualRangeInput] = Field(default_factory=list, max_length=100)
    model: QwenModel | None = None
    draft_revision: int = Field(default=0, ge=0)


class Check(Case):
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    values: dict[str, Annotated[str, Field(max_length=20000)]] = Field(max_length=7)
    medication_decision: Literal["pending", "verify", "none"] = "pending"
    none_reason: str = Field(default="", max_length=300)
    confirmed_supplements: list[SupplementInput] = Field(default_factory=list, max_length=30)
    draft_revision: int = Field(default=0, ge=0)
    previous_values: dict[str, Annotated[str, Field(max_length=20000)]] | None = None
    changed_field_key: str | None = Field(default=None, max_length=32)


class Review(Check):
    confirmed: Literal[True]
    check_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    acknowledged: list[Annotated[str, Field(max_length=40)]] = Field(max_length=500)


class DraftSessionLoadRequest(Case):
    pass


class DraftSessionSaveRequest(Case):
    expected_revision: int = Field(ge=0)
    material_version: str = Field(default="", max_length=64)
    values: dict[str, Annotated[str, Field(max_length=20000)]] = Field(max_length=7)
    confirmed_supplements: list[SupplementInput] = Field(default_factory=list, max_length=30)
    manual_ranges: dict[str, list[ManualRangeInput]] = Field(default_factory=dict)
    medication_decision: Literal["pending", "verify", "none"] = "pending"
    none_reason: str = Field(default="", max_length=300)
    action: Literal["save", "undo"] = "save"


def _build_coverage(material, draft):
    try:
        from ..services.discharge_record_gen.coverage import build_material_coverage

        return build_material_coverage(material, draft)
    except ModuleNotFoundError:
        return {
            "refreshed_at": "",
            "refresh_mode": "cdm_reread",
            "his_live_sync": {
                "enabled": False,
                "status": "pending_field_validation",
                "label": "从院内系统更新（待现场同步验证，当前仅模拟状态）",
            },
            "inpatient_mode_notice": "",
            "sources": [],
            "summary_warnings": [],
        }


def _build_lab_trends(material, draft, *, only_abnormal: bool = False):
    try:
        from ..services.clinical_lab_trends import build_lab_trends

        return build_lab_trends(
            material.documents,
            admitted_at=draft.meta.get("admission"),
            only_abnormal=only_abnormal,
        )
    except ModuleNotFoundError:
        return {"items": [], "unmerged_notes": [], "total_count": 0, "abnormal_count": 0}


def _resolve_l2_model_runner(material, draft):
    """解析 L2 医学语义执行器：显式关闭返回 None；已启用但初始化或脱敏失败必须返回 fail-closed 失败执行器，严禁静默降级。"""
    try:
        from ..services.discharge_record_gen import draft_qc as draft_qc_mod
    except ModuleNotFoundError:
        return None

    if not draft_qc_mod.is_l2_llm_enabled():
        return None

    try:
        return draft_qc_mod.build_default_l2_model_runner(material, draft)
    except draft_qc_mod.L2ModelInitError as exc:
        return draft_qc_mod.make_failed_l2_model_runner(str(exc), code=exc.code)
    except Exception as exc:
        return draft_qc_mod.make_failed_l2_model_runner(
            f"L2 语义模型初始化异常（{type(exc).__name__}），已保留当前草稿并阻断审核输出，请检查模型配置或稍后重试",
            code="client_init_failed",
        )


def _evaluate_draft_qc(material, draft, values, preflight_result, *, confirmed_supplements=()):
    try:
        from ..services.discharge_record_gen.draft_qc import evaluate_draft_qc

        runner = _resolve_l2_model_runner(material, draft)
        return evaluate_draft_qc(
            material,
            draft,
            values,
            preflight_result,
            confirmed_supplements=confirmed_supplements,
            l2_model_runner=runner,
        )
    except ModuleNotFoundError:
        must_fix = [
            {
                "id": f"l1_{idx}",
                "rule_id": "L1",
                "field_key": "",
                "message": msg,
                "source": "L1",
                "evidence_refs": [],
                "can_ai_fix": False,
            }
            for idx, msg in enumerate(preflight_result.get("issues", ()))
        ]
        targeted = [
            {
                "id": f"task_{key}",
                "task_key": key,
                "rule_id": "L1",
                "field_key": "",
                "message": msg,
                "evidence_refs": [],
                "can_ai_fix": False,
            }
            for key, msg in (preflight_result.get("tasks") or {}).items()
        ]
        return {
            "must_fix": must_fix,
            "targeted_check": targeted,
            "notice_or_unassessed": [],
            "passed_rules": [],
            "stats": {
                "must_fix": len(must_fix),
                "targeted_check": len(targeted),
                "evidence_insufficient": 0,
                "not_at_eval_point": 0,
                "execution_failed": 0,
                "passed": 0,
            },
            "draft_consumed_fingerprint": "",
        }


def _available_styles_for_department(department: str | None) -> dict:
    try:
        active = resolve_department_style(department)
        catalog = get_style_catalog()
        items = [
            {
                "profile_key": "default",
                "display_name": "全院默认",
                "detail_level": (catalog.get("default_profile") or {}).get("detail_level", "standard"),
                "source": "default" if catalog.get("default_profile") else "builtin",
            }
        ]
        for key, cfg in (catalog.get("departments") or {}).items():
            if not cfg.get("enabled", True):
                continue
            items.append({
                "profile_key": key,
                "display_name": str(cfg.get("display_name") or key),
                "detail_level": str(cfg.get("detail_level") or "standard"),
                "source": "department",
            })
        return {
            "active": {
                "profile_key": active.profile_key,
                "display_name": active.display_name,
                "detail_level": active.detail_level,
                "source": active.source,
            },
            "options": items,
        }
    except Exception:
        return {
            "active": {
                "profile_key": "builtin",
                "display_name": "全院默认（内置）",
                "detail_level": "standard",
                "source": "builtin",
            },
            "options": [
                {
                    "profile_key": "builtin",
                    "display_name": "全院默认（内置）",
                    "detail_level": "standard",
                    "source": "builtin",
                }
            ],
        }


def _clean_identity_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _normalize_sex_label(raw: Any) -> str:
    text = _clean_identity_text(raw)
    if not text:
        return ""
    if text in {"1", "M", "m", "male", "Male", "男性"}:
        return "男"
    if text in {"2", "F", "f", "female", "Female", "女性"}:
        return "女"
    return text


def _parse_iso_datetime_or_date(raw: Any) -> datetime | date | None:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, date):
        return raw
    text = _clean_identity_text(raw)
    if not text:
        return None
    normalized = text.replace("T", " ").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(normalized[: len(fmt) + 2].strip(), fmt)
            return parsed if "H" in fmt else parsed.date()
        except ValueError:
            continue
    match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", normalized)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    return None


def _resolve_patient_age(
    reg: dict[str, Any],
    page: dict[str, Any],
    admission: str,
    extra: dict[str, Any] | None = None,
) -> str:
    rows = (reg, page, extra) if extra else (reg, page)
    for row in rows:
        raw_age = _clean_identity_text(row.get("age"))
        if raw_age:
            return f"{raw_age}岁" if re.fullmatch(r"\d+(?:\.\d+)?", raw_age) else raw_age
        raw_year = _clean_identity_text(row.get("age_year"))
        if raw_year:
            return f"{raw_year}岁" if re.fullmatch(r"\d+(?:\.\d+)?", raw_year) else raw_year
        raw_month = _clean_identity_text(row.get("age_month"))
        if raw_month:
            return f"{raw_month}月" if re.fullmatch(r"\d+(?:\.\d+)?", raw_month) else raw_month
    # 当结构化年龄为空时，仅按权威出生日期与本次入院日期统一计算，绝不依赖前端或 URL 传入
    birth_raw = reg.get("birthday") or page.get("birthday") or (extra or {}).get("birthday")
    birth_parsed = _parse_iso_datetime_or_date(birth_raw)
    adm_parsed = _parse_iso_datetime_or_date(admission)
    if birth_parsed and adm_parsed:
        b_date = birth_parsed.date() if isinstance(birth_parsed, datetime) else birth_parsed
        a_date = adm_parsed.date() if isinstance(adm_parsed, datetime) else adm_parsed
        if a_date >= b_date:
            years = a_date.year - b_date.year - ((a_date.month, a_date.day) < (b_date.month, b_date.day))
            if years >= 0:
                return f"{years}岁"
    return ""


def _compute_stay_days(admission: str, discharge: str) -> int | None:
    start = _parse_iso_datetime_or_date(admission)
    end = _parse_iso_datetime_or_date(discharge)
    if not start or not end:
        return None
    start_dt = start if isinstance(start, datetime) else datetime(start.year, start.month, start.day)
    end_dt = end if isinstance(end, datetime) else datetime(end.year, end.month, end.day)
    if end_dt < start_dt:
        return None
    return max(1, round((end_dt - start_dt).total_seconds() / 86400))


def _build_patient_identity(material, draft) -> dict[str, Any]:
    """基于已完成三键授权核验的住院登记、首页及已授权患者基础信息，生成唯一权威患者身份元数据。"""
    reg = dict(material.registration or {})
    page = dict(material.frontpage or {})
    extra = dict(getattr(material, "patient_info", None) or {})
    identity = dict(material.identity or {})
    name = (
        _clean_identity_text(reg.get("name"))
        or _clean_identity_text(reg.get("patient_name"))
        or _clean_identity_text(reg.get("pat_name"))
        or _clean_identity_text(page.get("name"))
        or _clean_identity_text(page.get("patient_name"))
        or _clean_identity_text(page.get("pat_name"))
        or _clean_identity_text(extra.get("name"))
        or _clean_identity_text(extra.get("patient_name"))
        or _clean_identity_text(extra.get("pat_name"))
    )
    sex = _normalize_sex_label(reg.get("sex") or page.get("sex") or extra.get("sex"))
    admission = _clean_identity_text(draft.meta.get("admission"))
    discharge = _clean_identity_text(draft.meta.get("discharge"))
    department = _clean_identity_text(draft.meta.get("department"))
    age = _resolve_patient_age(reg, page, admission, extra)
    mode = _clean_identity_text(draft.meta.get("mode"))
    return {
        "institute_id": _clean_identity_text(identity.get("institute_id")),
        "patient_id": _clean_identity_text(identity.get("patient_id")),
        "visit_id": _clean_identity_text(identity.get("visit_id")),
        "name": name,
        "sex": sex,
        "age": age,
        "department": department,
        "admission": admission,
        "discharge": discharge,
        "stay_days": _compute_stay_days(admission, discharge),
        "mode": mode,
        "hospitalization_status": "discharged" if mode == "replay" else "inpatient",
        "inpat_no": (
            _clean_identity_text(reg.get("inpat_no"))
            or _clean_identity_text(page.get("inpat_no"))
            or _clean_identity_text(extra.get("inpat_no"))
        ),
        "mr_no": (
            _clean_identity_text(reg.get("mr_no"))
            or _clean_identity_text(page.get("mr_no"))
            or _clean_identity_text(extra.get("mr_no"))
        ),
        "source": "authorized_material",
    }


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
    if isinstance(
        payload,
        (Check, ReviseRequest, DraftSessionLoadRequest, DraftSessionSaveRequest),
    ) and not can_review:
        raise HTTPException(403, "仅限本人名下病历的主管医生审核")
    try:
        material = load_material(identity)
        return material, prepare(material), can_review
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "当前病历材料读取失败，请稍后重试") from None


@router.post("/prepare")
def prepare_workstation(
    request: Request,
    response: Response,
    payload: PrepareRequest,
    user=Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    material, draft, can_review = _read(request, user, payload)
    rendered = draft.render()
    coverage = _build_coverage(material, draft)
    lab_trends = _build_lab_trends(material, draft, only_abnormal=payload.only_abnormal)
    available_styles = _available_styles_for_department(draft.meta.get("department"))
    tri_key = (payload.institute_id, payload.patient_id, payload.visit_id)
    draft_revision = 0
    has_saved_session = False
    saved_session_updated_at = None
    if can_review and str(user.get("id") or "").strip():
        session = load_session(str(user["id"]), tri_key)
        draft_revision = int(session.get("draft_revision") or 0)
        has_saved_session = bool(session.get("exists"))
        saved_session_updated_at = session.get("updated_at")
    patient_identity = _build_patient_identity(material, draft)
    generation_gate = evaluate_identity_readiness(material)
    return success_response({
        **rendered,
        "patient_identity": patient_identity,
        "generation_gate": generation_gate,
        "coverage": coverage,
        "lab_trends": lab_trends,
        "available_styles": available_styles,
        "can_review": can_review,
        "draft_revision": draft_revision,
        "has_saved_session": has_saved_session,
        "saved_session_updated_at": saved_session_updated_at,
    })


@router.post("/lab-trends")
def get_lab_trends(
    request: Request,
    response: Response,
    payload: LabTrendsRequest,
    user=Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    material, draft, _ = _read(request, user, payload)
    return success_response(
        _build_lab_trends(material, draft, only_abnormal=payload.only_abnormal)
    )


@router.post("/generate")
async def generate(request: Request, response: Response, payload: Generate, user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    material, draft, can_review = await run_in_threadpool(_read, request, user, payload)

    # 严格保护：服务端已锁定的结构化诊断禁止改写或改序
    if payload.draft_diagnosis_overrides:
        for diag_key, override_text in payload.draft_diagnosis_overrides.items():
            orig_val, lock_source = draft.direct.get(diag_key, ("", ""))
            if lock_source and override_text != orig_val:
                raise HTTPException(
                    409,
                    f"{TITLES[diag_key]}已由{lock_source}锁定，禁止修改内容或顺序",
                )

    tri_key = (payload.institute_id, payload.patient_id, payload.visit_id)
    actor_id = str(user.get("id") or "")
    draft_revision = 0
    existing_session: dict | None = None
    if can_review and actor_id.strip():
        existing_session = load_session(actor_id, tri_key)
        draft_revision = int(existing_session.get("draft_revision") or 0)
        # R2.2 并发重新生成保护：调用模型前先核对用户确认时所见的 expected_revision（含初次无稿 0）
        if payload.expected_revision is not None and payload.expected_revision != draft_revision:
            raise HTTPException(
                409,
                detail={
                    "code": "draft_revision_conflict",
                    "message": (
                        f"重新生成确认已过期：确认时基于修订 #{payload.expected_revision}，"
                        f"服务端已更新至修订 #{draft_revision}，已保留双方手稿，请先对照差异后再决定"
                    ),
                    "expected_revision": payload.expected_revision,
                    "current_revision": draft_revision,
                    "draft_revision": draft_revision,
                    "changed_fields": list(existing_session.get("last_changed_fields") or []),
                    "updated_at": existing_session.get("updated_at"),
                    "server_values": dict(existing_session.get("values") or {}),
                },
            )
        # R2.2 P0-3：服务端已存在本人暂存草稿且未明确确认覆盖时，在调用任何模型前直接阻断并返回 409
        if existing_session.get("exists") and not payload.confirm_overwrite_existing:
            raise HTTPException(
                409,
                detail={
                    "code": "saved_draft_exists",
                    "message": (
                        f"当前病例已有已暂存草稿（修订 #{draft_revision}），继续重新生成将替换原有手稿；"
                        "请先选择恢复已有草稿，或明确确认重新生成"
                    ),
                    "has_saved_session": True,
                    "current_revision": draft_revision,
                    "draft_revision": draft_revision,
                    "material_version": str(existing_session.get("material_version") or ""),
                    "updated_at": existing_session.get("updated_at"),
                    "changed_fields": list(existing_session.get("last_changed_fields") or []),
                },
            )
        # 已有暂存草稿且声明覆盖时，必须携带明确的 expected_revision 以防静默覆盖并发新版本
        if existing_session.get("exists") and payload.confirm_overwrite_existing and payload.expected_revision is None:
            raise HTTPException(
                409,
                detail={
                    "code": "draft_revision_conflict",
                    "message": (
                        f"确认重新生成缺少预期草稿版本号（服务端当前为修订 #{draft_revision}），"
                        "已保留双方手稿，请先核对最新版本后再确认"
                    ),
                    "expected_revision": None,
                    "current_revision": draft_revision,
                    "draft_revision": draft_revision,
                    "changed_fields": list(existing_session.get("last_changed_fields") or []),
                    "updated_at": existing_session.get("updated_at"),
                    "server_values": dict(existing_session.get("values") or {}),
                },
            )

    try:
        validated_supplements = (
            classify_and_validate_supplements(
                [s.model_dump() for s in payload.confirmed_supplements],
                actor_id=actor_id,
                tri_key=tri_key,
                draft_revision=draft_revision,
            )
            if payload.confirmed_supplements
            else []
        )
    except SupplementValidationError as exc:
        raise HTTPException(422, str(exc)) from None

    has_confirmed_fact = any(
        sup["category"] == SupplementCategory.DOCTOR_CONFIRMED_FACT.value
        for sup in validated_supplements
    )
    # AC-03 无核心文书保护：无有效入院/病程核心文书且无医生确认事实时，禁止凭写作/风格指令虚构病历
    if (
        not has_core_clinical_documents(material, draft)
        and (payload.writing_instructions or payload.model)
        and not has_confirmed_fact
    ):
        raise HTTPException(
            409,
            "本次住院缺少有效入院或病程核心文书，禁止仅凭写作或风格指令生成虚构病历；可手工录入要点并暂存草稿",
        )

    if payload.model:
        identity_gate = evaluate_identity_readiness(material)
        if not identity_gate["ready"]:
            raise HTTPException(409, identity_gate["blocking_reason"])
        qwen_kwargs = {}
        if payload.style_profile_key is not None:
            qwen_kwargs["style_profile_key"] = payload.style_profile_key
        if payload.writing_instructions:
            qwen_kwargs["writing_instructions"] = list(payload.writing_instructions)
        if validated_supplements:
            qwen_kwargs["confirmed_supplements"] = validated_supplements
        data = await compose_qwen(material, draft, payload.model, **qwen_kwargs)
    else:
        selection, status = await select_facts(material, draft)
        data = {**draft.render(selection), "method": status}

    if payload.draft_diagnosis_overrides:
        for field in data.get("fields", []):
            key = field.get("key")
            if key in payload.draft_diagnosis_overrides and not field.get("locked"):
                field["text"] = payload.draft_diagnosis_overrides[key]

    generated_values = {f["key"]: f["text"] for f in data.get("fields", [])}
    rx_status = (draft.meta.get("verification") or {}).get("prescription")
    synth_check = Check(
        institute_id=payload.institute_id,
        patient_id=payload.patient_id,
        visit_id=payload.visit_id,
        version=draft.meta["version"],
        values=generated_values,
        medication_decision="verify" if rx_status == "available" else "pending",
        none_reason="",
        confirmed_supplements=payload.confirmed_supplements,
        draft_revision=draft_revision,
    )
    try:
        preflight_res = preflight(draft, synth_check, actor_id or "system")
    except SupplementValidationError as exc:
        raise HTTPException(422, str(exc)) from None

    coverage = _build_coverage(material, draft)
    lab_trends = _build_lab_trends(material, draft, only_abnormal=False)
    draft_qc = _evaluate_draft_qc(
        material,
        draft,
        generated_values,
        preflight_res,
        confirmed_supplements=validated_supplements,
    )
    patient_identity = _build_patient_identity(material, draft)
    result = {
        **data,
        "patient_identity": patient_identity,
        "can_review": can_review,
        "coverage": coverage,
        "lab_trends": lab_trends,
        "draft_qc": draft_qc,
        "draft_revision": draft_revision,
    }
    if payload.style_profile_key:
        result["style_profile_key"] = payload.style_profile_key
    if validated_supplements:
        result["validated_supplements"] = validated_supplements
    return success_response(result)


@router.post("/revise")
async def revise(
    request: Request,
    response: Response,
    payload: ReviseRequest,
    user=Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    material, draft, can_review = await run_in_threadpool(_read, request, user, payload)
    if not can_review:
        raise HTTPException(403, "仅限本人名下病历的主管医生执行局部改写")
    if draft.meta["version"] != payload.version:
        raise HTTPException(409, "病例材料已变化，请重新生成并核对")
    try:
        revised = await revise_section(
            material,
            draft,
            field_key=payload.field_key,
            values=payload.values,
            instruction=payload.instruction,
            selection_start=payload.selection_start,
            selection_end=payload.selection_end,
            confirmed_supplements=[s.model_dump() for s in payload.confirmed_supplements],
            manual_ranges=[r.model_dump() for r in payload.manual_ranges],
            model=payload.model,
            actor_id=str(user.get("id") or ""),
            draft_revision=payload.draft_revision,
        )
        return success_response(revised)
    except SupplementValidationError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/draft-session/load")
def load_draft_session(
    request: Request,
    response: Response,
    payload: DraftSessionLoadRequest,
    user=Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    material, draft, can_review = _read(request, user, payload)
    if not can_review:
        raise HTTPException(403, "仅限本人名下病历的主管医生读写本人草稿")
    try:
        session = load_session(
            str(user.get("id") or ""),
            (payload.institute_id, payload.patient_id, payload.visit_id),
        )
        # R2.2 P0-1/P0-2：零模型调用复用确定性 prepare(material) 装配编辑页上下文，并核对材料版本与权威锁定字段差异
        rendered = draft.render()
        current_version = str(draft.meta["version"])
        saved_version = str(session.get("material_version") or "")
        saved_values = dict(session.get("values") or {})
        material_changed = bool(
            session.get("exists") and saved_version and saved_version != current_version
        )
        locked_field_diffs = []
        affected_fields = []
        if session.get("exists"):
            for field in rendered.get("fields", []):
                key = str(field.get("key") or "")
                current_text = str(field.get("text") or "")
                saved_text = str(saved_values.get(key) or "")
                is_locked = bool(field.get("locked"))
                if material_changed and (is_locked or key in {"admission_dx", "discharge_dx", "medication"}):
                    if saved_text != current_text:
                        locked_field_diffs.append({
                            "key": key,
                            "title": str(field.get("title") or TITLES.get(key, key)),
                            "saved_text": saved_text,
                            "current_text": current_text,
                            "locked": is_locked,
                        })
                        affected_fields.append(key)
        rx_status = (draft.meta.get("verification") or {}).get("prescription")
        patient_identity = _build_patient_identity(material, draft)
        generation_gate = evaluate_identity_readiness(material)
        prepared = {
            **rendered,
            "patient_identity": patient_identity,
            "generation_gate": generation_gate,
            "method": "restored",
            "can_review": can_review,
            "coverage": _build_coverage(material, draft),
            "lab_trends": _build_lab_trends(material, draft, only_abnormal=False),
            "available_styles": _available_styles_for_department(draft.meta.get("department")),
            "draft_revision": int(session.get("draft_revision") or 0),
        }
        return success_response({
            **session,
            "patient_identity": patient_identity,
            "generation_gate": generation_gate,
            "current_material_version": current_version,
            "material_changed": material_changed,
            "material_change_details": {
                "saved_version": saved_version,
                "current_version": current_version,
                "affected_fields": affected_fields,
                "locked_field_diffs": locked_field_diffs,
                "prescription_status": rx_status,
            },
            "prepared": prepared,
        })
    except DraftAccessError as exc:
        raise HTTPException(403, str(exc)) from None


@router.put("/draft-session")
def save_draft_session(
    request: Request,
    response: Response,
    payload: DraftSessionSaveRequest,
    user=Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    _, _, can_review = _read(request, user, payload)
    if not can_review:
        raise HTTPException(403, "仅限本人名下病历的主管医生读写本人草稿")
    actor_id = str(user.get("id") or "")
    tri_key = (payload.institute_id, payload.patient_id, payload.visit_id)
    try:
        if payload.action == "undo":
            saved = undo_session(
                actor_id,
                tri_key,
                expected_revision=payload.expected_revision,
            )
            return success_response(saved)
        validated_supplements = (
            classify_and_validate_supplements(
                [s.model_dump() for s in payload.confirmed_supplements],
                actor_id=actor_id,
                tri_key=tri_key,
                draft_revision=payload.expected_revision + 1,
            )
            if payload.confirmed_supplements
            else []
        )
        saved = save_session(
            actor_id,
            tri_key,
            expected_revision=payload.expected_revision,
            material_version=payload.material_version,
            values=payload.values,
            confirmed_supplements=validated_supplements,
            manual_ranges={
                k: [item.model_dump() for item in items]
                for k, items in payload.manual_ranges.items()
            },
            medication_decision=payload.medication_decision,
            none_reason=payload.none_reason,
            action=payload.action,
        )
        return success_response(saved)
    except SupplementValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    except DraftAccessError as exc:
        raise HTTPException(403, str(exc)) from None
    except DraftRevisionConflictError as exc:
        raise HTTPException(409, detail=exc.to_detail()) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


def _enforce_latest_draft_revision(user, payload: Check) -> None:
    """P0-1：若服务端已存在本人该病例的暂存修订，禁止持旧版本草稿跳过重检或绕过审核导出。"""
    actor_id = str((user or {}).get("id") or "").strip()
    if not actor_id:
        return
    tri_key = (payload.institute_id, payload.patient_id, payload.visit_id)
    session = load_session(actor_id, tri_key)
    if not session.get("exists"):
        return
    server_rev = int(session.get("draft_revision") or 0)
    if server_rev <= 0:
        return
    client_rev = int(payload.draft_revision or 0)
    if client_rev != server_rev:
        raise HTTPException(
            409,
            detail={
                "message": (
                    f"草稿版本已过期（提交修订 #{client_rev}，服务端最新修订 #{server_rev}），"
                    "请刷新最新草稿并重新自检后再审核"
                ),
                "expected_revision": client_rev,
                "current_revision": server_rev,
                "draft_revision": server_rev,
                "changed_fields": list(session.get("last_changed_fields") or []),
                "updated_at": session.get("updated_at"),
                "server_values": dict(session.get("values") or {}),
            },
        )
    saved_mat_ver = str(session.get("material_version") or "").strip()
    if saved_mat_ver and saved_mat_ver != payload.version:
        raise HTTPException(
            409,
            detail={
                "code": "material_version_mismatch",
                "message": (
                    "已暂存草稿对应的病历材料版本已变化，禁止将旧草稿直接绑定新材料版本审核导出；"
                    "请先核对材料差异并重新暂存后再自检与审核"
                ),
                "expected_revision": client_rev,
                "current_revision": server_rev,
                "draft_revision": server_rev,
                "saved_material_version": saved_mat_ver,
                "current_material_version": payload.version,
                "changed_fields": list(session.get("last_changed_fields") or []),
                "updated_at": session.get("updated_at"),
                "server_values": dict(session.get("values") or {}),
            },
        )


def _merge_l2_draft_qc_into_check(
    result: dict,
    draft_qc: dict,
    *,
    actor_id: str,
    payload: Check,
    validated_supplements: list[dict],
) -> dict:
    """P0-2：将 L2 草稿质控检出的阻断项（must_fix）与定向核对项（targeted_check）正式接入审核任务与 check_id。"""
    merged_issues = list(result.get("issues") or [])
    issue_set = set(merged_issues)
    for item in draft_qc.get("must_fix") or ():
        if str(item.get("source") or "") == "L1":
            continue
        msg = str(item.get("message") or "").strip()
        if msg and msg not in issue_set:
            merged_issues.append(msg)
            issue_set.add(msg)

    # 若 L2 必需规则（08-01-02/04/05）模型语义执行失败，禁止静默放行，要求核对或重试
    for notice in draft_qc.get("notice_or_unassessed") or ():
        if str(notice.get("sub_status") or "") == "execution_failed":
            msg = str(notice.get("message") or "").strip()
            if msg and msg not in issue_set:
                merged_issues.append(msg)
                issue_set.add(msg)

    merged_tasks = dict(result.get("tasks") or {})
    l2_added_tasks = False
    for item in draft_qc.get("targeted_check") or ():
        task_key = str(item.get("task_key") or "").strip()
        msg = str(item.get("message") or "").strip()
        if task_key and msg and task_key not in merged_tasks:
            merged_tasks[task_key] = msg
            l2_added_tasks = True

    if l2_added_tasks or len(merged_issues) != len(result.get("issues") or []):
        extra_fp = {
            "draft_qc_fp": str(draft_qc.get("draft_consumed_fingerprint") or ""),
            "l2_task_keys": sorted(k for k in merged_tasks if k not in (result.get("tasks") or {})),
        }
        new_check_id = compute_check_id(
            actor_id,
            payload,
            merged_tasks,
            validated_supplements=validated_supplements,
            extra_fingerprint=extra_fp,
        )
    else:
        new_check_id = result["check_id"]

    return {
        **result,
        "issues": merged_issues,
        "tasks": merged_tasks,
        "check_id": new_check_id,
    }


def _check_with_material(request, user, payload):
    material, draft, _ = _read(request, user, payload)
    if draft.meta["version"] != payload.version:
        raise HTTPException(409, "病例材料已变化，请重新生成并核对")
    _enforce_latest_draft_revision(user, payload)
    try:
        result = preflight(draft, payload, user["id"])
    except SupplementValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    return material, draft, result


def _run_unified_check(request, user, payload: Check):
    """自检与审核共用统一 L1+L2 核算链路，确保 /check 与 /review 消费同一份草稿质控、任务与 check_id。"""
    material, draft, base_result = _check_with_material(request, user, payload)
    actor_id = str((user or {}).get("id") or "")
    tri_key = (payload.institute_id, payload.patient_id, payload.visit_id)
    raw_supplements = [s.model_dump() for s in payload.confirmed_supplements]
    validated_supplements = (
        classify_and_validate_supplements(
            raw_supplements,
            actor_id=actor_id,
            tri_key=tri_key,
            draft_revision=int(payload.draft_revision or 0),
        )
        if raw_supplements
        else []
    )
    draft_qc = _evaluate_draft_qc(
        material,
        draft,
        payload.values,
        base_result,
        confirmed_supplements=validated_supplements,
    )
    merged_result = _merge_l2_draft_qc_into_check(
        base_result,
        draft_qc,
        actor_id=actor_id,
        payload=payload,
        validated_supplements=validated_supplements,
    )
    return material, draft, merged_result, draft_qc


def _check(request, user, payload):
    _, draft, result, _ = _run_unified_check(request, user, payload)
    return draft, result


def _compute_check_medication_impact(draft, payload: Check) -> bool:
    rx_drugs = [
        line.split("，")[0].strip()
        for line in str((draft.direct.get("medication") or ("", ""))[0] or "").splitlines()
        if line.split("，")[0].strip()
    ]
    if payload.previous_values is None:
        return payload.changed_field_key in {"advice", "medication"}
    if payload.changed_field_key:
        key = payload.changed_field_key
        return affects_medication_confirmation(
            key,
            payload.previous_values.get(key, ""),
            payload.values.get(key, ""),
            supplements_changed=bool(payload.confirmed_supplements),
            prescription_drugs=rx_drugs,
        )
    for key in set(payload.previous_values) | set(payload.values):
        old_val = payload.previous_values.get(key, "")
        new_val = payload.values.get(key, "")
        if old_val != new_val and affects_medication_confirmation(
            key,
            old_val,
            new_val,
            supplements_changed=bool(payload.confirmed_supplements),
            prescription_drugs=rx_drugs,
        ):
            return True
    return False


@router.post("/check")
def check(request: Request, response: Response, payload: Check, user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    _, draft, result, draft_qc = _run_unified_check(request, user, payload)
    affects_med = _compute_check_medication_impact(draft, payload)
    return success_response({
        **result,
        "draft_qc": draft_qc,
        "affects_medication_confirmation": affects_med,
    })


@router.post("/review")
def review(request: Request, response: Response, payload: Review, user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    _, draft, result, draft_qc = _run_unified_check(request, user, payload)
    if result["pending"]:
        return success_response({**result, "draft_qc": draft_qc, "issues": [*result["issues"], "请先核定拟稿的出院诊断"]})
    if result["issues"]:
        return success_response({**result, "draft_qc": draft_qc})
    if not compare_digest(result["check_id"], payload.check_id):
        raise HTTPException(409, "正文或核对内容已变化，请重新运行自检")
    if set(payload.acknowledged) != set(result["tasks"]):
        return success_response({"issues": ["请完成全部定向核对后再审核"], "tasks": result["tasks"], "draft_qc": draft_qc})
    # P0-2：最终批准输出点执行短事务原子条件版本确认，封死审核计算期间并发保存导出旧稿的窗口
    actor_id = str((user or {}).get("id") or "").strip()
    if actor_id:
        try:
            confirm_review_snapshot(
                actor_id,
                (payload.institute_id, payload.patient_id, payload.visit_id),
                expected_revision=int(payload.draft_revision or 0),
                expected_values=payload.values,
                check_id=result["check_id"],
            )
        except DraftRevisionConflictError as exc:
            raise HTTPException(409, detail=exc.to_detail()) from None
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
