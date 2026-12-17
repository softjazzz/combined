-- 正式 CDM 的日常病程反向查重结构准备。由现场获准对象所有者执行。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'medqc_sync_cdm'
       OR current_setting('port')::int <> 5432
       OR current_setting('server_version_num')::int / 10000 <> 16 THEN
        RAISE EXCEPTION 'daily_dual_formal_target';
    END IF;
    IF current_user <> 'medqc_owner' THEN
        RAISE EXCEPTION 'daily_dual_formal_owner';
    END IF;
    IF to_regclass('cdm.daily_course_record') IS NULL
       OR to_regclass('sync_material.clinical_daily_current') IS NULL
       OR to_regclass('sync_delivery.contract') IS NULL
       OR to_regclass('sync_delivery.operation') IS NULL THEN
        RAISE EXCEPTION 'daily_dual_formal_dependencies';
    END IF;
    IF (SELECT count(*) FROM sync_delivery.contract
        WHERE interface_name IN ('web.daily_course_record', 'clinical.public.daily_course_record')
          AND NOT bootstrap_required) <> 2 THEN
        RAISE EXCEPTION 'daily_dual_formal_contracts';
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
