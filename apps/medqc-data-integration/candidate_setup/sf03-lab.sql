-- 独立候选，严禁自动执行。仅新增可空列，不改主键、授权及业务值。
BEGIN;
SET LOCAL lock_timeout='3s';
ALTER TABLE cdm.labtest_master ADD COLUMN IF NOT EXISTS sample_datetime timestamp without time zone;
DO $$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='cdm.labtest_master'::regclass
     AND attname='sample_datetime' AND atttypid='timestamp without time zone'::regtype AND NOT attnotnull
     AND NOT attisdropped AND NOT atthasdef AND attgenerated='') THEN
    RAISE EXCEPTION 'sf03_column_incompatible';
 END IF;
END $$;
ALTER TABLE cdm.labtest_master ADD COLUMN IF NOT EXISTS received_datetime timestamp without time zone;
DO $$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='cdm.labtest_master'::regclass
     AND attname='received_datetime' AND atttypid='timestamp without time zone'::regtype AND NOT attnotnull
     AND NOT attisdropped AND NOT atthasdef AND attgenerated='') THEN
    RAISE EXCEPTION 'sf03_column_incompatible';
 END IF;
END $$;
COMMIT;
