"""AI 管床助手 V1.1 个人工作态、待办与今日病程草稿表（qc schema）。"""

from alembic import op

revision = "20261228_000069"
down_revision = "20261215_000068"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE qc.ward_patient_state (
            state_id varchar(36) PRIMARY KEY,
            actor_id varchar(64) NOT NULL,
            institute_id text NOT NULL,
            clinical_source_id varchar(64) NOT NULL,
            patient_id text NOT NULL,
            visit_id text NOT NULL,
            is_starred boolean NOT NULL DEFAULT false,
            is_priority boolean NOT NULL DEFAULT false,
            personal_memo text NOT NULL DEFAULT '' CHECK (length(personal_memo) <= 1000),
            shift_handover_note text NOT NULL DEFAULT '' CHECK (length(shift_handover_note) <= 2000),
            shift_included boolean NOT NULL DEFAULT false,
            shift_sort_order integer NOT NULL DEFAULT 1000,
            last_viewed_at timestamptz,
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT uq_ward_patient_state_scope UNIQUE (
                actor_id, institute_id, clinical_source_id, patient_id, visit_id
            )
        )
    """)
    op.execute("""
        CREATE INDEX ix_ward_state_actor_source
        ON qc.ward_patient_state (actor_id, institute_id, clinical_source_id, is_starred)
    """)

    op.execute("""
        CREATE TABLE qc.ward_todo_item (
            todo_id varchar(36) PRIMARY KEY,
            actor_id varchar(64) NOT NULL,
            institute_id text NOT NULL,
            clinical_source_id varchar(64) NOT NULL,
            patient_id text NOT NULL,
            visit_id text NOT NULL,
            category varchar(32) NOT NULL CHECK (
                category IN ('review', 'pending_report', 'consult', 'pre_op', 'discharge', 'memo')
            ),
            source_type varchar(32) NOT NULL CHECK (
                source_type IN ('manual', 'plan_tracking', 'daily_note_plan', 'mdt_handoff')
            ),
            source_ref_hash varchar(64),
            content text NOT NULL CHECK (length(content) > 0 AND length(content) <= 500),
            due_date date NOT NULL,
            status varchar(24) NOT NULL DEFAULT 'open' CHECK (
                status IN ('open', 'done', 'deferred', 'archived')
            ),
            completed_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_ward_todo_active_ref
        ON qc.ward_todo_item (
            actor_id, institute_id, clinical_source_id, patient_id, visit_id, source_ref_hash
        )
        WHERE status IN ('open', 'deferred') AND source_ref_hash IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX ix_ward_todo_actor_due
        ON qc.ward_todo_item (actor_id, institute_id, clinical_source_id, status, due_date)
    """)

    op.execute("""
        CREATE TABLE qc.ward_daily_note_draft (
            draft_id varchar(36) PRIMARY KEY,
            actor_id varchar(64) NOT NULL,
            institute_id text NOT NULL,
            clinical_source_id varchar(64) NOT NULL,
            patient_id text NOT NULL,
            visit_id text NOT NULL,
            note_type varchar(24) NOT NULL CHECK (note_type IN ('daily_course', 'senior_round')),
            note_date date NOT NULL,
            revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
            selected_source_ids_json jsonb NOT NULL DEFAULT '[]'::jsonb,
            doctor_supplement text NOT NULL DEFAULT '',
            senior_round_fact_json jsonb,
            draft_title text NOT NULL DEFAULT '',
            draft_text text NOT NULL DEFAULT '',
            paragraphs_json jsonb NOT NULL DEFAULT '[]'::jsonb,
            citations_json jsonb NOT NULL DEFAULT '[]'::jsonb,
            extracted_plans_json jsonb NOT NULL DEFAULT '[]'::jsonb,
            quality_checks_json jsonb NOT NULL DEFAULT '{}'::jsonb,
            model_info_json jsonb,
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT uq_ward_daily_note_scope UNIQUE (
                actor_id, institute_id, clinical_source_id, patient_id, visit_id, note_type, note_date
            )
        )
    """)
    op.execute("""
        CREATE INDEX ix_ward_daily_note_actor_date
        ON qc.ward_daily_note_draft (actor_id, institute_id, clinical_source_id, note_date)
    """)


def downgrade() -> None:
    op.drop_table("ward_daily_note_draft", schema="qc")
    op.drop_table("ward_todo_item", schema="qc")
    op.drop_table("ward_patient_state", schema="qc")
