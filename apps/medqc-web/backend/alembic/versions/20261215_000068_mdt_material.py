"""MDT 材料、版本、独立消费租约和事件。与既有 qc_async_jobs 一同置于 qc。"""

from alembic import op

revision = "20261215_000068"
down_revision = "20261206_000067"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE qc.mdt_material (
            material_id varchar(36) PRIMARY KEY,
            institute_id text NOT NULL,
            patient_id text NOT NULL,
            visit_id text NOT NULL,
            version integer NOT NULL CHECK (version > 0),
            revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
            source_id text NOT NULL,
            source_binding text NOT NULL,
            source_content_hash text NOT NULL,
            cutoff_time timestamptz NOT NULL,
            mode text NOT NULL CHECK (mode IN ('live','replay','post_discharge')),
            anchor_type text, anchor_record_id text, consult_record_id text,
            is_post_discharge boolean NOT NULL,
            include_ai_appendix boolean NOT NULL DEFAULT false,
            inputs_json jsonb NOT NULL,
            content_json jsonb,
            evidence_json jsonb,
            stats_json jsonb,
            model_info_json jsonb,
            status text NOT NULL CHECK (status IN ('generating','draft','reviewed','failed','archived')),
            job_id varchar(36) NOT NULL UNIQUE,
            dedup_key varchar(64) NOT NULL,
            lease_token varchar(36),
            lease_until timestamptz,
            model_active integer NOT NULL DEFAULT 0 CHECK (model_active >= 0),
            model_waiting integer NOT NULL DEFAULT 0 CHECK (model_waiting >= 0),
            model_case_limit integer NOT NULL DEFAULT 4 CHECK (model_case_limit > 0),
            model_total_limit integer NOT NULL DEFAULT 8 CHECK (model_total_limit > 0),
            model_last_grant_at timestamptz,
            attempts integer NOT NULL DEFAULT 0,
            stage varchar(2) CHECK (stage IN ('S1','S2','S3','S4','S5','S6','S7')),
            percent smallint NOT NULL DEFAULT 0 CHECK (percent BETWEEN 0 AND 100),
            completed_batches integer NOT NULL DEFAULT 0,
            total_batches integer NOT NULL DEFAULT 0,
            error_code varchar(50),
            created_by varchar(64) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            reviewed_by varchar(64), reviewed_at timestamptz,
            CONSTRAINT uq_mdt_case_version UNIQUE (institute_id,patient_id,visit_id,version),
            CHECK ((lease_token IS NULL) = (lease_until IS NULL)),
            CHECK (lease_token IS NULL OR status = 'generating'),
            CHECK (lease_token IS NOT NULL OR (model_active=0 AND model_waiting=0)),
            CHECK (status NOT IN ('draft','reviewed') OR
                  (content_json IS NOT NULL AND content_json <> '{}'::jsonb AND evidence_json IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_mdt_active_input ON qc.mdt_material (dedup_key)
        WHERE status='generating'
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_mdt_case_lease ON qc.mdt_material (institute_id,patient_id,visit_id)
        WHERE lease_token IS NOT NULL
    """)
    op.execute("""
        CREATE INDEX ix_mdt_pending ON qc.mdt_material (created_at,material_id)
        WHERE status='generating'
    """)
    op.execute("""
        CREATE TABLE qc.mdt_material_event (
            event_id varchar(36) PRIMARY KEY,
            material_id varchar(36) NOT NULL REFERENCES qc.mdt_material(material_id),
            event_type text NOT NULL,
            block_id text,
            operator varchar(64) NOT NULL,
            payload_json jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("CREATE INDEX ix_mdt_events ON qc.mdt_material_event (material_id,created_at)")


def downgrade() -> None:
    op.drop_table("mdt_material_event", schema="qc")
    op.drop_table("mdt_material", schema="qc")
