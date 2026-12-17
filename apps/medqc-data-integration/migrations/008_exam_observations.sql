-- 仅增补 ingest 观测审计；不修改 current raw/CDM 主键、临床列或投递协议。
BEGIN;
CREATE TABLE IF NOT EXISTS sync_ops.exam_capture (
    batch_id bigint PRIMARY KEY REFERENCES sync_ops.sync_batch(batch_id),
    policy text NOT NULL CHECK (policy='exam-equivalent-observations-v1'),
    schema_hash text NOT NULL,
    column_names jsonb NOT NULL,
    fully_read boolean NOT NULL DEFAULT false,
    observed_count bigint NOT NULL DEFAULT 0,
    captured_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS cache_raw.exam_observation (
    batch_id bigint NOT NULL REFERENCES sync_ops.exam_capture(batch_id),
    ordinal bigint NOT NULL CHECK (ordinal>0),
    payload jsonb NOT NULL,
    row_hash text NOT NULL CHECK (length(row_hash)=64),
    PRIMARY KEY (batch_id,ordinal)
);
CREATE TABLE IF NOT EXISTS cache_raw.exam_selection (
    batch_id bigint NOT NULL,
    source_key_hash text NOT NULL CHECK (length(source_key_hash)=64),
    ordinal bigint NOT NULL,
    observation_count bigint NOT NULL CHECK (observation_count>0),
    PRIMARY KEY (batch_id,source_key_hash),
    FOREIGN KEY (batch_id,ordinal) REFERENCES cache_raw.exam_observation(batch_id,ordinal)
);
COMMIT;
