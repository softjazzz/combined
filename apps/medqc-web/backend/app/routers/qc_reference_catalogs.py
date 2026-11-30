"""质控资料目录配置 REST API（一期 4 份核心目录，按院区增量覆盖 + 乐观锁）。"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, Dict, List, Mapping, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from ..core.clinical_defaults import get_clinical_defaults
from ..core.response import get_trace_id, success_response
from ..core.roles import is_demo_account_email
from ..core.security import get_current_user
from ..services.defect_rectification_service import RectificationError, _person
from ..services.qc_reference_catalog_service import (
    CATALOG_REGISTRY_NAMESPACE,
    CatalogError,
    build_catalog_csv_template,
    import_catalog_csv,
    list_catalog_summaries,
    query_catalog_items,
    reset_catalog_to_baseline,
    update_catalog_item_status,
    upsert_catalog_item,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/qc/reference-catalogs",
    tags=["qc-reference-catalogs"],
)

_MANAGER_ROLES = frozenset({"admin", "super_admin", "qc_manager"})
_READONLY_ROLES = frozenset({"qc_staff", "dept_qc", "dept_director"})


@dataclass(frozen=True)
class CatalogAccessContext:
    actor_id: str
    actor_name: str
    institute_id: str
    can_edit: bool
    is_global_admin: bool
    available_institutes: tuple[str, ...]


class CatalogItemUpsertRequest(BaseModel):
    institute_id: Optional[str] = Field(default=None, max_length=120)
    code: Optional[str] = Field(default=None, max_length=64)
    name: str = Field(..., min_length=1, max_length=200)
    category: Optional[str] = Field(default=None, max_length=64)
    effective_level: Optional[str] = Field(default=None, max_length=16)
    aliases: List[str] = Field(default_factory=list)
    exclude_terms: List[str] = Field(default_factory=list)
    note: str = Field(default="", max_length=500)
    expected_revision: Optional[int] = Field(default=None, ge=0)
    change_reason: str = Field(default="", max_length=200)


class CatalogItemStatusRequest(BaseModel):
    institute_id: Optional[str] = Field(default=None, max_length=120)
    item_key: str = Field(..., min_length=1, max_length=200)
    action: str = Field(..., description="disable | restore | delete_custom")
    expected_revision: Optional[int] = Field(default=None, ge=0)
    change_reason: str = Field(default="", max_length=200)


class CatalogResetRequest(BaseModel):
    institute_id: Optional[str] = Field(default=None, max_length=120)
    expected_revision: Optional[int] = Field(default=None, ge=0)
    change_reason: str = Field(default="", max_length=200)


def _current_user_id(current_user: Mapping[str, Any]) -> str:
    return str(
        current_user.get("user_id")
        or current_user.get("sub")
        or current_user.get("id")
        or ""
    ).strip()


def _is_demo_principal(current_user: Mapping[str, Any], actor: Mapping[str, Any]) -> bool:
    if current_user.get("is_demo_account") is True:
        return True
    for key in ("email", "username"):
        if is_demo_account_email(current_user.get(key)) or is_demo_account_email(actor.get(key)):
            return True
    return False


def _discover_available_institutes(session) -> tuple[str, ...]:
    found: set[str] = set()
    try:
        rows = session.execute(
            text(
                "SELECT DISTINCT institute_id FROM sys_users "
                "WHERE institute_id IS NOT NULL AND TRIM(institute_id) <> '' "
                "LIMIT 200"
            )
        ).scalars().all()
        for inst in rows:
            cleaned = str(inst or "").strip()
            if cleaned:
                found.add(cleaned)
    except Exception:
        pass

    try:
        from ..services.qc_reference_catalog_service import _resolve_registry_table

        table_ref = _resolve_registry_table(session)
        if table_ref:
            cfg_keys = session.execute(
                text(
                    f"SELECT config_key FROM {table_ref} "
                    "WHERE namespace = :ns LIMIT 500"
                ),
                {"ns": CATALOG_REGISTRY_NAMESPACE},
            ).scalars().all()
            for cfg_key in cfg_keys:
                raw = str(cfg_key or "")
                if ":" in raw:
                    inst = raw.rsplit(":", 1)[0].strip()
                    if inst:
                        found.add(inst)
    except Exception:
        pass

    try:
        defaults = get_clinical_defaults()
        for candidate in (defaults.hospital_name, defaults.saved_result_case_institute):
            cleaned = str(candidate or "").strip()
            if cleaned:
                found.add(cleaned)
    except Exception:
        pass

    return tuple(sorted(found))


def _resolve_catalog_access(
    current_user: Mapping[str, Any],
    requested_institute_id: Optional[str],
    *,
    write: bool,
) -> CatalogAccessContext:
    """只以持久化账号的角色与机构做授权裁定，不信任 JWT/请求体中的角色声明。"""
    from ..database.connection import SessionLocal

    actor_id = _current_user_id(current_user)
    if not actor_id:
        raise HTTPException(status_code=403, detail="缺少可信账号身份")

    if requested_institute_id is not None and requested_institute_id != requested_institute_id.strip():
        raise HTTPException(status_code=422, detail="机构标识不能包含前后空白字符")
    req_inst = str(requested_institute_id or "").strip()

    try:
        if SessionLocal is None:
            raise RuntimeError("account_store_unavailable")
        with SessionLocal() as session:
            actor = _person(session, actor_id)
            roles = set(actor.get("roles") or ())
            raw_inst = actor.get("institute_id")
            if isinstance(raw_inst, str) and raw_inst and raw_inst != raw_inst.strip():
                if "sync_admin" not in roles:
                    raise HTTPException(status_code=403, detail="账号缺少可信机构范围")
            actor_inst = raw_inst.strip() if isinstance(raw_inst, str) else ""
            actor_name = str(actor.get("name") or current_user.get("name") or actor_id).strip()

            is_demo = _is_demo_principal(current_user, actor)
            if write and is_demo:
                raise HTTPException(status_code=403, detail="演示账号禁止修改质控资料目录")

            is_global_admin = ("sync_admin" in roles) or (
                bool(roles & {"admin", "super_admin"}) and not actor_inst
            )
            if is_global_admin:
                available = _discover_available_institutes(session)
                if req_inst and req_inst not in available:
                    available = tuple(sorted({*available, req_inst}))
                if write and not req_inst:
                    raise HTTPException(
                        status_code=422,
                        detail="全局管理员修改目录前请先选择目标院区",
                    )
                return CatalogAccessContext(
                    actor_id=actor_id,
                    actor_name=actor_name,
                    institute_id=req_inst,
                    can_edit=not is_demo,
                    is_global_admin=True,
                    available_institutes=available,
                )

            if roles & _MANAGER_ROLES:
                if not actor_inst:
                    raise HTTPException(status_code=403, detail="账号缺少可信机构范围")
                if req_inst and req_inst != actor_inst:
                    raise HTTPException(status_code=403, detail="无权访问其他机构的质控资料目录")
                return CatalogAccessContext(
                    actor_id=actor_id,
                    actor_name=actor_name,
                    institute_id=actor_inst,
                    can_edit=not is_demo,
                    is_global_admin=False,
                    available_institutes=(actor_inst,),
                )

            if roles & _READONLY_ROLES:
                if not actor_inst:
                    raise HTTPException(status_code=403, detail="账号缺少可信机构范围")
                if req_inst and req_inst != actor_inst:
                    raise HTTPException(status_code=403, detail="无权访问其他机构的质控资料目录")
                if write:
                    raise HTTPException(status_code=403, detail="当前角色仅支持只读查看质控资料目录")
                return CatalogAccessContext(
                    actor_id=actor_id,
                    actor_name=actor_name,
                    institute_id=actor_inst,
                    can_edit=False,
                    is_global_admin=False,
                    available_institutes=(actor_inst,),
                )

            raise HTTPException(status_code=403, detail="无权访问质控资料目录配置")
    except RectificationError:
        raise HTTPException(status_code=403, detail="账号或机构权限无效") from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("质控资料目录权限校验失败")
        raise HTTPException(status_code=503, detail="账号机构权限来源暂不可用") from None


def _raise_catalog_http_error(exc: CatalogError) -> None:
    if exc.details:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": exc.code,
                "message": exc.message,
                **exc.details,
            },
        ) from None
    raise HTTPException(status_code=exc.status_code, detail=exc.message) from None


@router.get("")
async def get_reference_catalog_summaries(
    request: Request,
    institute_id: Optional[str] = Query(default=None, max_length=120),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """获取 4 份质控资料目录的汇总统计、版本哈希与当前账号编辑权限。"""
    access = await run_in_threadpool(
        _resolve_catalog_access, current_user, institute_id, write=False
    )
    try:
        data = await run_in_threadpool(
            list_catalog_summaries,
            access.institute_id,
            can_edit=access.can_edit,
            available_institutes=access.available_institutes,
        )
        data["is_global_admin"] = access.is_global_admin
        return success_response(
            data=data,
            message="获取质控资料目录概览成功",
            trace_id=get_trace_id(request),
        )
    except CatalogError as exc:
        _raise_catalog_http_error(exc)


@router.get("/{catalog_key}/items")
async def get_reference_catalog_items(
    catalog_key: str,
    request: Request,
    institute_id: Optional[str] = Query(default=None, max_length=120),
    keyword: str = Query(default="", max_length=100),
    category: str = Query(default="", max_length=64),
    effective_level: str = Query(default="", max_length=16),
    source: str = Query(default="", max_length=32, description="all | modified | baseline | overridden | custom | disabled"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """分页查询指定质控资料目录（内置基线 + 院区增量覆盖合并视图）。"""
    access = await run_in_threadpool(
        _resolve_catalog_access, current_user, institute_id, write=False
    )
    try:
        data = await run_in_threadpool(
            query_catalog_items,
            access.institute_id,
            catalog_key,
            keyword=keyword,
            category=category,
            effective_level=effective_level,
            source_filter=source,
            page=page,
            page_size=page_size,
        )
        data["can_edit"] = bool(access.can_edit and access.institute_id)
        data["is_global_admin"] = access.is_global_admin
        return success_response(
            data=data,
            message="获取质控资料目录条目成功",
            trace_id=get_trace_id(request),
        )
    except CatalogError as exc:
        _raise_catalog_http_error(exc)


@router.get("/{catalog_key}/template")
async def download_reference_catalog_template(
    catalog_key: str,
    institute_id: Optional[str] = Query(default=None, max_length=120),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """下载指定目录的 UTF-8 BOM CSV 导入模板。"""
    await run_in_threadpool(
        _resolve_catalog_access, current_user, institute_id, write=False
    )
    try:
        filename, content = build_catalog_csv_template(catalog_key)
    except CatalogError as exc:
        _raise_catalog_http_error(exc)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


@router.put("/{catalog_key}/items")
async def upsert_reference_catalog_item(
    catalog_key: str,
    payload: CatalogItemUpsertRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """新增院区自定义条目或覆盖内置基线条目（带 revision 乐观锁）。"""
    access = await run_in_threadpool(
        _resolve_catalog_access, current_user, payload.institute_id, write=True
    )
    item_payload = {
        "code": payload.code,
        "name": payload.name,
        "category": payload.category,
        "effective_level": payload.effective_level,
        "aliases": payload.aliases,
        "exclude_terms": payload.exclude_terms,
        "note": payload.note,
    }
    try:
        data = await run_in_threadpool(
            upsert_catalog_item,
            access.institute_id,
            catalog_key,
            item_payload,
            actor_id=access.actor_id,
            actor_name=access.actor_name,
            expected_revision=payload.expected_revision,
            change_reason=payload.change_reason,
        )
        return success_response(
            data=data,
            message="保存目录条目成功，变更仅对新发起的质控任务生效",
            trace_id=get_trace_id(request),
        )
    except CatalogError as exc:
        _raise_catalog_http_error(exc)


@router.post("/{catalog_key}/items/status")
async def update_reference_catalog_item_status(
    catalog_key: str,
    payload: CatalogItemStatusRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """停用基线条目、还原基线默认、或删除自定义条目。"""
    access = await run_in_threadpool(
        _resolve_catalog_access, current_user, payload.institute_id, write=True
    )
    try:
        data = await run_in_threadpool(
            update_catalog_item_status,
            access.institute_id,
            catalog_key,
            payload.item_key,
            payload.action,
            actor_id=access.actor_id,
            actor_name=access.actor_name,
            expected_revision=payload.expected_revision,
            change_reason=payload.change_reason,
        )
        return success_response(
            data=data,
            message="更新目录条目状态成功，变更仅对新发起的质控任务生效",
            trace_id=get_trace_id(request),
        )
    except CatalogError as exc:
        _raise_catalog_http_error(exc)


@router.post("/{catalog_key}/import")
async def import_reference_catalog_csv(
    catalog_key: str,
    request: Request,
    file: UploadFile = File(...),
    mode: str = Form(default="merge"),
    institute_id: Optional[str] = Form(default=None),
    expected_revision: Optional[int] = Form(default=None),
    change_reason: str = Form(default=""),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """批量导入 CSV（支持 UTF-8 / UTF-8 BOM / GBK，全量预检通过后原子写入）。"""
    access = await run_in_threadpool(
        _resolve_catalog_access, current_user, institute_id, write=True
    )
    raw_bytes = await file.read()
    try:
        data = await run_in_threadpool(
            import_catalog_csv,
            access.institute_id,
            catalog_key,
            raw_bytes,
            mode=mode,
            actor_id=access.actor_id,
            actor_name=access.actor_name,
            expected_revision=expected_revision,
            change_reason=change_reason,
        )
        return success_response(
            data=data,
            message="CSV 导入成功，变更仅对新发起的质控任务生效",
            trace_id=get_trace_id(request),
        )
    except CatalogError as exc:
        _raise_catalog_http_error(exc)


@router.post("/{catalog_key}/reset")
async def reset_reference_catalog(
    catalog_key: str,
    payload: CatalogResetRequest,
    request: Request,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """清空本院在该目录下的全部自定义覆盖与停用项，恢复系统内置基线。"""
    access = await run_in_threadpool(
        _resolve_catalog_access, current_user, payload.institute_id, write=True
    )
    try:
        data = await run_in_threadpool(
            reset_catalog_to_baseline,
            access.institute_id,
            catalog_key,
            actor_id=access.actor_id,
            actor_name=access.actor_name,
            expected_revision=payload.expected_revision,
            change_reason=payload.change_reason,
        )
        return success_response(
            data=data,
            message="已恢复内置默认基线，变更仅对新发起的质控任务生效",
            trace_id=get_trace_id(request),
        )
    except CatalogError as exc:
        _raise_catalog_http_error(exc)
