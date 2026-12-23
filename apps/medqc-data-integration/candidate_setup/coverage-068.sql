-- 仅隔离 PG16 同实例双库。不可用于生产。
BEGIN;
DO $$ BEGIN
 IF current_setting('cluster_name') <> 'delivery_synthetic' OR current_database() !~ '^delivery_cdm_' THEN
  RAISE EXCEPTION 'isolated_only';
 END IF;
END $$;
CREATE TABLE IF NOT EXISTS sync_delivery.coverage_068_history(
 proof_id uuid PRIMARY KEY, run_id text UNIQUE NOT NULL, payload jsonb NOT NULL,
 proof_sha256 text NOT NULL, ing_pid integer NOT NULL, ing_xid xid8 NOT NULL,
 cdm_pid integer NOT NULL, cdm_xid xid8 NOT NULL,
 CHECK(payload->>'proof_id'=proof_id::text AND payload->>'run_id'=run_id)
);
CREATE OR REPLACE VIEW sync_delivery.coverage_068_current WITH (security_barrier=true) AS
SELECT payload#>>'{identity,institute_id}' AS institute_id,
 payload#>>'{identity,patient_id}' AS patient_id,payload#>>'{identity,visit_id}' AS visit_id,
 proof_id,proof_sha256,payload
FROM sync_delivery.coverage_068_history h
WHERE clock_timestamp() < (payload->>'expires_at')::timestamptz
 AND pg_xact_status(h.ing_xid)='in progress' AND pg_xact_status(h.cdm_xid)='in progress'
 AND EXISTS (SELECT FROM pg_locks WHERE pid=h.ing_pid AND locktype='transactionid'
 AND transactionid=h.ing_xid::xid AND mode='ExclusiveLock' AND granted)
 AND EXISTS (SELECT FROM pg_locks WHERE pid=h.cdm_pid AND locktype='transactionid'
 AND transactionid=h.cdm_xid::xid AND mode='ExclusiveLock' AND granted);
COMMIT;
