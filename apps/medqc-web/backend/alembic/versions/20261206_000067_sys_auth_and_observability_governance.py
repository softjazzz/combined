"""P1-2: sys_users.token_version + RBAC/observability indexes + sys.llm_call_daily_stats.

Revision ID: 20261206_000067
Revises: 20261206_000066
Create Date: 2026-12-06
"""

from alembic import op

from app.services.sys_governance import (
    apply_sys_governance_schema,
    rollback_sys_governance_schema,
)

revision = "20261206_000067"
down_revision = "20261206_000066"
branch_labels = None
depends_on = None


def upgrade() -> None:
    apply_sys_governance_schema(op.get_bind())


def downgrade() -> None:
    """Safely remove only additive 067 objects without touching pre-existing data."""
    rollback_sys_governance_schema(op.get_bind())
