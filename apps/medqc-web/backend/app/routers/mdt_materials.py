"""MDT 取材准备。同步路由由 FastAPI 在线程池执行，整个调用继承请求来源。"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from ..core.response import get_trace_id, success_response
from ..core.security import get_current_user
from ..schemas.mdt_material import AnchorType, Mode
from ..services.bundles.current_view import load_current_documents
from ..services.case_material_snapshot import source_binding
from ..services.mdt_material.access import PREPARE_PATH, authorize
from ..services.mdt_material.clues import prepare_case
from ..services.mdt_material.snapshot import build_snapshot, parse_time
from ..services.mdt_material.sources import load_registration, load_sources, read_scope
from .patient_panorama import _load_authorized_qc_result

router = APIRouter(tags=["mdt-materials"])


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
    identity = dict(institute_id=institute_id, patient_id=patient_id, visit_id=visit_id)
    roles = authorize(request, current_user, identity)
    cutoff = parse_time(cutoff_time)
    if cutoff_time is not None and not cutoff:
        raise HTTPException(422, "必须指定完整截止日期和时间")
    try:
        key = (institute_id, patient_id, visit_id)
        binding = source_binding(key)
        with read_scope(key):
            registration = load_registration(**identity)
            payload = load_current_documents(**identity, require_case_keys=True)
            try:
                snap = build_snapshot(
                    payload["documents"],
                    registration,
                    now=datetime.now(timezone.utc),
                    mode=mode,
                    anchor_type=anchor_type,
                    anchor_record_id=anchor_record_id,
                    cutoff_time=cutoff,
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            sources = load_sources(
                **identity, admission_time=snap.admission_time, cutoff_time=snap.cutoff_time
            )
        if binding != sources.binding_key or binding != source_binding(key):
            raise HTTPException(409, "临床来源已变更，请重新进入病例")
        qc_result = _load_authorized_qc_result(current_user=current_user, roles=roles, **identity)
        result = prepare_case(
            identity=identity, registration=registration, snap=snap, sources=sources, qc_result=qc_result
        )
    except HTTPException:
        raise
    except Exception:
        # 数据库异常可能带查询参数，不回显病例身份，也不把技术错误当作资料缺失。
        raise HTTPException(503, "材料读取失败，请稍后重试") from None

    response.headers["Cache-Control"] = "private, no-store"
    return success_response(
        data=result.model_dump(mode="json"), message="取材范围已确认", trace_id=get_trace_id(request)
    )
