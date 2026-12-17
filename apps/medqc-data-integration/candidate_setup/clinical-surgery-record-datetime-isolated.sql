-- 仅用于已复制本单例的专用隔离目标。
BEGIN;
DO $$
BEGIN
    IF current_database() !~ '^delivery_cdm_[0-9a-f]{12}$' THEN
        RAISE EXCEPTION 'standard_enrichment_isolated_database';
    END IF;
    IF (SELECT count(*) FROM cdm.surgery_record) <> 1 OR NOT EXISTS (
        SELECT 1 FROM cdm.surgery_record
        WHERE visit_id = '2725811' AND document_id = '5608526||1'
    ) THEN
        RAISE EXCEPTION 'standard_enrichment_isolated_members';
    END IF;
END $$;
ALTER TABLE cdm.surgery_record
    ADD COLUMN IF NOT EXISTS record_datetime timestamp without time zone;
COMMIT;
