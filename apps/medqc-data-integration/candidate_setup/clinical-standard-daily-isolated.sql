-- 仅在专用隔离库由对象所有者执行。业务表使用生产同构的空表。
BEGIN;
DO $$
BEGIN
    IF current_database() !~ '^delivery_cdm_[0-9a-f]{12}$'
       OR current_setting('port')::int = 5432 THEN
        RAISE EXCEPTION 'daily_pending_isolated_only';
    END IF;
END
$$;
CREATE TABLE IF NOT EXISTS sync_material.clinical_standard_daily_ownership (
    institute_id text NOT NULL,
    patient_id text NOT NULL,
    visit_id text NOT NULL,
    document_id text NOT NULL,
    source_epoch uuid NOT NULL,
    source_key_hash text NOT NULL,
    generation bigint NOT NULL CHECK (generation > 0),
    activation bigint NOT NULL CHECK (activation > 0),
    body_sha256 text NOT NULL,
    row_stamp text NOT NULL,
    inserted_by name NOT NULL DEFAULT current_user,
    inserted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (institute_id, patient_id, visit_id, document_id),
    UNIQUE (source_epoch, source_key_hash)
);
COMMIT;
