-- 仅在现场获准的正式 CDM 上准备本批围手术期补缺与发布保护对象。
BEGIN;
DO $$
BEGIN
    IF current_database() <> 'medqc_sync_cdm'
       OR current_setting('port')::int <> 5432
       OR current_setting('server_version_num')::int / 10000 <> 16
       OR current_user <> 'medqc_owner' THEN
        RAISE EXCEPTION 'clinical_periop_formal_target';
    END IF;
    IF to_regclass('cdm.presurg_summary') IS NULL
       OR to_regclass('cdm.postsurg_firstcourse_record') IS NULL
       OR to_regclass('sync_material.clinical_standard_surgery_owner') IS NULL
       OR to_regclass('sync_material.daily_dual_binding') IS NULL THEN
        RAISE EXCEPTION 'clinical_periop_formal_dependencies';
    END IF;
    IF (SELECT count(*) FROM sync_delivery.contract
        WHERE interface_name IN (
            'web.presurg_summary', 'web.postsurg_firstcourse_record',
            'clinical.public.presurg_summary', 'clinical.public.postsurg_firstcourse_record'
        ) AND NOT bootstrap_required) <> 4 THEN
        RAISE EXCEPTION 'clinical_periop_formal_contracts';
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
