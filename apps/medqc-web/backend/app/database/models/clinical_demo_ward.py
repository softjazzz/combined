"""临床演示病区个人会话状态模型（qc.clinical_demo_ward_session）。

仅保存已授权演示账号当前的演示模式、演示病区与演示业务时钟（默认 official 关闭），
不存放患者正文或生产质控数据，与正式业务完全隔离。
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, String, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .ward_assistant import sqlite_has_qc_schema


class ClinicalDemoWardBase(DeclarativeBase):
    pass


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ClinicalDemoWardSession(ClinicalDemoWardBase):
    __tablename__ = "clinical_demo_ward_session"
    __table_args__ = ({"schema": "qc"},)

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    demo_mode: Mapped[str] = mapped_column(String(24), nullable=False, default="official")
    ward_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    demo_clock: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, onupdate=_utc_now
    )


def create_clinical_demo_ward_tables(bind: Engine) -> None:
    """在测试/SQLite 环境下创建演示病区会话表（PG 生产环境由 Alembic 迁移管理）。"""
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name == "sqlite":
        with bind.begin() as conn:
            target = (
                conn
                if sqlite_has_qc_schema(conn)
                else conn.execution_options(schema_translate_map={"qc": None})
            )
            ClinicalDemoWardBase.metadata.create_all(bind=target)
    else:
        ClinicalDemoWardBase.metadata.create_all(bind=bind)
