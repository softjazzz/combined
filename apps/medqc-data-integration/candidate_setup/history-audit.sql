-- 仅隔离 CDM，显式初始化。无业务表授权或配置变更。
BEGIN;
DO $$ BEGIN
 IF current_setting('cluster_name') <> 'delivery_synthetic' OR current_database() !~ '^delivery_cdm_[0-9a-f]{12}$'
 OR current_setting('server_version_num')::int/10000<>16 THEN RAISE EXCEPTION 'isolated_only'; END IF;
END $$;
CREATE TABLE sync_delivery.history_action_v1 (
 run_id uuid NOT NULL, plan_sha text NOT NULL, approval text NOT NULL,
 interface_name text NOT NULL, source_key_hash text NOT NULL,
 category text NOT NULL CHECK(category IN ('fill','insert')), generation bigint NOT NULL,
 before_hash text NOT NULL, after_hash text NOT NULL, proof text NOT NULL,
 fields text[] NOT NULL, committed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(run_id,source_key_hash)
);
COMMIT;
