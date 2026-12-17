-- 仅在目标 CDM 执行一次。遇到同名对象直接中止，权限由 DBA 单独授予。
BEGIN;
CREATE TABLE cdm.inpat_prescription (
 institute_id text, patient_id text, visit_id text, prescription_id text,
 order_type text NOT NULL, order_status text NOT NULL, is_deleted text NOT NULL CHECK(is_deleted IN ('0','1')),
 record_status text, prescription_status text, presc_type text,
 prescribed_datetime timestamp, reviewed_datetime timestamp, canceled_datetime timestamp,
 prescribed_doctor text, prescribed_dept text, last_modified_time timestamptz, update_time timestamptz,
 PRIMARY KEY(institute_id,patient_id,visit_id,prescription_id)
);
CREATE TABLE cdm.inpat_prescription_item (
 institute_id text, patient_id text, visit_id text, prescription_id text, prescription_item_id text,
 is_deleted text NOT NULL CHECK(is_deleted IN ('0','1')), record_status text,
 drug_code text, generic_name text, brand_name text, drug_specification text, drug_frequency text,
 drug_apply_method text, single_dose text, single_dose_unit text, dose_form text,
 total_dose text, package_unit text, medication_duration text,
 last_modified_time timestamptz, update_time timestamptz,
 PRIMARY KEY(institute_id,patient_id,visit_id,prescription_id,prescription_item_id),
 FOREIGN KEY(institute_id,patient_id,visit_id,prescription_id) REFERENCES cdm.inpat_prescription
);
CREATE TABLE sync_material.rx_owner (
 institute_id text, patient_id text, visit_id text, prescription_id text,
 native_hash text NOT NULL, source_pin text NOT NULL, row_stamp text NOT NULL,
 withdrawn boolean NOT NULL, job_id uuid NOT NULL,
 PRIMARY KEY(institute_id,patient_id,visit_id,prescription_id),
 FOREIGN KEY(institute_id,patient_id,visit_id,prescription_id) REFERENCES cdm.inpat_prescription
);
CREATE TABLE sync_material.rx_run (
 job_id uuid PRIMARY KEY, source_day date NOT NULL, observation date NOT NULL,
 approval_ref text NOT NULL, evidence jsonb NOT NULL, counts jsonb NOT NULL,
 recorded_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE sync_material.rx_action (
 job_id uuid REFERENCES sync_material.rx_run DEFERRABLE INITIALLY DEFERRED,
 key_hash text, source_pin text NOT NULL, action text NOT NULL, reason text NOT NULL,
 row_stamp text, PRIMARY KEY(job_id,key_hash)
);
COMMIT;
