"""AI 今日病程记录与局部改写路由（前缀 /api/v1/ward-assistant）。

提供 4 个端点：
- POST /api/v1/ward-assistant/daily-note/prepare  （0 LLM：确定性取材 + 上级查房探测 + 已有草稿）
- POST /api/v1/ward-assistant/daily-note/generate （硬门禁 + 勾选取材 + 隐私脱敏 + 5 重巡检 + 草稿暂存）
- POST /api/v1/ward-assistant/daily-note/rewrite  （局部/整篇受控改写 + 隐私脱敏 + 5 重巡检 + 草稿暂存）
- PUT  /api/v1/ward-assistant/daily-note/draft    （医生手稿暂存，带 expected_revision 乐观锁，冲突 409）
"""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from ..core.response import get_trace_id, success_response
from ..core.security import get_current_user
from ..services.ward_assistant.access import (
    authorize_ward_case,
    normalize_clinical_source_id,
    resolve_request_clinical_source_id,
)
from ..services.ward_assistant.daily_note_service import (
    DailyNoteError,
    DailyNoteType,
    RewriteStyle,
    Window,
    generate_daily_note,
    prepare_daily_note,
    rewrite_daily_note,
)
from ..services.ward_assistant.state_store import (
    WardDraftConflictError,
    load_daily_note_draft,
    save_daily_note_draft,
)

router = APIRouter(prefix="/api/v1/ward-assistant", tags=["ward-assistant-daily-note"])


class DailyNoteCaseBase(BaseModel):
    institute_id: str = Field(min_length=1, max_length=128)
    patient_id: str = Field(min_length=1, max_length=128)
    visit_id: str = Field(min_length=1, max_length=128)
    note_type: DailyNoteType = "daily_course"
    note_date: Optional[str] = Field(default=None, max_length=32)
    clinical_source_id: Optional[str] = Field(default=None, max_length=64)


class DailyNotePrepareRequest(DailyNoteCaseBase):
    window: Window = "round"


class DailyNoteGenerateRequest(DailyNoteCaseBase):
    window: Window = "round"
    selected_source_ids: List[str] = Field(default_factory=list)
    expected_catalog_version: Optional[str] = Field(default=None, max_length=128)
    doctor_supplement: str = Field(default="", max_length=4000)
    senior_doctor_name: str = Field(default="", max_length=64)
    senior_doctor_title: str = Field(default="", max_length=64)
    senior_doctor_opinion: str = Field(default="", max_length=4000)
    expected_revision: Optional[int] = Field(default=None, ge=0)


class DailyNoteParagraphPayload(BaseModel):
    text: str = Field(default="", max_length=4000)
    citation_ids: List[str] = Field(default_factory=list)
    needs_verify: bool = False
    verify_reason: str = Field(default="", max_length=500)


class DailyNoteRewriteRequest(DailyNoteCaseBase):
    window: Window = "round"
    action: Optional[RewriteStyle] = None
    rewrite_style: Optional[RewriteStyle] = None
    paragraph_index: Optional[int] = Field(default=None, ge=0)
    custom_instruction: str = Field(default="", max_length=500)
    draft_title: Optional[str] = Field(default=None, max_length=200)
    draft_text: Optional[str] = Field(default=None, max_length=20000)
    paragraphs: Optional[List[DailyNoteParagraphPayload]] = None
    selected_source_ids: Optional[List[str]] = None
    expected_catalog_version: Optional[str] = Field(default=None, max_length=128)
    doctor_supplement: Optional[str] = Field(default=None, max_length=4000)
    senior_doctor_name: str = Field(default="", max_length=64)
    senior_doctor_title: str = Field(default="", max_length=64)
    senior_doctor_opinion: str = Field(default="", max_length=4000)
    expected_revision: Optional[int] = Field(default=None, ge=0)


