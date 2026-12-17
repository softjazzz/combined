-- 仅独立CDM服务对象，不接业务Alembic，不修改Caché原表或主键。
BEGIN;
DO $$ BEGIN
 IF current_database() <> 'medqc_sync_cdm'
 AND current_database() !~ '^delivery_cdm_[a-f0-9]{12}$' THEN
  RAISE EXCEPTION 'clinical_daily_target_scope';
 END IF;
 IF current_setting('server_version_num')::int / 10000 <> 16 THEN
  RAISE EXCEPTION 'clinical_daily_pg16_required';
 END IF;
 IF to_regclass('sync_delivery.receipt') IS NULL THEN
  RAISE EXCEPTION 'clinical_daily_delivery_required';
 END IF;
END $$;
CREATE SCHEMA IF NOT EXISTS sync_material;
CREATE TABLE IF NOT EXISTS sync_material.clinical_daily_current (
 institute_id text NOT NULL, patient_id text NOT NULL, visit_id text NOT NULL,
 document_id text NOT NULL, document_title text, record_content text,
 record_time text, submit_time text, modified_time text, source_status text,
 source_payload text NOT NULL,
 PRIMARY KEY(institute_id,patient_id,visit_id,document_id)
);
CREATE TABLE IF NOT EXISTS sync_material.document_version (
 version_id text PRIMARY KEY, record_identity text NOT NULL,
 source_namespace text NOT NULL CHECK(source_namespace IN ('cache','clinical')),
 native_case_hash text NOT NULL, material_json jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_material.document_head (
 record_identity text PRIMARY KEY,
 version_id text NOT NULL REFERENCES sync_material.document_version,
 source_namespace text NOT NULL, native_case_hash text NOT NULL
);
CREATE INDEX IF NOT EXISTS material_native_case ON sync_material.document_head
 (source_namespace,native_case_hash);
CREATE TABLE IF NOT EXISTS sync_material.policy_version (
 policy_hash text PRIMARY KEY, case_id text NOT NULL, policy_json jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_material.case_policy (
 case_id text PRIMARY KEY, policy_hash text NOT NULL REFERENCES sync_material.policy_version
);
CREATE TABLE IF NOT EXISTS sync_material.case_binding (
 case_id text NOT NULL REFERENCES sync_material.case_policy,
 source_namespace text NOT NULL, native_case_hash text NOT NULL,
 PRIMARY KEY(case_id,source_namespace,native_case_hash),
 UNIQUE(source_namespace,native_case_hash)
);
CREATE TABLE IF NOT EXISTS sync_material.pending (
 case_id text PRIMARY KEY REFERENCES sync_material.case_policy,
 reason text NOT NULL, requested_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sync_material.coverage (
 case_id text NOT NULL REFERENCES sync_material.case_policy,
 source_namespace text NOT NULL CHECK(source_namespace IN ('cache','clinical')),
 coverage_json jsonb NOT NULL,
 PRIMARY KEY(case_id,source_namespace)
);
CREATE TABLE IF NOT EXISTS sync_material.decision (
 decision_id text PRIMARY KEY, case_id text NOT NULL REFERENCES sync_material.case_policy,
 input_hash text NOT NULL, policy_hash text NOT NULL REFERENCES sync_material.policy_version,
 result_json jsonb NOT NULL,
 UNIQUE(case_id,input_hash)
);
CREATE TABLE IF NOT EXISTS sync_material.selection_head (
 case_id text PRIMARY KEY REFERENCES sync_material.case_policy,
 decision_id text NOT NULL REFERENCES sync_material.decision
);
CREATE OR REPLACE FUNCTION sync_material.reject_version_mutation() RETURNS trigger
 LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'immutable_material_version'; END $$;
DROP TRIGGER IF EXISTS material_version_immutable ON sync_material.document_version;
CREATE TRIGGER material_version_immutable BEFORE UPDATE OR DELETE
 ON sync_material.document_version FOR EACH ROW
 EXECUTE FUNCTION sync_material.reject_version_mutation();
DROP TRIGGER IF EXISTS material_policy_immutable ON sync_material.policy_version;
CREATE TRIGGER material_policy_immutable BEFORE UPDATE OR DELETE
 ON sync_material.policy_version FOR EACH ROW
 EXECUTE FUNCTION sync_material.reject_version_mutation();
DROP TRIGGER IF EXISTS material_decision_immutable ON sync_material.decision;
CREATE TRIGGER material_decision_immutable BEFORE UPDATE OR DELETE
 ON sync_material.decision FOR EACH ROW
 EXECUTE FUNCTION sync_material.reject_version_mutation();
COMMIT;
