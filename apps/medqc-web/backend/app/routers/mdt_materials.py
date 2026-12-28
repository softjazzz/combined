"""MDT 准备、生成、审核及按需取证。所有入口先核验来源、三键与临床范围。"""

import asyncio
from contextlib import contextmanager
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder

from ..core.response import get_trace_id, success_response
from ..core.security import get_current_user
from ..schemas.mdt_material import (
    AlertAcknowledgement,
    AnchorType,
    BlockAction,
    GenerateRequest,
    Mode,
    ReviewRevision,
    SectionConfirm,
    SuggestionRequest,
)
from ..services.case_material_snapshot import source_binding
from ..services.clinical_source_contract import KEYS
from ..services.doctor_case_scope import get_case_access_scope
from ..services.mdt_material import context, runner as mdt_runner
from ..services.mdt_material.access import (
    PREPARE_PATH,
    ROOT,
    authorize,
    generation_enabled,
    history_only,
    reauthorize,
    review_enabled,
)
from ..services.mdt_material.export import ExportOptions
from ..services.mdt_material.export_service import export_reviewed
from ..services.mdt_material.privacy import ModelFailure, PrivacyBlocked
from ..services.mdt_material.repository import MaterialRepository
from ..services.mdt_material.review import ReviewService, sanitize_doctor_stats, validated_inputs
from ..services.mdt_material.suggestions import suggest
from ..services.product_activation import require_product_activation

logger = logging.getLogger(__name__)
router = APIRouter(tags=["mdt-materials"], dependencies=[Depends(require_product_activation)])


def _result(request, response, data):
    response.headers["Cache-Control"] = "private, no-store"
    return success_response(data=jsonable_encoder(data), message="成功", trace_id=get_trace_id(request))


def _source(request):
    demo_ctx = getattr(request.state, "demo_ward_context", None)
    if demo_ctx is not None:
        return demo_ctx.state_source_id
    return request.state.clinical_source["id"]


def repository():
    from ..database.connection import engine

    if engine is None or engine.dialect.name != "postgresql":
        raise HTTPException(503, "MDT 存储暂不可用")
    return MaterialRepository(engine)


@contextmanager
def _safe_errors():
    # 不让数据库参数、异常中的原文或模型响应进入通用日志。
    try:
        yield
    except HTTPException:
        raise
    except PrivacyBlocked:
        raise HTTPException(422, "mdt_privacy_blocked") from None
    except ModelFailure:
        raise HTTPException(503, "mdt_model_unavailable") from None
    except Exception as exc:
        logger.warning("mdt_route_failed error_type=%s", type(exc).__name__)
        raise HTTPException(503, "mdt_unavailable") from None


def _access(request, user, body=None):
    case = {k: request.query_params.get(k, "") for k in KEYS}
    if body is not None and any(getattr(body, k) != v for k, v in case.items()):
        raise HTTPException(422, "病例三键不一致")
    roles = authorize(request, user, case)
    owner = dict(
        actor_id=str(user["id"]),
        source_id=_source(request),
        binding=source_binding(tuple(case.values())),
    )
    return case, roles, owner


@router.get(PREPARE_PATH)
def prepare_mdt(
    request: Request,
    response: Response,
    institute_id: str = Query(..., min_length=1, max_length=128),
    patient_id: str = Query(..., min_length=1, max_length=128),
    visit_id: str = Query(..., min_length=1, max_length=128),
    mode: Mode | None = None,
    cutoff_time: str | None = Query(None, max_length=40),
    anchor_type: AnchorType | None = None,
    anchor_record_id: str | None = Query(None, min_length=1, max_length=256),
    current_user: dict = Depends(get_current_user),
):
    case = dict(institute_id=institute_id, patient_id=patient_id, visit_id=visit_id)
    roles = authorize(request, current_user, case)
    if (
        generation_enabled()
        and getattr(request.state, "demo_ward_context", None) is None
        and history_only(get_case_access_scope(request))
    ):
        return _result(
            request,
            response,
            {"history_only": True, "generation_enabled": False, "review_enabled": review_enabled()},
        )
    ctx = context.read_case(
        case=case,
        user=current_user,
        roles=roles,
        source_id=_source(request),
        mode=mode,
        cutoff_time=cutoff_time,
        anchor_type=anchor_type,
        anchor_record_id=anchor_record_id,
    )
    if ctx.prepared.generation_enabled:
        reauthorize(str(current_user["id"]), case)
    return _result(request, response, ctx.prepared)