class DailyNoteSaveDraftRequest(DailyNoteCaseBase):
    expected_revision: Optional[int] = Field(default=None, ge=0)
    selected_source_ids: Optional[List[str]] = None
    doctor_supplement: Optional[str] = Field(default=None, max_length=4000)
    senior_round_fact: Optional[Dict[str, Any]] = None
    draft_title: Optional[str] = Field(default=None, max_length=200)
    draft_text: Optional[str] = Field(default=None, max_length=20000)
    paragraphs: Optional[List[Dict[str, Any]]] = None
    citations: Optional[List[Dict[str, Any]]] = None
    extracted_plans: Optional[List[Dict[str, Any]]] = None
    quality_checks: Optional[Dict[str, Any]] = None
    model_info: Optional[Dict[str, Any]] = None


def _parse_optional_note_date(raw: Optional[str]) -> Optional[date]:
    if not raw or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_note_date", "message": "病程日期格式无效，应为 YYYY-MM-DD"},
        ) from None


def _resolve_source_id(request: Request, explicit: Optional[str]) -> str:
    try:
        return resolve_request_clinical_source_id(request, explicit)
    except HTTPException:
        raise
    except Exception:
        return normalize_clinical_source_id(explicit)


def _raise_for_daily_note_error(exc: DailyNoteError) -> None:
    raise HTTPException(
        status_code=exc.status_code,
        detail={
            "code": exc.code,
            "message": exc.message,
            **exc.details,
        },
    ) from None


