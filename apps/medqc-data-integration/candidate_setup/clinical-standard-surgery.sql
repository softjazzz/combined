-- 由目标库对象所有者一次执行。运行同步的角色仅使用既有对象。
BEGIN;
CREATE TABLE IF NOT EXISTS sync_material.clinical_standard_surgery_owner (
    institute_id text NOT NULL,
    patient_id text NOT NULL,
    visit_id text NOT NULL,
    document_id text NOT NULL,
    source_epoch uuid NOT NULL,
    source_key_hash text NOT NULL,
    generation bigint NOT NULL,
    row_stamp text,
    PRIMARY KEY (institute_id, patient_id, visit_id, document_id),
    UNIQUE (source_epoch, source_key_hash)
);
CREATE TABLE IF NOT EXISTS sync_material.clinical_standard_surgery_single_audit (
    case_doc_hash text PRIMARY KEY,
    source_key_hash text NOT NULL,
    source_epoch uuid NOT NULL,
    generation bigint NOT NULL,
    activation bigint NOT NULL,
    body_sha256 text NOT NULL,
    row_stamp text NOT NULL,
    insert_ref text NOT NULL,
    inserted_by name NOT NULL DEFAULT current_user,
    inserted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    rollback_ref text,
    rolled_back_by name,
    rolled_back_at timestamptz
);
COMMIT;
