-- 独立候选，严禁自动执行。仅新增可空列，不改主键、授权及业务值。
BEGIN;
SET LOCAL lock_timeout='3s';
ALTER TABLE cdm.exam_item_report ADD COLUMN IF NOT EXISTS order_id text;
DO $$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='cdm.exam_item_report'::regclass
     AND attname='order_id' AND atttypid='text'::regtype AND NOT attnotnull
     AND NOT attisdropped AND NOT atthasdef AND attgenerated='') THEN
    RAISE EXCEPTION 'sf03_column_incompatible';
 END IF;
END $$;
COMMIT;