@router.post("/daily-note/prepare")
async def prepare_daily_note_api(
    request: Request,
    payload: DailyNotePrepareRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """0 LLM 构造确定性取材目录、探测今日上级医师查房事实，并回填本人已有草稿。"""
    actor_id, iid, pid, vid = await run_in_threadpool(
        authorize_ward_case,
        request,
        current_user,
        institute_id=payload.institute_id,
        patient_id=payload.patient_id,
        visit_id=payload.visit_id,
        require_write=False,
    )
    clinical_source_id = _resolve_source_id(request, payload.clinical_source_id)
    parsed_date = _parse_optional_note_date(payload.note_date)

    existing_draft = await run_in_threadpool(
        load_daily_note_draft,
        actor_id=actor_id,
        institute_id=iid,
        clinical_source_id=clinical_source_id,
        patient_id=pid,
        visit_id=vid,
        note_type=payload.note_type,
        note_date=parsed_date,
    )
    try:
        result = await run_in_threadpool(
            prepare_daily_note,
            (iid, pid, vid),
            note_type=payload.note_type,
            note_date=parsed_date,
            window=payload.window,
            existing_draft=existing_draft,
        )
    except DailyNoteError as exc:
        _raise_for_daily_note_error(exc)

    return success_response(
        data=result,
        message="已加载今日病程取材",
        trace_id=get_trace_id(request),
    )


@router.post("/daily-note/generate")
async def generate_daily_note_api(
    request: Request,
    payload: DailyNoteGenerateRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """生成今日日常病程或上级查房草稿，执行前置硬门禁、隐私硬脱敏与 5 重确定性巡检。"""
    actor_id, iid, pid, vid = await run_in_threadpool(
        authorize_ward_case,
        request,
        current_user,
        institute_id=payload.institute_id,
        patient_id=payload.patient_id,
        visit_id=payload.visit_id,
        require_write=True,
    )
    clinical_source_id = _resolve_source_id(request, payload.clinical_source_id)
    parsed_date = _parse_optional_note_date(payload.note_date)

    try:
        generated = await generate_daily_note(
            (iid, pid, vid),
            note_type=payload.note_type,
            selected_source_ids=payload.selected_source_ids,
            expected_catalog_version=payload.expected_catalog_version,
            doctor_supplement=payload.doctor_supplement,
            senior_doctor_name=payload.senior_doctor_name,
            senior_doctor_title=payload.senior_doctor_title,
            senior_doctor_opinion=payload.senior_doctor_opinion,
            note_date=parsed_date,
            window=payload.window,
        )
    except DailyNoteError as exc:
        _raise_for_daily_note_error(exc)

    try:
        saved = await run_in_threadpool(
            save_daily_note_draft,
            actor_id=actor_id,
            institute_id=iid,
            clinical_source_id=clinical_source_id,
            patient_id=pid,
            visit_id=vid,
            note_type=generated["note_type"],
            note_date=generated["note_date"],
            expected_revision=payload.expected_revision,
            selected_source_ids=generated["selected_source_ids"],
            doctor_supplement=generated["doctor_supplement"],
            senior_round_fact=generated["senior_round_fact"],
            draft_title=generated["draft_title"],
            draft_text=generated["draft_text"],
            paragraphs=generated["paragraphs"],
            citations=generated["citations"],
            extracted_plans=generated["extracted_plans"],
            quality_checks=generated["quality_checks"],
            model_info=generated["model_info"],
        )
    except WardDraftConflictError as exc:
        raise HTTPException(status_code=409, detail=exc.to_detail()) from None

    response_data = {
        **generated,
        "draft_id": saved["draft_id"],
        "revision": saved["revision"],
        "updated_at": saved["updated_at"],
    }
    return success_response(
        data=response_data,
        message="已生成今日病程草稿",
        trace_id=get_trace_id(request),
    )


@router.post("/daily-note/rewrite")
async def rewrite_daily_note_api(
    request: Request,
    payload: DailyNoteRewriteRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """对选中段落或整篇病程草稿执行受控 AI 改写，保留未改段落原文与溯源，并重新执行 5 重巡检。"""
    actor_id, iid, pid, vid = await run_in_threadpool(
        authorize_ward_case,
        request,
        current_user,
        institute_id=payload.institute_id,
        patient_id=payload.patient_id,
        visit_id=payload.visit_id,
        require_write=True,
    )
    clinical_source_id = _resolve_source_id(request, payload.clinical_source_id)
    parsed_date = _parse_optional_note_date(payload.note_date)
    style: RewriteStyle = payload.rewrite_style or payload.action or "concise"

    existing_draft = await run_in_threadpool(
        load_daily_note_draft,
        actor_id=actor_id,
        institute_id=iid,
        clinical_source_id=clinical_source_id,
        patient_id=pid,
        visit_id=vid,
        note_type=payload.note_type,
        note_date=parsed_date,
    )

    if payload.paragraphs is not None:
        input_paragraphs = [p.model_dump() for p in payload.paragraphs]
    elif payload.draft_text is not None and payload.draft_text.strip():
        input_paragraphs = [
            {"text": line.strip(), "citation_ids": [], "needs_verify": False, "verify_reason": ""}
            for line in payload.draft_text.splitlines()
            if line.strip()
        ]
    elif existing_draft and existing_draft.get("paragraphs"):
        input_paragraphs = list(existing_draft["paragraphs"])
    else:
        raise HTTPException(
            status_code=422,
            detail={"code": "daily_note_validation_error", "message": "未找到可供改写的病程草稿段落"},
        )

    effective_source_ids = (
        payload.selected_source_ids
        if payload.selected_source_ids is not None
        else (existing_draft.get("selected_source_ids") if existing_draft else None)
    )
    effective_supplement = (
        payload.doctor_supplement
        if payload.doctor_supplement is not None
        else (str(existing_draft.get("doctor_supplement") or "") if existing_draft else "")
    )
    effective_title = (
        payload.draft_title
        if payload.draft_title is not None
        else (str(existing_draft.get("draft_title") or "") if existing_draft else "")
    )
    effective_plans = list(existing_draft.get("extracted_plans") or []) if existing_draft else []
    existing_senior_fact = (
        existing_draft.get("senior_round_fact")
        if isinstance(existing_draft, dict) and isinstance(existing_draft.get("senior_round_fact"), dict)
        else None
    )

    try:
        rewritten = await rewrite_daily_note(
            (iid, pid, vid),
            note_type=payload.note_type,
            paragraphs=input_paragraphs,
            rewrite_style=style,
            paragraph_index=payload.paragraph_index,
            custom_instruction=payload.custom_instruction,
            selected_source_ids=effective_source_ids,
            expected_catalog_version=payload.expected_catalog_version,
            doctor_supplement=effective_supplement,
            senior_doctor_name=payload.senior_doctor_name,
            senior_doctor_title=payload.senior_doctor_title,
            senior_doctor_opinion=payload.senior_doctor_opinion,
            existing_senior_round_fact=existing_senior_fact,
            title=effective_title,
            extracted_plans=effective_plans,
            note_date=parsed_date,
            window=payload.window,
        )
    except DailyNoteError as exc:
        _raise_for_daily_note_error(exc)

    try:
        saved = await run_in_threadpool(
            save_daily_note_draft,
            actor_id=actor_id,
            institute_id=iid,
            clinical_source_id=clinical_source_id,
            patient_id=pid,
            visit_id=vid,
            note_type=rewritten["note_type"],
            note_date=rewritten["note_date"],
            expected_revision=payload.expected_revision,
            selected_source_ids=rewritten["selected_source_ids"],
            doctor_supplement=rewritten["doctor_supplement"],
            senior_round_fact=rewritten.get("senior_round_fact"),
            draft_title=rewritten["draft_title"],
            draft_text=rewritten["draft_text"],
            paragraphs=rewritten["paragraphs"],
            citations=rewritten["citations"],
            extracted_plans=rewritten["extracted_plans"],
            quality_checks=rewritten["quality_checks"],
            model_info=rewritten["model_info"],
        )
    except WardDraftConflictError as exc:
        raise HTTPException(status_code=409, detail=exc.to_detail()) from None

    response_data = {
        **rewritten,
        "draft_id": saved["draft_id"],
        "revision": saved["revision"],
        "updated_at": saved["updated_at"],
    }
    return success_response(
        data=response_data,
        message="已完成今日病程改写",
        trace_id=get_trace_id(request),
    )


@router.put("/daily-note/draft")
async def save_daily_note_draft_api(
    request: Request,
    payload: DailyNoteSaveDraftRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """保存医生手动编辑后的病程草稿与勾选取材（支持 expected_revision 乐观锁，冲突映射 HTTP 409）。"""
    actor_id, iid, pid, vid = await run_in_threadpool(
        authorize_ward_case,
        request,
        current_user,
        institute_id=payload.institute_id,
        patient_id=payload.patient_id,
        visit_id=payload.visit_id,
        require_write=True,
    )
    clinical_source_id = _resolve_source_id(request, payload.clinical_source_id)
    parsed_date = _parse_optional_note_date(payload.note_date)

    try:
        saved = await run_in_threadpool(
            save_daily_note_draft,
            actor_id=actor_id,
            institute_id=iid,
            clinical_source_id=clinical_source_id,
            patient_id=pid,
            visit_id=vid,
            note_type=payload.note_type,
            note_date=parsed_date,
            expected_revision=payload.expected_revision,
            selected_source_ids=payload.selected_source_ids,
            doctor_supplement=payload.doctor_supplement,
            senior_round_fact=payload.senior_round_fact,
            draft_title=payload.draft_title,
            draft_text=payload.draft_text,
            paragraphs=payload.paragraphs,
            citations=payload.citations,
            extracted_plans=payload.extracted_plans,
            quality_checks=payload.quality_checks,
            model_info=payload.model_info,
        )
    except WardDraftConflictError as exc:
        raise HTTPException(status_code=409, detail=exc.to_detail()) from None
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_draft_payload", "message": str(exc)},
        ) from None

    return success_response(
        data=saved,
        message="已保存今日病程草稿",
        trace_id=get_trace_id(request),
    )
