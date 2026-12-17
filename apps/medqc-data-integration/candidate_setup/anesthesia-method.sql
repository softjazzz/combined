-- 仅用于审核后的独立 CDM 升级。不得在启动时自动执行。
BEGIN;
SET LOCAL lock_timeout='3s';
ALTER TABLE cdm.anesthesia_record ADD COLUMN IF NOT EXISTS anesthesia_method text;
DO $$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='cdm.anesthesia_record'::regclass
     AND attname='anesthesia_method' AND atttypid='text'::regtype AND NOT attnotnull
     AND NOT attisdropped AND NOT atthasdef AND attgenerated='') THEN
    RAISE EXCEPTION 'anesthesia_method_column_incompatible';
 END IF;
END $$;
COMMIT;
