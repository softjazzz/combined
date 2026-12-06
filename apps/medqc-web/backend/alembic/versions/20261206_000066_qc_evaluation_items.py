"""新增规范化质控结果明细表 qc.qc_evaluation_items（支持 SQL 索引聚合、科室缺陷率统计与 JSONB 事实检索）。

Revision ID: 20261206_000066
Revises: 20261112_000065
Create Date: 2026-12-06
"""

from alembic import op
import sqlalchemy as sa

from app.services.qc_workspace.evaluation_items_store import (
    EVALUATION_ITEMS_TABLE_NAME,
    create_qc_evaluation_items_table,
)

revision = "20261206_000066"
down_revision = "20261112_000065"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.schema.CreateSchema("qc", if_not_exists=True))
    create_qc_evaluation_items_table(bind)


def downgrade() -> None:
    """Safely drop only the additive ``qc_evaluation_items`` table introduced in 066."""
    bind = op.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    insp = sa.inspect(bind)
    if dialect == "postgresql":
        for sch in ("qc", "public"):
            if insp.has_table(EVALUATION_ITEMS_TABLE_NAME, schema=sch):
                op.drop_table(EVALUATION_ITEMS_TABLE_NAME, schema=sch)
    elif insp.has_table(EVALUATION_ITEMS_TABLE_NAME):
        op.drop_table(EVALUATION_ITEMS_TABLE_NAME)
