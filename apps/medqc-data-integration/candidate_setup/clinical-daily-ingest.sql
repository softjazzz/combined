-- 候选服务元数据；不进入默认迁移，不启用生产profile。
BEGIN;
DO $$ BEGIN
 IF current_database() <> 'medqc_sync_ingest'
 AND current_database() !~ '^delivery_ingest_[a-f0-9]{12}$' THEN
  RAISE EXCEPTION 'clinical_daily_ingest_scope';
 END IF;
 IF current_setting('server_version_num')::int / 10000 <> 16 THEN
  RAISE EXCEPTION 'clinical_daily_pg16_required';
 END IF;
END $$;
INSERT INTO sync_ops.source_interface
 (interface_name,procedure_name,argument_count,key_fields,publish_target,is_enabled,evidence_version)
VALUES ('clinical.public.daily_course_record','clinical.public.daily_course_record',1,
 '["institute_id","patient_id","visit_id","document_id"]'::jsonb,
 'sync_material.clinical_daily_current',false,'clinical-daily-r2-v1')
ON CONFLICT DO NOTHING;
DO $$ BEGIN
 IF NOT EXISTS (SELECT 1 FROM sync_ops.source_interface
 WHERE interface_name='clinical.public.daily_course_record'
 AND procedure_name='clinical.public.daily_course_record' AND argument_count=1
 AND publish_target='sync_material.clinical_daily_current' AND NOT is_enabled
 AND key_fields='["institute_id","patient_id","visit_id","document_id"]'::jsonb) THEN
  RAISE EXCEPTION 'clinical_daily_registration_conflict';
 END IF;
END $$;
CREATE TABLE IF NOT EXISTS sync_ops.clinical_capture (
 batch_id bigint PRIMARY KEY REFERENCES sync_ops.sync_batch,
 scope_hash text NOT NULL, scope_json jsonb NOT NULL, column_names jsonb NOT NULL,
 observed bigint NOT NULL DEFAULT 0, fully_read boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS sync_ops.clinical_observation (
 batch_id bigint REFERENCES sync_ops.clinical_capture,
 ordinal bigint NOT NULL CHECK (ordinal > 0), values_json jsonb NOT NULL,
 PRIMARY KEY(batch_id,ordinal)
);
CREATE TABLE IF NOT EXISTS sync_ops.clinical_execution (
 execution_id uuid PRIMARY KEY, scope_hash text NOT NULL,
 active_batch_id bigint REFERENCES sync_ops.sync_batch
);
CREATE TABLE IF NOT EXISTS sync_ops.clinical_origin (
 interface_name text PRIMARY KEY, endpoint_json jsonb NOT NULL
);
COMMIT;
