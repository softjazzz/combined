"""AI 管床助手 V1.1 SQLAlchemy ORM 模型（业务库 qc schema，兼容 PostgreSQL 与 SQLite 单元测试）。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase


class WardAssistantBase(DeclarativeBase):
    """独立于旧业务 Base 的管床助手元数据，避免污染 legacy create_all。"""


_JSON_COL = JSON().with_variant(JSONB(), "postgresql")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class WardPatientState(WardAssistantBase):
    """个人管床工作态：星标、优先、个人备忘、SBAR 交班备注/排序与上次查看水位线。"""

    __tablename__ = "ward_patient_state"

    state_id = Column(String(36), primary_key=True)
    actor_id = Column(String(64), nullable=False)
    institute_id = Column(Text, nullable=False)
    clinical_source_id = Column(String(64), nullable=False)
    patient_id = Column(Text, nullable=False)
    visit_id = Column(Text, nullable=False)

    is_starred = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_priority = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    personal_memo = Column(Text, nullable=False, default="", server_default=text("''"))
    shift_handover_note = Column(Text, nullable=False, default="", server_default=text("''"))
    shift_included = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    shift_sort_order = Column(Integer, nullable=False, default=1000, server_default=text("1000"))
    last_viewed_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint(
            "actor_id",
            "institute_id",
            "clinical_source_id",
            "patient_id",
            "visit_id",
            name="uq_ward_patient_state_scope",
        ),
        CheckConstraint("length(personal_memo) <= 1000", name="ck_ward_patient_state_memo_len"),
        CheckConstraint(
            "length(shift_handover_note) <= 2000", name="ck_ward_patient_state_handover_len"
        ),
        Index(
            "ix_ward_state_actor_source",
            "actor_id",
            "institute_id",
            "clinical_source_id",
            "is_starred",
        ),
        {"schema": "qc"},
    )


class WardTodoItem(WardAssistantBase):
    """跨天/跨设备个人管床待办（严格按账号+机构+临床数据源隔离，禁止系统自动核销）。"""

    __tablename__ = "ward_todo_item"

    todo_id = Column(String(36), primary_key=True)
    actor_id = Column(String(64), nullable=False)
    institute_id = Column(Text, nullable=False)
    clinical_source_id = Column(String(64), nullable=False)
    patient_id = Column(Text, nullable=False)
    visit_id = Column(Text, nullable=False)

    category = Column(String(32), nullable=False)
    source_type = Column(String(32), nullable=False)
    source_ref_hash = Column(String(64), nullable=True)
    content = Column(Text, nullable=False)
    due_date = Column(Date, nullable=False)
    status = Column(String(24), nullable=False, default="open", server_default=text("'open'"))
    completed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        CheckConstraint(
            "category IN ('review', 'pending_report', 'consult', 'pre_op', 'discharge', 'memo')",
            name="ck_ward_todo_category",
        ),
        CheckConstraint(
            "source_type IN ('manual', 'plan_tracking', 'daily_note_plan', 'mdt_handoff')",
            name="ck_ward_todo_source_type",
        ),
        CheckConstraint(
            "length(content) > 0 AND length(content) <= 500",
            name="ck_ward_todo_content_len",
        ),
        CheckConstraint(
            "status IN ('open', 'done', 'deferred', 'archived')",
            name="ck_ward_todo_status",
        ),
        Index(
            "uq_ward_todo_active_ref",
            "actor_id",
            "institute_id",
            "clinical_source_id",
            "patient_id",
            "visit_id",
            "source_ref_hash",
            unique=True,
            postgresql_where=text("status IN ('open', 'deferred') AND source_ref_hash IS NOT NULL"),
            sqlite_where=text("status IN ('open', 'deferred') AND source_ref_hash IS NOT NULL"),
        ),
        Index(
            "ix_ward_todo_actor_due",
            "actor_id",
            "institute_id",
            "clinical_source_id",
            "status",
            "due_date",
        ),
        {"schema": "qc"},
    )


class WardDailyNoteDraft(WardAssistantBase):
    """今日病程草稿暂存与乐观锁版本表。"""

    __tablename__ = "ward_daily_note_draft"

    draft_id = Column(String(36), primary_key=True)
    actor_id = Column(String(64), nullable=False)
    institute_id = Column(Text, nullable=False)
    clinical_source_id = Column(String(64), nullable=False)
    patient_id = Column(Text, nullable=False)
    visit_id = Column(Text, nullable=False)

    note_type = Column(String(24), nullable=False)
    note_date = Column(Date, nullable=False)
    revision = Column(Integer, nullable=False, default=1, server_default=text("1"))
    selected_source_ids_json = Column(_JSON_COL, nullable=False, default=list)
    doctor_supplement = Column(Text, nullable=False, default="", server_default=text("''"))
    senior_round_fact_json = Column(_JSON_COL, nullable=True)
    draft_title = Column(Text, nullable=False, default="", server_default=text("''"))
    draft_text = Column(Text, nullable=False, default="", server_default=text("''"))
    paragraphs_json = Column(_JSON_COL, nullable=False, default=list)
    citations_json = Column(_JSON_COL, nullable=False, default=list)
    extracted_plans_json = Column(_JSON_COL, nullable=False, default=list)
    quality_checks_json = Column(_JSON_COL, nullable=False, default=dict)
    model_info_json = Column(_JSON_COL, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        UniqueConstraint(
            "actor_id",
            "institute_id",
            "clinical_source_id",
            "patient_id",
            "visit_id",
            "note_type",
            "note_date",
            name="uq_ward_daily_note_scope",
        ),
        CheckConstraint(
            "note_type IN ('daily_course', 'senior_round')",
            name="ck_ward_daily_note_type",
        ),
        CheckConstraint("revision > 0", name="ck_ward_daily_note_revision_positive"),
        Index(
            "ix_ward_daily_note_actor_date",
            "actor_id",
            "institute_id",
            "clinical_source_id",
            "note_date",
        ),
        {"schema": "qc"},
    )


def sqlite_has_qc_schema(conn: Any) -> bool:
    """检查 SQLite 连接是否已 ATTACH 名为 qc 的 schema。"""
    dialect = getattr(getattr(conn, "dialect", None), "name", "")
    if dialect != "sqlite":
        return True
    rows = conn.execute(text("PRAGMA database_list")).all()
    return any(str(row[1]).strip().lower() == "qc" for row in rows)


def create_ward_assistant_tables(bind: Any) -> None:
    """在测试 SQLite 或开发引擎上建表（SQLite 未挂载 qc schema 时自动映射为默认 schema）。"""
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect == "sqlite":
        with bind.begin() as conn:
            if sqlite_has_qc_schema(conn):
                WardAssistantBase.metadata.create_all(bind=conn)
            else:
                WardAssistantBase.metadata.create_all(
                    bind=conn.execution_options(schema_translate_map={"qc": None})
                )
        return
    WardAssistantBase.metadata.create_all(bind=bind)


__all__ = [
    "WardAssistantBase",
    "WardPatientState",
    "WardTodoItem",
    "WardDailyNoteDraft",
    "create_ward_assistant_tables",
    "sqlite_has_qc_schema",
]
