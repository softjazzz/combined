"""审核后的导出事务。渲染不占行锁，发送前重新核验权限与归档状态。"""

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import doctor_case_scope
from ..case_material_snapshot import fingerprint, source_binding
from ..clinical_source_contract import KEYS
from ..user_scope_owner import user_owner_options
from . import export
from .access import export_enabled
from .context import source_outdated
from .export_types import ExportBlocked
from .length import blocks
from .privacy import PrivacyBlocked, identities
from .repository import audit
from .snapshot import parse_time
from .validation import resolve_structured_evidence


def _effective_export_time() -> datetime:
    from ..clinical_demo_ward.clock import effective_hospital_now_aware

    return effective_hospital_now_aware()


def _norm_field(value) -> str:
    return " ".join(str(value or "").split()).strip()


def _displayed_structured_rows_mutated(content: dict, evidence: dict, sources) -> bool:
    """确定性核对已签署材料展示的原始检验/检查/医嘱表格行是否与当前源表实质篡改不一致。"""
    if not isinstance(content, dict):
        return False
    live = resolve_structured_evidence(
        sources,
        saved_structured=(evidence or {}).get("structured") if isinstance(evidence, dict) else None,
        saved_tables=content,
    )
    table_specs = (
        ("labs", ("item_name", "value", "unit")),
        ("exams", ("exam_name", "conclusion")),
        ("orders", ("drug_name", "dose", "unit", "frequency", "route")),
    )
    for table_key, fields in table_specs:
        rows = content.get(table_key)
        if not isinstance(rows, list):
            continue
        for item in rows:
            if not isinstance(item, dict):
                continue
            ref = item.get("fact_id")
            if not ref:
                continue
            current = live.get(ref)
            if not current:
                return True
            for field in fields:
                if field in item and _norm_field(item.get(field)) != _norm_field(current.get(field)):
                    return True
    return False


def can_export(row):
    signed = row.get("signature") or {}
    return bool(
        export_enabled()
        and row["status"] == "reviewed"
        and row["reviewed_at"]
        and row["reviewed_by"]
        and signed.get("revision") == row["revision"]
        and signed.get("content_hash") == fingerprint(row["content_json"])
        and signed.get("input_hash") == row["dedup_key"]
        and signed.get("scene") == row["inputs_json"]["scene"]
        and row["mode"] == row["inputs_json"]["mode"]
        and parse_time(row["cutoff_time"]) == parse_time(row["inputs_json"]["cutoff_time"])
    )


def _accounts(row, *actors):
    # 机构内按持久 ID 查询，不能用申请人传来的姓名或同名账号代替审核人。
    user = doctor_case_scope.SysUser
    with doctor_case_scope.SessionLocal() as session:
        records = session.execute(
            select(user.id, user.display_name, user.department).where(
                user.institute_id == row["institute_id"], user.id.in_(actors)
            ),
            execution_options=user_owner_options(session),
        )
        return {r.id: (r.display_name, r.department) for r in records}


def review_declaration(row, accounts=None):
    if row["status"] not in ("reviewed", "archived"):
        return ""
    signed = row.get("signature") or {}
    if signed.get("signer_role") == "功能演示审核":
        return "AI 辅助生成，以原始病历为准，已由功能演示账号审核（演示草稿，非正式电子签名）。"
    name = "科主任" if signed.get("signer_role") == "科主任" else "授权医师"
    if row["inputs_json"]["scene"] == "internal" and row["reviewed_by"]:
        if accounts is None:
            accounts = _accounts(row, row["reviewed_by"])
        name = accounts.get(row["reviewed_by"], (name,))[0] or name
    return f"AI 辅助生成，以原始病历为准，已由{name}审核。"


def _prepare(service, row):
    external = row["inputs_json"]["scene"] != "internal"
    ctx = service.load_context(row, for_export=external)
    if _displayed_structured_rows_mutated(row["content_json"], row["evidence_json"], ctx.sources):
        raise ExportBlocked()
    accounts = _accounts(row, service.actor, row["reviewed_by"], row["created_by"])
    actor, dept = accounts.get(service.actor, ("", ""))
    if getattr(service, "is_demo", False):
        actor = actor or str((service.user or {}).get("display_name") or "").strip() or "功能演示账号"
        dept = dept or str((service.user or {}).get("department") or "").strip() or "功能演示"
    elif not actor or not dept:
        raise HTTPException(403, "无法核实导出人和科室")
    admission = ctx.snapshot.admission_time
    if external and fingerprint(admission.isoformat()) != row["signature"].get("admission_hash"):
        raise ExportBlocked()
    staff = (*ctx.staff_names, *(name for name, _ in accounts.values() if name))
    role = "功能演示账号" if getattr(service, "is_demo", False) else ("科主任" if service.director else "主管医师")
    return export.ReviewedMaterial(
        content=row["content_json"],
        version=row["version"],
        revision=row["revision"],
        scene=row["inputs_json"]["scene"],
        mode=row["mode"],
        cutoff=row["cutoff_time"],
        admission_time=admission,
        declaration=review_declaration(row, accounts),
        exporter=role if external else actor,
        department=dept,
        exported_at=_effective_export_time(),
        patient_ids=identities(ctx.privacy) if external else (),
        staff_names=staff,
        source_outdated=source_outdated(
            ctx,
            row["source_content_hash"],
            legacy_ok=row["content_json"].get("schema_version") != "mdt-v3",
        ),
    )


def export_reviewed(service, material_id, options: export.ExportOptions) -> bytes:
    # 未获得病例和材料权限的请求不在目标材料上落事件，避免通过猜测 ID 跨病例写入。
    row = service.load_material(material_id, for_export=True)
    signed = row.get("signature") or {}
    scene = signed.get("scene", row["inputs_json"].get("scene"))
    info = dict(
        format=options.format,
        revision=options.revision,
        with_ai_appendix=options.with_ai_appendix,
        scene=scene if scene in export.SCENES else "unknown",
    )
    try:
        if options.revision != row["revision"] or not can_export(row):
            raise HTTPException(409, "mdt_export_unavailable")
        material = _prepare(service, row)
        view = export.build_export_view(material, options)
        data = export.render_export(view, options.format)
        if not isinstance(data, bytes) or not data:
            raise ExportBlocked()
        with Session(service.engine) as session, session.begin():
            service.lock_version(session, row)
            if (
                not export_enabled()
                or source_binding(tuple(service.case[k] for k in KEYS)) != row["source_binding"]
            ):
                raise HTTPException(409, "mdt_source_changed")
            audit(session, material_id, service.actor, "export", **info)
        return data
    except HTTPException as exc:
        status = exc.status_code
        code = {403: "access_revoked", 409: "material_changed"}.get(status, "export_unavailable")
    except (ExportBlocked, PrivacyBlocked):
        status, code = 422, "export_blocked"
    except Exception:
        status, code = 503, "export_failed"
    # 审计提交出错也不得发送文件。失败事件不携带异常文本、文件内容或下载地址。
    with Session(service.engine) as session, session.begin():
        audit(
            session,
            material_id,
            service.actor,
            "export_failed",
            error_code=code,
            **info,
        )
    raise HTTPException(status, "mdt_" + code)
