"""临床演示病区个人会话持久化与受限范围重置仓储。

隔离红线：
1. 演示会话按 actor_id 隔离，默认关闭（demo_mode='official'）。
2. 重置操作强校验 state_source_id 必须为 `demo:*` 命名空间，严禁触碰任何正式数据源
   （independent_cdm / legacy_pg）或其他账号的演示状态。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Iterator

from sqlalchemy import delete, inspect as sa_inspect, select, text
from sqlalchemy.orm import Session

from ...database.connection import SessionLocal
from ...database.models.clinical_demo_ward import (
    ClinicalDemoWardSession,
    create_clinical_demo_ward_tables,
)
from ...database.models.ward_assistant import (
    WardDailyNoteDraft,
    WardPatientState,
    WardTodoItem,
    sqlite_has_qc_schema,
)
from .clock import is_demo_source_id

# 仅当无数据库 SessionLocal（纯内存单测）时作为回退
_MEMORY_SESSIONS: dict[str, dict[str, Any]] = {}
_MEMORY_LOCK = RLock()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


@contextmanager
def _session_scope(session: Session | None = None) -> Iterator[tuple[Session | None, bool]]:
    if session is not None:
        bind = session.get_bind()
        if getattr(getattr(bind, "dialect", None), "name", "") == "sqlite":
            with bind.connect() as probe_conn:
                has_qc = sqlite_has_qc_schema(probe_conn)
            if not has_qc:
                session.connection(execution_options={"schema_translate_map": {"qc": None}})
        yield session, False
        return
    if SessionLocal is None:
        yield None, False
        return
    db = SessionLocal()
    try:
        bind = db.get_bind()
        dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
        if dialect_name == "sqlite":
            create_clinical_demo_ward_tables(bind)
            with bind.connect() as probe_conn:
                has_qc = sqlite_has_qc_schema(probe_conn)
            if not has_qc:
                db.connection(execution_options={"schema_translate_map": {"qc": None}})
        yield db, True
    finally:
        db.close()


def get_actor_demo_session(
    actor_id: str,
    *,
    session: Session | None = None,
) -> dict[str, Any]:
    """读取账号当前演示会话（未配置时默认 official 关闭）。"""
    clean_actor = str(actor_id or "").strip()
    if not clean_actor:
        return {"actor_id": "", "demo_mode": "official", "ward_id": "", "demo_clock": "", "updated_at": None}

    with _session_scope(session) as (db, _owns):
        if db is None:
            with _MEMORY_LOCK:
                row = _MEMORY_SESSIONS.get(clean_actor)
                if row is None:
                    return {
                        "actor_id": clean_actor,
                        "demo_mode": "official",
                        "ward_id": "",
                        "demo_clock": "",
                        "updated_at": None,
                    }
                return dict(row)
        try:
            obj = db.execute(
                select(ClinicalDemoWardSession).where(ClinicalDemoWardSession.actor_id == clean_actor)
            ).scalar_one_or_none()
        except Exception:
            # 表尚未迁移（如老库只读检查）时安全降级为默认关闭 official
            return {
                "actor_id": clean_actor,
                "demo_mode": "official",
                "ward_id": "",
                "demo_clock": "",
                "updated_at": None,
            }
        if obj is None:
            return {
                "actor_id": clean_actor,
                "demo_mode": "official",
                "ward_id": "",
                "demo_clock": "",
                "updated_at": None,
            }
        return {
            "actor_id": obj.actor_id,
            "demo_mode": obj.demo_mode or "official",
            "ward_id": obj.ward_id or "",
            "demo_clock": obj.demo_clock or "",
            "updated_at": obj.updated_at.isoformat(timespec="seconds") if obj.updated_at else None,
        }


def save_actor_demo_session(
    *,
    actor_id: str,
    demo_mode: str,
    ward_id: str,
    demo_clock: str,
    session: Session | None = None,
) -> dict[str, Any]:
    clean_actor = str(actor_id or "").strip()
    if not clean_actor:
        raise ValueError("actor_id_required")
    if demo_mode not in {"official", "standard", "historical"}:
        raise ValueError("invalid_demo_mode")
    now = _utc_now()

    with _session_scope(session) as (db, owns):
        if db is None:
            payload = {
                "actor_id": clean_actor,
                "demo_mode": demo_mode,
                "ward_id": ward_id if demo_mode != "official" else "",
                "demo_clock": demo_clock if demo_mode != "official" else "",
                "updated_at": now.isoformat(timespec="seconds"),
            }
            with _MEMORY_LOCK:
                _MEMORY_SESSIONS[clean_actor] = dict(payload)
            return payload

        obj = db.execute(
            select(ClinicalDemoWardSession).where(ClinicalDemoWardSession.actor_id == clean_actor)
        ).scalar_one_or_none()
        saved_ward = ward_id if demo_mode != "official" else ""
        saved_clock = demo_clock if demo_mode != "official" else ""
        if obj is None:
            obj = ClinicalDemoWardSession(
                actor_id=clean_actor,
                demo_mode=demo_mode,
                ward_id=saved_ward,
                demo_clock=saved_clock,
                updated_at=now,
            )
            db.add(obj)
        else:
            obj.demo_mode = demo_mode
            obj.ward_id = saved_ward
            obj.demo_clock = saved_clock
            obj.updated_at = now
        payload = {
            "actor_id": clean_actor,
            "demo_mode": demo_mode,
            "ward_id": saved_ward,
            "demo_clock": saved_clock,
            "updated_at": now.isoformat(timespec="seconds"),
        }
        if owns:
            db.commit()
        else:
            db.flush()
        return payload


def reset_actor_demo_ward_state(
    *,
    actor_id: str,
    state_source_id: str,
    session: Session | None = None,
) -> dict[str, int]:
    """仅清理当前授权账号在指定演示病区（demo:*）下的个人状态、待办、病程草稿、出院草稿与演示 MDT 记录。"""
    clean_actor = str(actor_id or "").strip()
    clean_source = str(state_source_id or "").strip().lower()
    if not clean_actor:
        raise ValueError("actor_id_required")
    if not clean_source or not is_demo_source_id(clean_source):
        raise ValueError("cannot_reset_non_demo_source")

    deleted = {
        "patient_states": 0,
        "todos": 0,
        "daily_note_drafts": 0,
        "discharge_drafts": 0,
        "mdt_materials": 0,
    }

    # 1. 清理管床个人态 / 待办 / 今日病程草稿（严格限定 actor_id + demo:* clinical_source_id）
    with _session_scope(session) as (db, owns):
        if db is not None:
            conn = db.connection()
            inspector = sa_inspect(conn)
            dialect_name = getattr(getattr(conn, "dialect", None), "name", "")
            has_qc = sqlite_has_qc_schema(conn) if dialect_name == "sqlite" else True
            check_schema = None if (dialect_name == "sqlite" and not has_qc) else "qc"

            if inspector.has_table("ward_patient_state", schema=check_schema):
                res = db.execute(
                    delete(WardPatientState).where(
                        WardPatientState.actor_id == clean_actor,
                        WardPatientState.clinical_source_id == clean_source,
                    )
                )
                deleted["patient_states"] = int(res.rowcount or 0)

            if inspector.has_table("ward_todo_item", schema=check_schema):
                res = db.execute(
                    delete(WardTodoItem).where(
                        WardTodoItem.actor_id == clean_actor,
                        WardTodoItem.clinical_source_id == clean_source,
                    )
                )
                deleted["todos"] = int(res.rowcount or 0)

            if inspector.has_table("ward_daily_note_draft", schema=check_schema):
                res = db.execute(
                    delete(WardDailyNoteDraft).where(
                        WardDailyNoteDraft.actor_id == clean_actor,
                        WardDailyNoteDraft.clinical_source_id == clean_source,
                    )
                )
                deleted["daily_note_drafts"] = int(res.rowcount or 0)

            # PG 环境下同步清理该账号在该演示命名空间下的 MDT 演示记录（不触碰正式 MDT）
            if dialect_name == "postgresql" and inspector.has_table("mdt_material", schema="qc"):
                mat_rows = db.execute(
                    text(
                        "SELECT material_id, job_id FROM qc.mdt_material "
                        "WHERE created_by = :actor AND source_id = :src"
                    ),
                    {"actor": clean_actor, "src": clean_source},
                ).fetchall()
                mat_ids = [str(r[0]) for r in mat_rows]
                job_ids = [str(r[1]) for r in mat_rows if r[1]]
                if mat_ids:
                    if inspector.has_table("mdt_material_event", schema="qc"):
                        db.execute(
                            text("DELETE FROM qc.mdt_material_event WHERE material_id = ANY(:mids)"),
                            {"mids": mat_ids},
                        )
                    del_mdt = db.execute(
                        text(
                            "DELETE FROM qc.mdt_material WHERE created_by = :actor AND source_id = :src"
                        ),
                        {"actor": clean_actor, "src": clean_source},
                    )
                    deleted["mdt_materials"] = int(del_mdt.rowcount or 0)
                if job_ids and inspector.has_table("qc_async_jobs", schema="qc"):
                    if inspector.has_table("qc_async_job_events", schema="qc"):
                        db.execute(
                            text("DELETE FROM qc.qc_async_job_events WHERE job_id = ANY(:jids)"),
                            {"jids": job_ids},
                        )
                    db.execute(
                        text(
                            "DELETE FROM qc.qc_async_jobs "
                            "WHERE id = ANY(:jids) AND requested_by = :actor AND source_module = 'mdt'"
                        ),
                        {"jids": job_ids, "actor": clean_actor},
                    )

            if owns:
                db.commit()
            else:
                db.flush()

    # 2. 清理演示待办版本快照及出院记录草稿会话（仅清 actor_id + demo:* 命名空间前缀，绝不动正式草稿）
    try:
        from ..ward_assistant.state_store import clear_demo_todo_history

        clear_demo_todo_history(actor_id=clean_actor, clinical_source_id=clean_source)
    except Exception:
        pass
    try:
        from ..discharge_record_gen.draft_store import clear_scoped_sessions

        deleted["discharge_drafts"] = int(
            clear_scoped_sessions(clean_actor, source_scope=clean_source)
        )
    except Exception:
        pass

    return deleted
