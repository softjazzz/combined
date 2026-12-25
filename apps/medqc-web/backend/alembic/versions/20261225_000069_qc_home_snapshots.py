"""新增质控首页水位持久化快照表 qc.qc_home_snapshots（支持冷启动与多 Worker 秒开，未迁移时优雅降级）。

Revision ID: 20261225_000069
Revises: 20261215_000068
Create Date: 2026-12-25
"""

from alembic import op
import sqlalchemy as sa

revision = "20261225_000069"
down_revision = "20261215_000068"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "postgresql")
    schema = "qc" if dialect_name == "postgresql" else None
    if dialect_name == "postgresql":
        op.execute(sa.schema.CreateSchema("qc", if_not_exists=True))

    op.create_table(
        "qc_home_snapshots",
        sa.Column("snapshot_key", sa.String(64), primary_key=True),
        sa.Column("view_kind", sa.String(32), nullable=False),
        sa.Column("scope_key", sa.String(256), nullable=False),
        sa.Column("department", sa.String(128), nullable=False, server_default=""),
        sa.Column("period", sa.String(64), nullable=False, server_default=""),
        sa.Column("rule_set_key", sa.String(64), nullable=False),
        sa.Column("rule_set_version", sa.String(64), nullable=False),
        sa.Column("source_key", sa.String(256), nullable=False),
        sa.Column("business_watermark", sa.String(256), nullable=False),
        sa.Column("cdm_watermark", sa.String(256), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        schema=schema,
    )
    op.create_index(
        "ix_qc_home_snapshots_lookup",
        "qc_home_snapshots",
        ["view_kind", "scope_key", "department", "period"],
        schema=schema,
    )
    op.create_index(
        "ix_qc_home_snapshots_updated_at",
        "qc_home_snapshots",
        ["updated_at"],
        schema=schema,
    )


def downgrade() -> None:
    bind = op.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "postgresql")
    schema = "qc" if dialect_name == "postgresql" else None
    op.drop_index("ix_qc_home_snapshots_updated_at", table_name="qc_home_snapshots", schema=schema)
    op.drop_index("ix_qc_home_snapshots_lookup", table_name="qc_home_snapshots", schema=schema)
    op.drop_table("qc_home_snapshots", schema=schema)
