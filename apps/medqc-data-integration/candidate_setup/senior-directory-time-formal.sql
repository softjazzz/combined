-- 正式端由 medqc_owner 安装；验收端仅接受明确命名的本机专用集群。
BEGIN;
DO $$
BEGIN
    IF current_setting('server_version_num')::int / 10000 <> 16 OR NOT (
        (current_database() = 'medqc_sync_cdm' AND current_setting('port') = '5432'
         AND current_user = 'medqc_owner') OR
        (current_database() ~ '^delivery_cdm_[a-f0-9]{12}$'
         AND current_setting('port') <> '5432'
         AND current_setting('cluster_name') = 'delivery_synthetic')
    ) THEN
        RAISE EXCEPTION 'senior_directory_target';
    END IF;
END
$$;
CREATE SCHEMA IF NOT EXISTS sync_material;
CREATE TABLE IF NOT EXISTS sync_material.senior_directory_time (
    institute_id text NOT NULL, patient_id text NOT NULL, visit_id text NOT NULL,
    document_id text NOT NULL,
    interface_name text NOT NULL DEFAULT 'web.senior_course_record'
        CHECK (interface_name = 'web.senior_course_record'),
    record_datetime timestamptz NOT NULL,
    record_time_source text NOT NULL
        CHECK (record_time_source = 'clinical_data.public.senior_course_record.record_time'),
    clinical_evidence_sha256 text NOT NULL,
    cache_body_sha256 text, cache_submit_epoch numeric,
    source_epoch uuid NOT NULL, source_key_hash text NOT NULL, target_key_hash text NOT NULL,
    generation bigint NOT NULL, activation bigint NOT NULL, mapping_hash text NOT NULL,
    operation_id uuid NOT NULL, rule_version text NOT NULL, evidence_sha256 text NOT NULL,
    PRIMARY KEY (institute_id,patient_id,visit_id,document_id)
);
CREATE TABLE IF NOT EXISTS sync_material.senior_directory_time_event (
    event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    institute_id text NOT NULL, patient_id text NOT NULL, visit_id text NOT NULL,
    document_id text NOT NULL,
    action text NOT NULL CHECK (action IN ('inserted','updated','invalidated')),
    reason text NOT NULL, previous_sha256 text, current_sha256 text,
    rule_version text NOT NULL, approval_ref text NOT NULL
);
CREATE OR REPLACE VIEW sync_material.senior_directory_time_current
WITH (security_barrier=true) AS
SELECT m.institute_id,m.patient_id,m.visit_id,m.document_id,m.record_datetime,m.record_time_source
FROM sync_material.senior_directory_time m
JOIN sync_delivery.contract c ON c.interface_name=m.interface_name
    AND NOT c.bootstrap_required AND c.source_epoch=m.source_epoch
    AND c.mapping_hash=m.mapping_hash AND c.activation=m.activation
JOIN sync_delivery.receipt r ON r.interface_name=m.interface_name
    AND r.source_epoch=m.source_epoch AND r.source_key_hash=m.source_key_hash
    AND r.target_key_hash=m.target_key_hash AND r.generation=m.generation
    AND r.mapping_hash=m.mapping_hash AND r.activation=m.activation
JOIN sync_delivery.operation o ON o.operation_id=m.operation_id
    AND o.interface_name=m.interface_name AND o.source_epoch=m.source_epoch
    AND o.mapping_hash=m.mapping_hash
JOIN sync_delivery.operation_item i ON i.operation_id=o.operation_id
    AND i.source_key_hash=m.source_key_hash AND i.generation=m.generation
JOIN cdm.senior_course_record s USING (institute_id,patient_id,visit_id,document_id)
WHERE encode(sha256(convert_to(s.record_content,'UTF8')),'hex') IS NOT DISTINCT FROM m.cache_body_sha256
  AND extract(epoch FROM s.submit_datetime) IS NOT DISTINCT FROM m.cache_submit_epoch
  AND has_table_privilege(current_user,'cdm.senior_course_record','SELECT')
  AND NOT row_security_active('cdm.senior_course_record');
-- 启用行级策略的标准表需走该部署专属的权限适配，此通用视图保守回退。
REVOKE ALL ON sync_material.senior_directory_time,
    sync_material.senior_directory_time_event,
    sync_material.senior_directory_time_current FROM PUBLIC;
DO $$
BEGIN
    IF current_database()='medqc_sync_cdm' THEN
        GRANT USAGE ON SCHEMA sync_material TO medqc_sync;
        GRANT SELECT,INSERT,UPDATE,DELETE ON sync_material.senior_directory_time TO medqc_sync;
        GRANT INSERT ON sync_material.senior_directory_time_event TO medqc_sync;
    END IF;
END
$$;
COMMIT;