@router.post(ROOT + "/suggestions")
def suggestions(
    request: Request,
    response: Response,
    body: SuggestionRequest,
    user: dict = Depends(get_current_user),
):
    with _safe_errors():
        case, roles, owner = _access(request, user, body)
        ctx = context.revalidate(body, user=user, roles=roles, source_id=owner["source_id"], for_model=True)
        reauthorize(owner["actor_id"], case)
        result = asyncio.run(
            suggest(
                prepared=ctx.prepared.model_dump(mode="json"),
                snapshot=ctx.snapshot,
                discussion_points=[p.text for p in body.discussion_points],
                identity=ctx.privacy,
                client=context.model_client(),
            )
        )
        reauthorize(owner["actor_id"], case)
        return _result(request, response, result)


@router.post(ROOT, status_code=202)
def submit(
    request: Request,
    response: Response,
    body: GenerateRequest,
    user: dict = Depends(get_current_user),
):
    with _safe_errors():
        case, roles, owner = _access(request, user, body)
        ctx = context.revalidate(body, user=user, roles=roles, source_id=owner["source_id"], for_model=True)
        if ctx.sources.binding_key != owner["binding"]:
            raise HTTPException(409, "mdt_source_changed")
        data = body.model_dump(mode="json")
        data["cutoff_time"] = ctx.snapshot.cutoff_time.isoformat()
        demo_ctx = getattr(request.state, "demo_ward_context", None)
        if demo_ctx is not None:
            data["_demo_context"] = {
                "mode": demo_ctx.mode,
                "source_id": demo_ctx.source_id,
                "ward_id": demo_ctx.ward_id,
                "demo_clock": demo_ctx.demo_now.isoformat(timespec="seconds"),
                "pack_fingerprint": demo_ctx.pack_fingerprint,
            }
        reauthorize(owner["actor_id"], case)
        ref = repository().submit_material(**owner, request=data)
        mdt_runner.ensure_started(request.app)
        return _result(request, response, ref)


@router.get(ROOT)
def recent(
    request: Request,
    response: Response,
    before_version: int | None = Query(None, ge=1, le=2147483647),
    user: dict = Depends(get_current_user),
):
    with _safe_errors():
        service = _review_service(request, user) if review_enabled() else None
        if service:
            history = service.history_only
        else:
            case, _, owner = _access(request, user)
            history = history_only(get_case_access_scope(request))
        page = dict(limit=11 if history else 10, before_version=before_version if history else None)
        if service:
            materials = service.recent(**page)
        else:
            materials = repository().list_materials(**owner, identity=case, history=history, **page)
        return _result(
            request,
            response,
            {
                "materials": materials[:10],
                "next_before_version": materials[9]["version"] if len(materials) > 10 else None,
                "review_enabled": service is not None,
                "history_only": history,
            },
        )


@router.get(ROOT + "/jobs/{job_id}")
def job_progress(
    request: Request,
    response: Response,
    job_id: str,
    user: dict = Depends(get_current_user),
):
    with _safe_errors():
        case, _, owner = _access(request, user)
        job = repository().get_job(job_id, **owner, identity=case)
        if not job:
            raise HTTPException(404, "未找到任务")
        return _result(request, response, job)


@router.get(ROOT + "/{material_id}")
def get_draft(
    request: Request,
    response: Response,
    material_id: str,
    user: dict = Depends(get_current_user),
):
    with _safe_errors():
        if review_enabled():
            return _result(
                request,
                response,
                _review_service(request, user).execute(material_id, "view"),
            )
        case, roles, owner = _access(request, user)
        history = history_only(get_case_access_scope(request))
        repo = repository()
        row = repo.get_material(material_id, **owner, identity=case)
        if not row or row["status"] != "draft":
            raise HTTPException(404, "未找到草稿")
        body = validated_inputs(case, row)
        visible = {
            k: row[k]
            for k in (
                "material_id",
                "version",
                "revision",
                "status",
                "content_json",
                "stats_json",
            )
        }
        visible["stats_json"] = sanitize_doctor_stats(visible.get("stats_json"))
        visible["history_only"] = history
        if history:
            visible["source_outdated"] = False
        else:
            ctx = context.revalidate(
                body, user=user, roles=roles, source_id=owner["source_id"], check_hash=False, historical=True
            )
            visible["source_outdated"] = context.source_outdated(ctx, row["source_content_hash"])
        result = _result(request, response, visible)
        repo.audit_preview(row, **owner, identity=case, history=history)
        return result


