ALTER TABLE cdm.discharge_record
  ADD COLUMN IF NOT EXISTS admission_condition text,
  ADD COLUMN IF NOT EXISTS positive_assist_exam text,
  ADD COLUMN IF NOT EXISTS treatment_course text,
  ADD COLUMN IF NOT EXISTS discharge_condition text,
  ADD COLUMN IF NOT EXISTS discharge_order text,
  ADD COLUMN IF NOT EXISTS condition_transform varchar(100),
  ADD COLUMN IF NOT EXISTS resident_physician_sign varchar(100),
  ADD COLUMN IF NOT EXISTS attending_physician_sign varchar(100),
  ADD COLUMN IF NOT EXISTS chief_physician_sign varchar(100),
  ADD COLUMN IF NOT EXISTS chief_physician_sign_datetime timestamptz,
  ADD COLUMN IF NOT EXISTS v2_schema text,
  ADD COLUMN IF NOT EXISTS age_year varchar(100),
  ADD COLUMN IF NOT EXISTS age_month varchar(100);

CREATE TABLE IF NOT EXISTS cdm.death_record (
  institute_id text NOT NULL,
  patient_id text NOT NULL,
  visit_id text NOT NULL,
  document_id text NOT NULL,
  record_content text,
  death_datetime timestamp,
  document_status text,
  PRIMARY KEY (institute_id, patient_id, visit_id, document_id)
);

CREATE TABLE IF NOT EXISTS cdm.inpat_registration (
  institute_id text NOT NULL,
  patient_id text NOT NULL,
  visit_id text NOT NULL,
  mr_no text,
  inpat_no text,
  name text,
  sex text,
  age text,
  age_year text,
  age_month text,
  admission_datetime timestamp,
  admission_dept_name text,
  admission_ward_name text,
  discharge_datetime timestamp,
  discharge_dept_name text,
  discharge_ward_name text,
  patient_status text,
  leaving_hospital_way text,
  update_time timestamp,
  PRIMARY KEY (institute_id, patient_id, visit_id)
);
