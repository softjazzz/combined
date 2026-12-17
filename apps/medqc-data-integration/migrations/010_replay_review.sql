-- 只在 ingest 保存冲突证据摘要。行级审计与本批合格成员同事务。
BEGIN;
CREATE TABLE IF NOT EXISTS cache_raw.replay_review (
    batch_id bigint NOT NULL REFERENCES sync_ops.sync_batch(batch_id),
    interface_name text NOT NULL,
    source_key_hash text NOT NULL CHECK (length(source_key_hash)=64),
    row_hash text NOT NULL CHECK (length(row_hash)=64),
    reason text NOT NULL,
    observations bigint NOT NULL CHECK (observations>0),
    PRIMARY KEY(batch_id,source_key_hash,row_hash)
);
COMMIT;
