-- 复用手术记录标准表归属结构。仅准备隔离任务所需对象。
BEGIN;
DO $$
BEGIN
    IF current_database() !~ '^delivery_cdm_[0-9a-f]{12}$'
       OR current_setting('port')::int = 5432 THEN
        RAISE EXCEPTION 'clinical_four_isolated_only';
    END IF;
END
$$;
CREATE TABLE IF NOT EXISTS sync_material.clinical_standard_presurg_summary_owner (
    LIKE sync_material.clinical_standard_surgery_owner INCLUDING ALL
);
CREATE TABLE IF NOT EXISTS sync_material.clinical_standard_postsurg_firstcourse_record_owner (
    LIKE sync_material.clinical_standard_surgery_owner INCLUDING ALL
);
CREATE TABLE IF NOT EXISTS sync_material.clinical_periop_cache_event (
    interface_name text NOT NULL,
    source_epoch uuid NOT NULL,
    source_key_hash text NOT NULL,
    generation bigint NOT NULL,
    operation_id uuid NOT NULL REFERENCES sync_delivery.operation DEFERRABLE INITIALLY DEFERRED,
    action text NOT NULL CHECK (action IN ('promoted', 'conflict_retained')),
    reason text NOT NULL,
    clinical_document_id text,
    PRIMARY KEY (interface_name,source_epoch,source_key_hash,generation)
);
CREATE TABLE IF NOT EXISTS sync_material.clinical_periop_pending_audit (
    kind text NOT NULL CHECK (kind IN ('presurg_summary', 'postsurg_firstcourse_record')),
    source_epoch uuid NOT NULL,
    source_key_hash text NOT NULL,
    generation bigint NOT NULL,
    row_stamp text NOT NULL,
    body_sha256 text NOT NULL,
    manifest_sha256 text NOT NULL,
    approval_ref text NOT NULL,
    activation bigint NOT NULL,
    pin text NOT NULL,
    PRIMARY KEY (kind,source_epoch,source_key_hash,generation)
);
COMMIT;
