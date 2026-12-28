"""AI 管床助手 V1.1 个人工作态、待办与今日病程草稿持久化仓储（qc schema）。

安全与业务红线：
1. 所有记录严格按 `(actor_id, institute_id, clinical_source_id)` 隔离，跨账号/跨机构/跨数据源互不可见。
2. 今日病程草稿写操作通过 `expected_revision` 乐观锁防双标签页覆盖，冲突抛 `WardDraftConflictError`。
3. 待办支持 `source_ref_hash` 幂等防重、一键延至明日（按院区 +08:00 业务日），
   `completed_at` 仅在医生手动确认时写入，严禁系统自动核销。
4. 全局「上次查看」水位线复用 `ward_patient_state` 哨兵记录 `(__GLOBAL__, __ROSTER__)`。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import re
from typing import Any, Callable, Iterator, Mapping, Sequence
import uuid

from sqlalchemy import and_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...database.connection import SessionLocal
from ...database.models.ward_assistant import (
    WardDailyNoteDraft,
    WardPatientState,
    WardTodoItem,
    sqlite_has_qc_schema,
)

GLOBAL_WATERMARK_PATIENT_ID = "__GLOBAL__"
GLOBAL_WATERMARK_VISIT_ID = "__ROSTER__"
GLOBAL_INSTITUTE_SENTINEL = "__ALL__"

VALID_TODO_CATEGORIES = frozenset(
    {"review", "pending_report", "consult", "pre_op", "discharge", "memo"}
)
VALID_TODO_SOURCE_TYPES = frozenset(
    {"manual", "plan_tracking", "daily_note_plan", "mdt_handoff"}
)
VALID_TODO_STATUSES = frozenset({"open", "done", "deferred", "archived"})
VALID_NOTE_TYPES = frozenset({"daily_course", "senior_round"})

_SHANGHAI_TZ = timezone(timedelta(hours=8))
_WS_PUNCT_RE = re.compile(r"[\s,，。.;；:：!！?？、\-_/\\()（）\[\]【】]+")
_SAFE_MODEL_INFO_KEYS = frozenset(
    {
        "model",
        "provider",
        "elapsed_ms",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "prompt_version",
        "mode",
        "rewritten",
    }
)


class WardDraftConflictError(RuntimeError):
    """今日病程草稿乐观锁版本冲突（路由层映射 HTTP 409）。"""

    def __init__(
        self,
        *,
        expected_revision: int,
        current_revision: int,
        updated_at: str | None = None,
        server_draft: Mapping[str, Any] | None = None,
    ) -> None:
        self.expected_revision = int(expected_revision)
        self.current_revision = int(current_revision)
        self.updated_at = updated_at
        self.server_draft = dict(server_draft) if isinstance(server_draft, Mapping) else None
        self.message = (
            f"病程草稿版本冲突：本地预期版本 {self.expected_revision}，"
            f"服务端最新版本为 {self.current_revision}，已保留当前手稿，请刷新对照后再保存"
        )
        super().__init__(self.message)

    def to_detail(self) -> dict[str, Any]:
        return {
            "code": "ward_draft_revision_conflict",
            "message": self.message,
            "expected_revision": self.expected_revision,
            "current_revision": self.current_revision,
            "updated_at": self.updated_at,
            "server_draft": self.server_draft,
        }


def hospital_now() -> datetime:
    """院区东八区当前时间（tz-aware）；演示病区模式下返回统一演示业务时钟。"""
    from ..clinical_demo_ward.clock import effective_hospital_now_aware

    return effective_hospital_now_aware()


def hospital_today() -> date:
    """院区东八区当前业务日。"""
    return hospital_now().date()


def _utc_now() -> datetime:
    from ..clinical_demo_ward.clock import get_demo_utc_now

    return get_demo_utc_now()


def _demo_cutoff_utc() -> datetime | None:
    from ..clinical_demo_ward.clock import get_demo_utc_now, is_demo_active

    return get_demo_utc_now() if is_demo_active() else None


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_hospital_iso(dt: datetime | None) -> str | None:
    utc_dt = _as_utc(dt)
    if utc_dt is None:
        return None
    return utc_dt.astimezone(_SHANGHAI_TZ).isoformat(timespec="seconds")


def _parse_date(value: date | str | None, *, default: date | None = None) -> date:
    if value is None or (isinstance(value, str) and not value.strip()):
        if default is not None:
            return default
        return hospital_today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()[:10]
    return date.fromisoformat(raw)


def _require_non_empty(value: str | None, field_name: str) -> str:
    clean = str(value or "").strip()
    if not clean:
        raise ValueError(f"{field_name} 不能为空")
    return clean


def _sanitize_model_info(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        return None
    sanitized: dict[str, Any] = {}
    for k in _SAFE_MODEL_INFO_KEYS:
        if k in raw and raw[k] is not None:
            val = raw[k]
            if isinstance(val, (str, int, float, bool)):
                sanitized[k] = val
    return sanitized


@contextmanager
def _session_scope(session: Session | None = None) -> Iterator[tuple[Session, bool]]:
    """提供会话上下文；仅在 SQLite 且未挂载 qc schema 时启用 schema_translate_map({'qc': None})。

    兼容三种 SQLite 调用形态：
    1. 内部新建会话（owns=True）
    2. 外部传入未开启事务的 Session
    3. 外部传入已处于事务中的 Session（通过绑定同一底层连接并挂载 schema_translate_map 的派生 Session 执行，
       不触发 SAWarning 也不破坏外部事务或已 ATTACH 的 qc schema）。
    """
    owns = session is None
    if owns:
        if SessionLocal is None:
            raise RuntimeError("业务数据库未初始化，无法读写管床助手状态")
        sess = SessionLocal()
    else:
        sess = session
    assert sess is not None
    wrapper_sess: Session | None = None
    try:
        bind = sess.get_bind()
        target_sess = sess
        if getattr(getattr(bind, "dialect", None), "name", "") == "sqlite":
            if sess.in_transaction():
                conn = sess.connection()
                if not sqlite_has_qc_schema(conn):
                    existing_map = conn.get_execution_options().get("schema_translate_map")
                    if not (isinstance(existing_map, Mapping) and existing_map.get("qc") is None):
                        mapped_conn = conn.execution_options(schema_translate_map={"qc": None})
                        wrapper_sess = Session(bind=mapped_conn, autoflush=False, autocommit=False)
                        target_sess = wrapper_sess
            else:
                with bind.connect() as probe_conn:
                    has_qc = sqlite_has_qc_schema(probe_conn)
                if not has_qc:
                    sess.connection(execution_options={"schema_translate_map": {"qc": None}})
        yield target_sess, owns
        if wrapper_sess is not None:
            wrapper_sess.flush()
        if owns:
            sess.commit()
    except Exception:
        if owns:
            sess.rollback()
        raise
    finally:
        if wrapper_sess is not None:
            wrapper_sess.expunge_all()
        if owns:
            sess.close()


def _serialize_state(row: WardPatientState) -> dict[str, Any]:
    return {
        "state_id": row.state_id,
        "actor_id": row.actor_id,
        "institute_id": row.institute_id,
        "clinical_source_id": row.clinical_source_id,
        "patient_id": row.patient_id,
        "visit_id": row.visit_id,
        "is_starred": bool(row.is_starred),
        "is_priority": bool(row.is_priority),
        "personal_memo": row.personal_memo or "",
        "shift_handover_note": row.shift_handover_note or "",
        "shift_included": bool(row.shift_included),
        "shift_sort_order": int(row.shift_sort_order if row.shift_sort_order is not None else 1000),
        "last_viewed_at": _to_hospital_iso(row.last_viewed_at),
        "updated_at": _to_hospital_iso(row.updated_at),
    }


def _default_state(
    actor_id: str,
    institute_id: str,
    clinical_source_id: str,
    patient_id: str,
    visit_id: str,
) -> dict[str, Any]:
    return {
        "state_id": None,
        "actor_id": actor_id,
        "institute_id": institute_id,
        "clinical_source_id": clinical_source_id,
        "patient_id": patient_id,
        "visit_id": visit_id,
        "is_starred": False,
        "is_priority": False,
        "personal_memo": "",
        "shift_handover_note": "",
        "shift_included": False,
        "shift_sort_order": 1000,
        "last_viewed_at": None,
        "updated_at": None,
    }


def _serialize_todo(row: WardTodoItem, *, today: date) -> dict[str, Any]:
    due = row.due_date
    tomorrow = today + timedelta(days=1)
    if row.status == "done":
        bucket = "done"
    elif row.status == "archived":
        bucket = "archived"
    elif due < today:
        bucket = "overdue"
    elif due == today:
        bucket = "today"
    elif due == tomorrow:
        bucket = "tomorrow"
    else:
        bucket = "upcoming"
    return {
        "todo_id": row.todo_id,
        "actor_id": row.actor_id,
        "institute_id": row.institute_id,
        "clinical_source_id": row.clinical_source_id,
        "patient_id": row.patient_id,
        "visit_id": row.visit_id,
        "category": row.category,
        "source_type": row.source_type,
        "source_ref_hash": row.source_ref_hash,
        "content": row.content,
        "due_date": due.isoformat() if isinstance(due, date) else str(due),
        "status": row.status,
        "bucket": bucket,
        "is_overdue": bucket == "overdue",
        "completed_at": _to_hospital_iso(row.completed_at),
        "created_at": _to_hospital_iso(row.created_at),
        "updated_at": _to_hospital_iso(row.updated_at),
    }


def _serialize_draft(row: WardDailyNoteDraft) -> dict[str, Any]:
    return {
        "draft_id": row.draft_id,
        "actor_id": row.actor_id,
        "institute_id": row.institute_id,
        "clinical_source_id": row.clinical_source_id,
        "patient_id": row.patient_id,
        "visit_id": row.visit_id,
        "note_type": row.note_type,
        "note_date": row.note_date.isoformat() if isinstance(row.note_date, date) else str(row.note_date),
        "revision": int(row.revision),
        "selected_source_ids": list(row.selected_source_ids_json or []),
        "doctor_supplement": row.doctor_supplement or "",
        "senior_round_fact": dict(row.senior_round_fact_json)
        if isinstance(row.senior_round_fact_json, Mapping)
        else None,
        "draft_title": row.draft_title or "",
        "draft_text": row.draft_text or "",
        "paragraphs": list(row.paragraphs_json or []),
        "citations": list(row.citations_json or []),
        "extracted_plans": list(row.extracted_plans_json or []),
        "quality_checks": dict(row.quality_checks_json or {}),
        "model_info": dict(row.model_info_json) if isinstance(row.model_info_json, Mapping) else None,
        "updated_at": _to_hospital_iso(row.updated_at),
    }


def compute_todo_source_ref_hash(
    source_type: str,
    content: str,
    extra_ref: str = "",
) -> str:
    """对同来源待办文案做归一化 SHA-256，用于幂等防重。"""
    normalized_content = _WS_PUNCT_RE.sub("", str(content or "").strip().lower())
    key = f"{str(source_type or '').strip().lower()}|{normalized_content}|{str(extra_ref or '').strip()}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


# ==================== 1. 病程草稿暂存（乐观锁） ====================


def load_daily_note_draft(
    *,
    actor_id: str,
    institute_id: str,
    clinical_source_id: str,
    patient_id: str,
    visit_id: str,
    note_type: str = "daily_course",
    note_date: date | str | None = None,
    session: Session | None = None,
) -> dict[str, Any] | None:
    actor = _require_non_empty(actor_id, "actor_id")
    inst = _require_non_empty(institute_id, "institute_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    pid = _require_non_empty(patient_id, "patient_id")
    vid = _require_non_empty(visit_id, "visit_id")
    ntype = str(note_type or "daily_course").strip()
    if ntype not in VALID_NOTE_TYPES:
        raise ValueError(f"无效的病程类型: {ntype}")
    ndate = _parse_date(note_date, default=hospital_today())

    with _session_scope(session) as (sess, _owns):
        row = sess.execute(
            select(WardDailyNoteDraft).where(
                and_(
                    WardDailyNoteDraft.actor_id == actor,
                    WardDailyNoteDraft.institute_id == inst,
                    WardDailyNoteDraft.clinical_source_id == src,
                    WardDailyNoteDraft.patient_id == pid,
                    WardDailyNoteDraft.visit_id == vid,
                    WardDailyNoteDraft.note_type == ntype,
                    WardDailyNoteDraft.note_date == ndate,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        cutoff = _demo_cutoff_utc()
        if cutoff is not None:
            upd = _as_utc(row.updated_at)
            if upd is not None and upd > cutoff:
                return None
        return _serialize_draft(row)


def save_daily_note_draft(
    *,
    actor_id: str,
    institute_id: str,
    clinical_source_id: str,
    patient_id: str,
    visit_id: str,
    note_type: str = "daily_course",
    note_date: date | str | None = None,
    expected_revision: int | None = None,
    selected_source_ids: Sequence[str] | None = None,
    doctor_supplement: str | None = None,
    senior_round_fact: Mapping[str, Any] | None = None,
    draft_title: str | None = None,
    draft_text: str | None = None,
    paragraphs: Sequence[Mapping[str, Any]] | None = None,
    citations: Sequence[Mapping[str, Any]] | None = None,
    extracted_plans: Sequence[Mapping[str, Any]] | None = None,
    quality_checks: Mapping[str, Any] | None = None,
    model_info: Mapping[str, Any] | None = None,
    session: Session | None = None,
) -> dict[str, Any]:
    """保存今日病程草稿；支持 expected_revision 乐观锁，冲突抛出 WardDraftConflictError。"""
    actor = _require_non_empty(actor_id, "actor_id")
    inst = _require_non_empty(institute_id, "institute_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    pid = _require_non_empty(patient_id, "patient_id")
    vid = _require_non_empty(visit_id, "visit_id")
    ntype = str(note_type or "daily_course").strip()
    if ntype not in VALID_NOTE_TYPES:
        raise ValueError(f"无效的病程类型: {ntype}")
    ndate = _parse_date(note_date, default=hospital_today())
    now = _utc_now()

    with _session_scope(session) as (sess, owns):
        stmt = select(WardDailyNoteDraft).where(
            and_(
                WardDailyNoteDraft.actor_id == actor,
                WardDailyNoteDraft.institute_id == inst,
                WardDailyNoteDraft.clinical_source_id == src,
                WardDailyNoteDraft.patient_id == pid,
                WardDailyNoteDraft.visit_id == vid,
                WardDailyNoteDraft.note_type == ntype,
                WardDailyNoteDraft.note_date == ndate,
            )
        )
        existing = sess.execute(stmt).scalar_one_or_none()

        if existing is None:
            if expected_revision is not None and int(expected_revision) != 0:
                raise WardDraftConflictError(
                    expected_revision=int(expected_revision),
                    current_revision=0,
                    updated_at=None,
                    server_draft=None,
                )
            new_row = WardDailyNoteDraft(
                draft_id=str(uuid.uuid4()),
                actor_id=actor,
                institute_id=inst,
                clinical_source_id=src,
                patient_id=pid,
                visit_id=vid,
                note_type=ntype,
                note_date=ndate,
                revision=1,
                selected_source_ids_json=[str(x) for x in (selected_source_ids or [])],
                doctor_supplement=str(doctor_supplement or ""),
                senior_round_fact_json=dict(senior_round_fact) if senior_round_fact is not None else None,
                draft_title=str(draft_title or ""),
                draft_text=str(draft_text or ""),
                paragraphs_json=[dict(p) for p in (paragraphs or [])],
                citations_json=[dict(c) for c in (citations or [])],
                extracted_plans_json=[dict(p) for p in (extracted_plans or [])],
                quality_checks_json=dict(quality_checks or {}),
                model_info_json=_sanitize_model_info(model_info),
                updated_at=now,
            )
            try:
                with sess.begin_nested():
                    sess.add(new_row)
                    sess.flush()
            except IntegrityError:
                raced = sess.execute(stmt).scalar_one_or_none()
                raise WardDraftConflictError(
                    expected_revision=int(expected_revision or 0),
                    current_revision=int(raced.revision) if raced else 1,
                    updated_at=_to_hospital_iso(raced.updated_at) if raced else None,
                    server_draft=_serialize_draft(raced) if raced else None,
                ) from None
            if not owns:
                sess.flush()
            return _serialize_draft(new_row)

        current_rev = int(existing.revision)
        if expected_revision is not None and int(expected_revision) != current_rev:
            raise WardDraftConflictError(
                expected_revision=int(expected_revision),
                current_revision=current_rev,
                updated_at=_to_hospital_iso(existing.updated_at),
                server_draft=_serialize_draft(existing),
            )

        values: dict[str, Any] = {
            "revision": current_rev + 1,
            "updated_at": now,
        }
        if selected_source_ids is not None:
            values["selected_source_ids_json"] = [str(x) for x in selected_source_ids]
        if doctor_supplement is not None:
            values["doctor_supplement"] = str(doctor_supplement)
        if senior_round_fact is not None:
            values["senior_round_fact_json"] = dict(senior_round_fact)
        if draft_title is not None:
            values["draft_title"] = str(draft_title)
        if draft_text is not None:
            values["draft_text"] = str(draft_text)
        if paragraphs is not None:
            values["paragraphs_json"] = [dict(p) for p in paragraphs]
        if citations is not None:
            values["citations_json"] = [dict(c) for c in citations]
        if extracted_plans is not None:
            values["extracted_plans_json"] = [dict(p) for p in extracted_plans]
        if quality_checks is not None:
            values["quality_checks_json"] = dict(quality_checks)
        if model_info is not None:
            values["model_info_json"] = _sanitize_model_info(model_info)

        result = sess.execute(
            update(WardDailyNoteDraft)
            .where(
                and_(
                    WardDailyNoteDraft.draft_id == existing.draft_id,
                    WardDailyNoteDraft.revision == current_rev,
                )
            )
            .values(**values)
        )
        if result.rowcount != 1:
            sess.expire(existing)
            raced = sess.execute(stmt).scalar_one_or_none()
            raise WardDraftConflictError(
                expected_revision=int(expected_revision if expected_revision is not None else current_rev),
                current_revision=int(raced.revision) if raced else current_rev,
                updated_at=_to_hospital_iso(raced.updated_at) if raced else None,
                server_draft=_serialize_draft(raced) if raced else None,
            )
        sess.expire(existing)
        refreshed = sess.execute(stmt).scalar_one()
        return _serialize_draft(refreshed)


# ==================== 2. 患者个人状态与水位线 ====================


def get_or_update_patient_state(
    *,
    actor_id: str,
    institute_id: str,
    clinical_source_id: str,
    patient_id: str,
    visit_id: str,
    is_starred: bool | None = None,
    is_priority: bool | None = None,
    personal_memo: str | None = None,
    shift_handover_note: str | None = None,
    shift_included: bool | None = None,
    shift_sort_order: int | None = None,
    session: Session | None = None,
) -> dict[str, Any]:
    actor = _require_non_empty(actor_id, "actor_id")
    inst = _require_non_empty(institute_id, "institute_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    pid = _require_non_empty(patient_id, "patient_id")
    vid = _require_non_empty(visit_id, "visit_id")

    if personal_memo is not None and len(personal_memo) > 1000:
        raise ValueError("个人备忘长度不能超过 1000 字")
    if shift_handover_note is not None and len(shift_handover_note) > 2000:
        raise ValueError("SBAR 交班备注长度不能超过 2000 字")

    has_mutation = any(
        val is not None
        for val in (
            is_starred,
            is_priority,
            personal_memo,
            shift_handover_note,
            shift_included,
            shift_sort_order,
        )
    )

    with _session_scope(session) as (sess, _owns):
        row = sess.execute(
            select(WardPatientState).where(
                and_(
                    WardPatientState.actor_id == actor,
                    WardPatientState.institute_id == inst,
                    WardPatientState.clinical_source_id == src,
                    WardPatientState.patient_id == pid,
                    WardPatientState.visit_id == vid,
                )
            )
        ).scalar_one_or_none()

        if not has_mutation:
            if row is None:
                return _default_state(actor, inst, src, pid, vid)
            cutoff = _demo_cutoff_utc()
            if cutoff is not None:
                upd = _as_utc(row.updated_at)
                if upd is not None and upd > cutoff:
                    return _default_state(actor, inst, src, pid, vid)
                serialized = _serialize_state(row)
                lv = _as_utc(row.last_viewed_at)
                if lv is not None and lv > cutoff:
                    serialized["last_viewed_at"] = None
                return serialized
            return _serialize_state(row)

        now = _utc_now()
        if row is None:
            row = WardPatientState(
                state_id=str(uuid.uuid4()),
                actor_id=actor,
                institute_id=inst,
                clinical_source_id=src,
                patient_id=pid,
                visit_id=vid,
                is_starred=bool(is_starred) if is_starred is not None else False,
                is_priority=bool(is_priority) if is_priority is not None else False,
                personal_memo=str(personal_memo or ""),
                shift_handover_note=str(shift_handover_note or ""),
                shift_included=bool(shift_included) if shift_included is not None else False,
                shift_sort_order=int(shift_sort_order) if shift_sort_order is not None else 1000,
                updated_at=now,
            )
            sess.add(row)
        else:
            if is_starred is not None:
                row.is_starred = bool(is_starred)
            if is_priority is not None:
                row.is_priority = bool(is_priority)
            if personal_memo is not None:
                row.personal_memo = str(personal_memo)
            if shift_handover_note is not None:
                row.shift_handover_note = str(shift_handover_note)
            if shift_included is not None:
                row.shift_included = bool(shift_included)
            if shift_sort_order is not None:
                row.shift_sort_order = int(shift_sort_order)
            row.updated_at = now
        sess.flush()
        return _serialize_state(row)


def load_patient_states_map(
    *,
    actor_id: str,
    institute_id: str | None,
    clinical_source_id: str,
    session: Session | None = None,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """批量加载当前账号在指定数据源下的全部个人管床状态（排除全局水位线哨兵）。"""
    actor = _require_non_empty(actor_id, "actor_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    inst = str(institute_id or "").strip()

    with _session_scope(session) as (sess, _owns):
        conds = [
            WardPatientState.actor_id == actor,
            WardPatientState.clinical_source_id == src,
            WardPatientState.patient_id != GLOBAL_WATERMARK_PATIENT_ID,
        ]
        if inst:
            conds.append(WardPatientState.institute_id == inst)
        rows = sess.execute(select(WardPatientState).where(and_(*conds))).scalars().all()
        cutoff = _demo_cutoff_utc()
        result: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in rows:
            if cutoff is not None:
                upd = _as_utc(r.updated_at)
                if upd is not None and upd > cutoff:
                    continue
            serialized = _serialize_state(r)
            if cutoff is not None:
                lv = _as_utc(r.last_viewed_at)
                if lv is not None and lv > cutoff:
                    serialized["last_viewed_at"] = None
            result[(r.institute_id, r.patient_id, r.visit_id)] = serialized
        return result


def batch_update_handover_order(
    *,
    actor_id: str,
    institute_id: str | None,
    clinical_source_id: str,
    items: Sequence[Mapping[str, Any]],
    clear_unlisted: bool = False,
    session: Session | None = None,
) -> list[dict[str, Any]]:
    """批量保存 SBAR 交班勾选、排序及可选 R 栏手写备注。"""
    actor = _require_non_empty(actor_id, "actor_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    default_inst = str(institute_id or "").strip()
    now = _utc_now()

    with _session_scope(session) as (sess, _owns):
        updated_keys: set[tuple[str, str, str]] = set()
        results: list[dict[str, Any]] = []

        for idx, item in enumerate(items):
            item_inst = _require_non_empty(
                str(item.get("institute_id") or default_inst), "institute_id"
            )
            pid = _require_non_empty(str(item.get("patient_id") or ""), "patient_id")
            vid = _require_non_empty(str(item.get("visit_id") or ""), "visit_id")
            included = bool(item.get("shift_included", True))
            order_val = int(
                item["shift_sort_order"]
                if item.get("shift_sort_order") is not None
                else (idx + 1) * 10
            )
            note = item.get("shift_handover_note")
            if note is not None and len(str(note)) > 2000:
                raise ValueError("SBAR 交班备注长度不能超过 2000 字")

            row = sess.execute(
                select(WardPatientState).where(
                    and_(
                        WardPatientState.actor_id == actor,
                        WardPatientState.institute_id == item_inst,
                        WardPatientState.clinical_source_id == src,
                        WardPatientState.patient_id == pid,
                        WardPatientState.visit_id == vid,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = WardPatientState(
                    state_id=str(uuid.uuid4()),
                    actor_id=actor,
                    institute_id=item_inst,
                    clinical_source_id=src,
                    patient_id=pid,
                    visit_id=vid,
                    shift_included=included,
                    shift_sort_order=order_val,
                    shift_handover_note=str(note or ""),
                    updated_at=now,
                )
                sess.add(row)
            else:
                row.shift_included = included
                row.shift_sort_order = order_val
                if note is not None:
                    row.shift_handover_note = str(note)
                row.updated_at = now
            sess.flush()
            updated_keys.add((item_inst, pid, vid))
            results.append(_serialize_state(row))

        if clear_unlisted:
            conds = [
                WardPatientState.actor_id == actor,
                WardPatientState.clinical_source_id == src,
                WardPatientState.patient_id != GLOBAL_WATERMARK_PATIENT_ID,
                WardPatientState.shift_included.is_(True),
            ]
            if default_inst:
                conds.append(WardPatientState.institute_id == default_inst)
            existing_included = sess.execute(select(WardPatientState).where(and_(*conds))).scalars().all()
            for row in existing_included:
                if (row.institute_id, row.patient_id, row.visit_id) not in updated_keys:
                    row.shift_included = False
                    row.updated_at = now
            sess.flush()

        results.sort(key=lambda x: (x["shift_sort_order"], x["patient_id"], x["visit_id"]))
        return results


def get_global_watermark(
    *,
    actor_id: str,
    institute_id: str | None,
    clinical_source_id: str,
    session: Session | None = None,
) -> datetime | None:
    """获取当前账号在该机构+数据源下的全局「上次查看」水位线（返回东八区 aware datetime）。"""
    actor = _require_non_empty(actor_id, "actor_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    inst_key = str(institute_id or "").strip() or GLOBAL_INSTITUTE_SENTINEL

    with _session_scope(session) as (sess, _owns):
        row = sess.execute(
            select(WardPatientState).where(
                and_(
                    WardPatientState.actor_id == actor,
                    WardPatientState.institute_id == inst_key,
                    WardPatientState.clinical_source_id == src,
                    WardPatientState.patient_id == GLOBAL_WATERMARK_PATIENT_ID,
                    WardPatientState.visit_id == GLOBAL_WATERMARK_VISIT_ID,
                )
            )
        ).scalar_one_or_none()
        if row is None or row.last_viewed_at is None:
            return None
        utc_dt = _as_utc(row.last_viewed_at)
        cutoff = _demo_cutoff_utc()
        if cutoff is not None and utc_dt is not None and utc_dt > cutoff:
            return None
        return utc_dt.astimezone(_SHANGHAI_TZ) if utc_dt is not None else None


def mark_viewed(
    *,
    actor_id: str,
    institute_id: str | None,
    clinical_source_id: str,
    scope: str = "global",
    patient_id: str | None = None,
    visit_id: str | None = None,
    viewed_at: datetime | None = None,
    session: Session | None = None,
) -> dict[str, Any]:
    """推进全局或单患者 `last_viewed_at` 水位线（绝不修改或核销待办）。"""
    actor = _require_non_empty(actor_id, "actor_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    ts = _as_utc(viewed_at) or _utc_now()

    if scope == "case":
        inst_key = _require_non_empty(institute_id, "institute_id")
        pid = _require_non_empty(patient_id, "patient_id")
        vid = _require_non_empty(visit_id, "visit_id")
    else:
        scope = "global"
        inst_key = str(institute_id or "").strip() or GLOBAL_INSTITUTE_SENTINEL
        pid = GLOBAL_WATERMARK_PATIENT_ID
        vid = GLOBAL_WATERMARK_VISIT_ID

    with _session_scope(session) as (sess, _owns):
        row = sess.execute(
            select(WardPatientState).where(
                and_(
                    WardPatientState.actor_id == actor,
                    WardPatientState.institute_id == inst_key,
                    WardPatientState.clinical_source_id == src,
                    WardPatientState.patient_id == pid,
                    WardPatientState.visit_id == vid,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = WardPatientState(
                state_id=str(uuid.uuid4()),
                actor_id=actor,
                institute_id=inst_key,
                clinical_source_id=src,
                patient_id=pid,
                visit_id=vid,
                last_viewed_at=ts,
                updated_at=ts,
            )
            sess.add(row)
        else:
            row.last_viewed_at = ts
            row.updated_at = ts
        sess.flush()
        return {
            "scope": scope,
            "institute_id": "" if inst_key == GLOBAL_INSTITUTE_SENTINEL else inst_key,
            "patient_id": None if scope == "global" else pid,
            "visit_id": None if scope == "global" else vid,
            "last_viewed_at": _to_hospital_iso(ts),
        }


# ==================== 3. 个人管床待办 CRUD ====================


def get_todo_by_id(
    *,
    actor_id: str,
    institute_id: str | None,
    clinical_source_id: str,
    todo_id: str,
    today: date | None = None,
    session: Session | None = None,
) -> dict[str, Any] | None:
    """按本人、机构及数据源定位单条待办（供 PATCH/DELETE 执行当前病例授权核验）。"""
    actor = _require_non_empty(actor_id, "actor_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    tid = _require_non_empty(todo_id, "todo_id")
    inst = str(institute_id or "").strip()
    ref_today = today or hospital_today()

    with _session_scope(session) as (sess, _owns):
        conds = [
            WardTodoItem.todo_id == tid,
            WardTodoItem.actor_id == actor,
            WardTodoItem.clinical_source_id == src,
        ]
        if inst:
            conds.append(WardTodoItem.institute_id == inst)
        row = sess.execute(select(WardTodoItem).where(and_(*conds))).scalar_one_or_none()
        if row is None:
            return None
        return _serialize_todo(row, today=ref_today)


def list_todos(
    *,
    actor_id: str,
    institute_id: str | None,
    clinical_source_id: str,
    status: str | None = None,
    patient_id: str | None = None,
    visit_id: str | None = None,
    category: str | None = None,
    include_archived: bool = False,
    today: date | None = None,
    case_authorizer: Callable[[str, str, str], bool] | None = None,
    session: Session | None = None,
) -> dict[str, Any]:
    """查询本人待办并返回口径一致的分组统计（overdue / today / tomorrow / upcoming / done）。"""
    actor = _require_non_empty(actor_id, "actor_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    inst = str(institute_id or "").strip()
    ref_today = today or hospital_today()

    with _session_scope(session) as (sess, _owns):
        conds = [
            WardTodoItem.actor_id == actor,
            WardTodoItem.clinical_source_id == src,
        ]
        if inst:
            conds.append(WardTodoItem.institute_id == inst)
        if not include_archived:
            conds.append(WardTodoItem.status != "archived")
        if patient_id:
            conds.append(WardTodoItem.patient_id == str(patient_id).strip())
        if visit_id:
            conds.append(WardTodoItem.visit_id == str(visit_id).strip())
        if category:
            cat = str(category).strip()
            if cat not in VALID_TODO_CATEGORIES:
                raise ValueError(f"无效的待办分类: {cat}")
            conds.append(WardTodoItem.category == cat)

        all_rows = (
            sess.execute(
                select(WardTodoItem)
                .where(and_(*conds))
                .order_by(WardTodoItem.due_date.asc(), WardTodoItem.created_at.asc())
            )
            .scalars()
            .all()
        )
        cutoff = _demo_cutoff_utc()
        if cutoff is not None:
            all_rows = [
                r
                for r in all_rows
                if (_as_utc(r.created_at) is None or _as_utc(r.created_at) <= cutoff)
            ]
        serialized_all = [_serialize_todo(r, today=ref_today) for r in all_rows]
        if case_authorizer is not None:
            auth_cache: dict[tuple[str, str, str], bool] = {}
            authorized_all: list[dict[str, Any]] = []
            for item in serialized_all:
                tri = (item["institute_id"], item["patient_id"], item["visit_id"])
                allowed = auth_cache.get(tri)
                if allowed is None:
                    allowed = bool(case_authorizer(*tri))
                    auth_cache[tri] = allowed
                if allowed:
                    authorized_all.append(item)
            serialized_all = authorized_all

        groups: dict[str, list[dict[str, Any]]] = {
            "overdue": [],
            "today": [],
            "tomorrow": [],
            "upcoming": [],
            "done": [],
        }
        for item in serialized_all:
            b = item["bucket"]
            if b in groups:
                groups[b].append(item)

        counts = {
            "open_all": (
                len(groups["overdue"])
                + len(groups["today"])
                + len(groups["tomorrow"])
                + len(groups["upcoming"])
            ),
            "overdue": len(groups["overdue"]),
            "today": len(groups["today"]),
            "tomorrow": len(groups["tomorrow"]),
            "upcoming": len(groups["upcoming"]),
            "done": len(groups["done"]),
        }

        if status:
            st = str(status).strip()
            if st == "active":
                items = [x for x in serialized_all if x["status"] in {"open", "deferred"}]
            elif st in VALID_TODO_STATUSES:
                items = [x for x in serialized_all if x["status"] == st]
            else:
                raise ValueError(f"无效的待办状态筛选: {st}")
        else:
            items = serialized_all

        return {
            "today": ref_today.isoformat(),
            "counts": counts,
            "groups": groups,
            "items": items,
        }


def create_todos(
    *,
    actor_id: str,
    institute_id: str | None,
    clinical_source_id: str,
    items: Sequence[Mapping[str, Any]],
    today: date | None = None,
    session: Session | None = None,
) -> dict[str, Any]:
    """新增单条或批量待办；按 source_ref_hash 幂等防重（不重复入待办）。"""
    actor = _require_non_empty(actor_id, "actor_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    default_inst = str(institute_id or "").strip()
    ref_today = today or hospital_today()
    now = _utc_now()

    created: list[dict[str, Any]] = []
    skipped_duplicates: list[dict[str, Any]] = []

    with _session_scope(session) as (sess, _owns):
        for raw in items:
            item_inst = _require_non_empty(
                str(raw.get("institute_id") or default_inst), "institute_id"
            )
            pid = _require_non_empty(str(raw.get("patient_id") or ""), "patient_id")
            vid = _require_non_empty(str(raw.get("visit_id") or ""), "visit_id")
            content = str(raw.get("content") or "").strip()
            if not content or len(content) > 500:
                raise ValueError("待办内容长度必须为 1-500 字")
            category = str(raw.get("category") or "memo").strip()
            if category not in VALID_TODO_CATEGORIES:
                raise ValueError(f"无效的待办分类: {category}")
            source_type = str(raw.get("source_type") or "manual").strip()
            if source_type not in VALID_TODO_SOURCE_TYPES:
                raise ValueError(f"无效的待办来源: {source_type}")

            default_due = (
                ref_today + timedelta(days=1)
                if source_type == "daily_note_plan"
                else ref_today
            )
            due_dt = _parse_date(raw.get("due_date"), default=default_due)

            explicit_hash = str(raw.get("source_ref_hash") or "").strip()
            if explicit_hash:
                ref_hash: str | None = explicit_hash[:64]
            elif source_type != "manual":
                # 结合来源类型、归一化内容与目标执行日期生成幂等哈希，避免连续两天相同复查任务被误判重复
                ref_hash = compute_todo_source_ref_hash(
                    source_type, content, extra_ref=due_dt.isoformat()
                )
            else:
                ref_hash = None

            if ref_hash is not None:
                existing = sess.execute(
                    select(WardTodoItem).where(
                        and_(
                            WardTodoItem.actor_id == actor,
                            WardTodoItem.institute_id == item_inst,
                            WardTodoItem.clinical_source_id == src,
                            WardTodoItem.patient_id == pid,
                            WardTodoItem.visit_id == vid,
                            WardTodoItem.source_ref_hash == ref_hash,
                            WardTodoItem.status.in_(("open", "deferred")),
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    skipped_duplicates.append(_serialize_todo(existing, today=ref_today))
                    continue

            todo = WardTodoItem(
                todo_id=str(uuid.uuid4()),
                actor_id=actor,
                institute_id=item_inst,
                clinical_source_id=src,
                patient_id=pid,
                visit_id=vid,
                category=category,
                source_type=source_type,
                source_ref_hash=ref_hash,
                content=content,
                due_date=due_dt,
                status="open",
                completed_at=None,
                created_at=now,
                updated_at=now,
            )
            try:
                with sess.begin_nested():
                    sess.add(todo)
                    sess.flush()
            except IntegrityError:
                if ref_hash is not None:
                    raced = sess.execute(
                        select(WardTodoItem).where(
                            and_(
                                WardTodoItem.actor_id == actor,
                                WardTodoItem.institute_id == item_inst,
                                WardTodoItem.clinical_source_id == src,
                                WardTodoItem.patient_id == pid,
                                WardTodoItem.visit_id == vid,
                                WardTodoItem.source_ref_hash == ref_hash,
                                WardTodoItem.status.in_(("open", "deferred")),
                            )
                        )
                    ).scalar_one_or_none()
                    if raced is not None:
                        skipped_duplicates.append(_serialize_todo(raced, today=ref_today))
                        continue
                raise
            created.append(_serialize_todo(todo, today=ref_today))

    return {
        "created": created,
        "skipped_duplicates": skipped_duplicates,
        "created_count": len(created),
        "skipped_count": len(skipped_duplicates),
    }


def update_todo(
    *,
    actor_id: str,
    institute_id: str | None,
    clinical_source_id: str,
    todo_id: str,
    content: str | None = None,
    category: str | None = None,
    due_date: date | str | None = None,
    status: str | None = None,
    defer_to_tomorrow: bool = False,
    manual_confirm: bool = True,
    today: date | None = None,
    session: Session | None = None,
) -> dict[str, Any]:
    """更新本人待办：支持编辑、一键延至明日、手动勾选完成（禁止系统自动核销）。"""
    actor = _require_non_empty(actor_id, "actor_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    tid = _require_non_empty(todo_id, "todo_id")
    inst = str(institute_id or "").strip()
    ref_today = today or hospital_today()

    if status == "done" and not manual_confirm:
        raise PermissionError("禁止系统自动核销待办，必须由医生显式手动勾选完成")

    with _session_scope(session) as (sess, _owns):
        conds = [
            WardTodoItem.todo_id == tid,
            WardTodoItem.actor_id == actor,
            WardTodoItem.clinical_source_id == src,
        ]
        if inst:
            conds.append(WardTodoItem.institute_id == inst)
        row = sess.execute(select(WardTodoItem).where(and_(*conds))).scalar_one_or_none()
        if row is None:
            raise LookupError("todo_not_found")

        now = _utc_now()
        if content is not None:
            clean = str(content).strip()
            if not clean or len(clean) > 500:
                raise ValueError("待办内容长度必须为 1-500 字")
            row.content = clean
        if category is not None:
            cat = str(category).strip()
            if cat not in VALID_TODO_CATEGORIES:
                raise ValueError(f"无效的待办分类: {cat}")
            row.category = cat
        if defer_to_tomorrow:
            row.due_date = ref_today + timedelta(days=1)
            row.status = "open"
            row.completed_at = None
        else:
            if due_date is not None:
                row.due_date = _parse_date(due_date)
            if status is not None:
                st = str(status).strip()
                if st not in VALID_TODO_STATUSES:
                    raise ValueError(f"无效的待办状态: {st}")
                row.status = st
                if st == "done":
                    row.completed_at = now
                elif st in {"open", "deferred"}:
                    row.completed_at = None
        row.updated_at = now
        sess.flush()
        return _serialize_todo(row, today=ref_today)


def delete_todo(
    *,
    actor_id: str,
    institute_id: str | None,
    clinical_source_id: str,
    todo_id: str,
    session: Session | None = None,
) -> dict[str, Any]:
    """删除本人待办（严格校验 actor_id + clinical_source_id + institute_id）。"""
    actor = _require_non_empty(actor_id, "actor_id")
    src = _require_non_empty(clinical_source_id, "clinical_source_id")
    tid = _require_non_empty(todo_id, "todo_id")
    inst = str(institute_id or "").strip()

    with _session_scope(session) as (sess, _owns):
        conds = [
            WardTodoItem.todo_id == tid,
            WardTodoItem.actor_id == actor,
            WardTodoItem.clinical_source_id == src,
        ]
        if inst:
            conds.append(WardTodoItem.institute_id == inst)
        row = sess.execute(select(WardTodoItem).where(and_(*conds))).scalar_one_or_none()
        if row is None:
            raise LookupError("todo_not_found")
        sess.delete(row)
        sess.flush()
        return {"todo_id": tid, "deleted": True}


__all__ = [
    "GLOBAL_INSTITUTE_SENTINEL",
    "GLOBAL_WATERMARK_PATIENT_ID",
    "GLOBAL_WATERMARK_VISIT_ID",
    "VALID_NOTE_TYPES",
    "VALID_TODO_CATEGORIES",
    "VALID_TODO_SOURCE_TYPES",
    "VALID_TODO_STATUSES",
    "WardDraftConflictError",
    "batch_update_handover_order",
    "compute_todo_source_ref_hash",
    "create_todos",
    "delete_todo",
    "get_global_watermark",
    "get_or_update_patient_state",
    "get_todo_by_id",
    "hospital_now",
    "hospital_today",
    "list_todos",
    "load_daily_note_draft",
    "load_patient_states_map",
    "mark_viewed",
    "save_daily_note_draft",
    "update_todo",
]
