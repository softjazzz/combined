-- 仅 CDM 回执顺序；完整目标恢复后，用 ingest 的确认锚点识别回退。
BEGIN;
ALTER TABLE sync_delivery.operation ADD COLUMN IF NOT EXISTS
    commit_order bigint GENERATED ALWAYS AS IDENTITY;
CREATE UNIQUE INDEX IF NOT EXISTS operation_commit_order ON sync_delivery.operation(commit_order);
ALTER TABLE sync_delivery.contract ADD COLUMN IF NOT EXISTS
    bootstrap_required boolean NOT NULL DEFAULT false;
COMMIT;
