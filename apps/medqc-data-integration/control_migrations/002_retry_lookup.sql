BEGIN;
-- 仅索引；预算和时间保存在原有record_json，旧任务记录不重写。
CREATE INDEX IF NOT EXISTS unit_retry_candidates ON sync_control.job_unit(job_id)
WHERE status='failed' AND record_json->'result'->>'retry_policy'='bounded';
COMMIT;
