-- 单独的隔离 CDM 准备步骤。原日常病程归属表继续复用。
BEGIN;
DO $$
BEGIN
    IF current_database() !~ '^delivery_cdm_[0-9a-f]{12}$'
       OR current_setting('port')::int = 5432 THEN
        RAISE EXCEPTION 'daily_dual_isolated_only';
    END IF;
END
$$;
CREATE TABLE IF NOT EXISTS sync_material.daily_dual_binding (
    institute_id text NOT NULL,
    patient_id text NOT NULL,
    visit_id text NOT NULL,
    native_institute_id text NOT NULL,
    native_patient_id text NOT NULL,
    native_visit_id text NOT NULL,
    PRIMARY KEY (institute_id,patient_id,visit_id),
    UNIQUE (native_institute_id,native_patient_id,native_visit_id)
);
CREATE TABLE IF NOT EXISTS sync_material.daily_dual_identity (
    institute_id text NOT NULL,
    patient_id text NOT NULL,
    visit_id text NOT NULL,
    document_id text NOT NULL,
    pin text NOT NULL,
    other_document_id text NOT NULL,
    other_pin text NOT NULL,
    relation text NOT NULL CHECK (relation IN ('independent','replaces')),
    evidence_ref text NOT NULL CHECK (length(evidence_ref) > 0),
    PRIMARY KEY (institute_id,patient_id,visit_id,document_id,pin,other_document_id),
    CHECK (document_id <> other_document_id)
);
CREATE TABLE IF NOT EXISTS sync_material.daily_dual_outcome (
    institute_id text NOT NULL,
    patient_id text NOT NULL,
    visit_id text NOT NULL,
    document_id text NOT NULL,
    source_epoch uuid NOT NULL,
    source_key_hash text NOT NULL,
    generation bigint NOT NULL,
    pin text NOT NULL,
    action text NOT NULL,
    reason text NOT NULL,
    publication jsonb NOT NULL,
    counterpart jsonb NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (source_epoch,source_key_hash,generation,action,reason)
);
CREATE TABLE IF NOT EXISTS sync_material.daily_dual_cache_event (
    source_epoch uuid NOT NULL,
    source_key_hash text NOT NULL,
    generation bigint NOT NULL,
    operation_id uuid NOT NULL REFERENCES sync_delivery.operation DEFERRABLE INITIALLY DEFERRED,
    action text NOT NULL,
    counterpart jsonb NOT NULL,
    PRIMARY KEY (source_epoch,source_key_hash,generation)
);
CREATE INDEX IF NOT EXISTS daily_dual_cache_conflict_operation
    ON sync_material.daily_dual_cache_event (operation_id)
    WHERE action = 'conflict_retained';
COMMIT;
