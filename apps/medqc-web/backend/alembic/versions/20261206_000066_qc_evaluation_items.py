"""新增规范化质控结果明细表 qc.qc_evaluation_items（支持 SQL 索引聚合、科室缺陷率统计与 JSONB 事实检索）。"""

from alembic import op
import sqlalchemy as sa

from app.services.qc_workspace.evaluation_items_store import (
    create_qc_evaluation_items_table,
)

revision = "20261206_000066"
down_revision = "20261112_000065"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.execute(sa.schema.CreateSchema("qc", if_not_exists=True))
    create_qc_evaluation_items_table(connection)


def downgrade():
    raise RuntimeError(
        "qc_evaluation_items_preserved_use_compatible_application_rollback_no_downgrade"
    )
