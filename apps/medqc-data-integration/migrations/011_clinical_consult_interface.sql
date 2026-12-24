-- 仅在 ingest 库幂等登记默认关闭的 Clinical 会诊补充源接口；不改动 cdm.consultation_record，不污染 40+4 主目录。
BEGIN;
INSERT INTO sync_ops.source_interface (
    interface_name,
    procedure_name,
    argument_count,
    key_fields,
    publish_target,
    is_enabled,
    evidence_version
) VALUES (
    'clinical.public.consultation_record',
    'clinical.public.consultation_record',
    1,
    '["institute_id","patient_id","visit_id","document_id","host_institute"]'::jsonb,
    'cdm.consultation_record',
    false,
    'clinical-consult-insert-v1'
)
ON CONFLICT DO NOTHING;

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM sync_ops.source_interface
        WHERE interface_name = 'clinical.public.consultation_record'
          AND procedure_name = 'clinical.public.consultation_record'
          AND argument_count = 1
          AND publish_target = 'cdm.consultation_record'
          AND NOT is_enabled
          AND key_fields = '["institute_id","patient_id","visit_id","document_id","host_institute"]'::jsonb
    ) THEN
        RAISE EXCEPTION 'clinical_consult_registration_conflict';
    END IF;
END $$;
COMMIT;
