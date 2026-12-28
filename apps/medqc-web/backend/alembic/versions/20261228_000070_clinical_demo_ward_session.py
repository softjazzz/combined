"""临床演示病区个人会话状态表（qc.clinical_demo_ward_session）。"""

from alembic import op

revision = "20261228_000070"
down_revision = "20261228_000069"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE qc.clinical_demo_ward_session (
            actor_id varchar(64) PRIMARY KEY,
            demo_mode varchar(24) NOT NULL DEFAULT 'official' CHECK (
                demo_mode IN ('official', 'standard', 'historical')
            ),
            ward_id varchar(64) NOT NULL DEFAULT '',
            demo_clock varchar(32) NOT NULL DEFAULT '',
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)


def downgrade() -> None:
    op.drop_table("clinical_demo_ward_session", schema="qc")