def _review_service(request, user):
    case, roles, owner = _access(request, user)
    return ReviewService(
        repository(),
        user=user,
        roles=roles,
        identity=case,
        scope=get_case_access_scope(request),
        **owner,
    )


def _review_result(request, response, user, material_id, action, **fields):
    with _safe_errors():
        data = _review_service(request, user).execute(material_id, action, **fields)
        return _result(request, response, data)


_FORMATS = {
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"),
    "pdf": ("application/pdf", "pdf"),
    "text": ("text/plain", "txt"),
}


@router.get(ROOT + "/{material_id}/export", response_class=Response)
def download(
    request: Request,
    material_id: str,
    format: Literal["docx", "pdf", "text"],
    revision: int = Query(..., ge=1, le=2147483647),
    with_ai_appendix: Literal["true", "false"] = "false",
    user: dict = Depends(get_current_user),
):
    allowed = {*KEYS, "format", "revision", "with_ai_appendix", "source_id"}
    if set(request.query_params) - allowed:
        raise HTTPException(422, "只可选择导出格式及是否附带提示")
    options = ExportOptions(format, revision, with_ai_appendix == "true")
    with _safe_errors():
        data = export_reviewed(_review_service(request, user), material_id, options)
    mime, extension = _FORMATS[format]
    return Response(
        data,
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="MDT.{extension}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(ROOT + "/{material_id}/evidence")
def evidence(
    request: Request,
    response: Response,
    material_id: str,
    fact_ids: str = Query(
        ...,
        max_length=1024,
        pattern=r"^[A-Za-z0-9_-]{1,32}(,[A-Za-z0-9_-]{1,32}){0,63}$",
    ),
    user: dict = Depends(get_current_user),
):
    refs = list(dict.fromkeys(fact_ids.split(",")))
    return _review_result(request, response, user, material_id, "evidence", fact_ids=refs)


@router.get(ROOT + "/{material_id}/replay-comparison")
def compare(
    request: Request,
    response: Response,
    material_id: str,
    user: dict = Depends(get_current_user),
):
    return _review_result(request, response, user, material_id, "replay_comparison")


@router.patch(ROOT + "/{material_id}/blocks/{block_id}")
def change_block(
    request: Request,
    response: Response,
    material_id: str,
    block_id: str,
    body: BlockAction,
    user: dict = Depends(get_current_user),
):
    return _review_result(request, response, user, material_id, block_id=block_id, **body.model_dump())


@router.post(ROOT + "/{material_id}/sections/confirm")
def confirm_section_route(
    request: Request,
    response: Response,
    material_id: str,
    body: SectionConfirm,
    user: dict = Depends(get_current_user),
):
    return _review_result(request, response, user, material_id, "confirm_section", **body.model_dump())


@router.post(ROOT + "/{material_id}/alerts/acknowledge")
def acknowledge(
    request: Request,
    response: Response,
    material_id: str,
    body: AlertAcknowledgement,
    user: dict = Depends(get_current_user),
):
    return _review_result(request, response, user, material_id, "acknowledge", **body.model_dump())


@router.post(ROOT + "/{material_id}/review")
def sign(
    request: Request,
    response: Response,
    material_id: str,
    body: ReviewRevision,
    user: dict = Depends(get_current_user),
):
    return _review_result(request, response, user, material_id, "review", revision=body.revision)


@router.post(ROOT + "/{material_id}/archive")
def archive(
    request: Request,
    response: Response,
    material_id: str,
    body: ReviewRevision,
    user: dict = Depends(get_current_user),
):
    return _review_result(request, response, user, material_id, "archive", revision=body.revision)
