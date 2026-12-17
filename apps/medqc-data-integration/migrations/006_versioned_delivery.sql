-- 仅 ingest，和正式 raw 共用事务；不恢复升级前不可见的历史。
BEGIN;
LOCK TABLE cache_raw.source_record IN SHARE ROW EXCLUSIVE MODE;
CREATE SCHEMA IF NOT EXISTS sync_delivery;
CREATE TABLE IF NOT EXISTS sync_delivery.identity (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    epoch uuid NOT NULL DEFAULT gen_random_uuid()
);
INSERT INTO sync_delivery.identity(singleton) VALUES(true) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS sync_delivery.revision (
    generation bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    interface_name text NOT NULL, source_key_hash text NOT NULL,
    batch_id bigint NOT NULL, schema_hash text NOT NULL, row_hash text NOT NULL,
    payload jsonb NOT NULL, completed_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_delivery.current_revision (
    interface_name text NOT NULL, source_key_hash text NOT NULL,
    generation bigint NOT NULL REFERENCES sync_delivery.revision,
    PRIMARY KEY(interface_name,source_key_hash)
);
CREATE TABLE IF NOT EXISTS sync_delivery.membership (
    batch_id bigint NOT NULL REFERENCES sync_ops.sync_batch,
    interface_name text NOT NULL, source_date date NOT NULL, source_key_hash text NOT NULL,
    generation bigint NOT NULL REFERENCES sync_delivery.revision,
    PRIMARY KEY(batch_id,source_key_hash)
);
CREATE INDEX IF NOT EXISTS membership_date ON sync_delivery.membership
    (interface_name,source_date,source_key_hash);
CREATE INDEX IF NOT EXISTS membership_generation ON sync_delivery.membership(generation);
CREATE TABLE IF NOT EXISTS sync_delivery.route (
    destination uuid NOT NULL, interface_name text NOT NULL, mapping_hash text NOT NULL,
    active boolean NOT NULL DEFAULT true,
    PRIMARY KEY(destination,interface_name,mapping_hash)
);
CREATE TABLE IF NOT EXISTS sync_delivery.pending (
    destination uuid NOT NULL, interface_name text NOT NULL, mapping_hash text NOT NULL,
    source_key_hash text NOT NULL, desired bigint NOT NULL REFERENCES sync_delivery.revision,
    acknowledged bigint NOT NULL DEFAULT 0,
    PRIMARY KEY(destination,interface_name,mapping_hash,source_key_hash)
);
CREATE INDEX IF NOT EXISTS pending_work ON sync_delivery.pending
    (destination,interface_name,mapping_hash,source_key_hash) WHERE desired>acknowledged;
CREATE OR REPLACE FUNCTION sync_delivery.observe_raw() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE g bigint;
BEGIN
    SELECT generation INTO g FROM sync_delivery.current_revision
    WHERE interface_name=NEW.interface_name AND source_key_hash=NEW.source_key_hash;
    IF g IS NULL OR TG_OP='INSERT' OR
       (NEW.row_hash,NEW.schema_hash) IS DISTINCT FROM (OLD.row_hash,OLD.schema_hash) THEN
        INSERT INTO sync_delivery.revision(interface_name,source_key_hash,batch_id,
            schema_hash,row_hash,payload,completed_at)
        VALUES(NEW.interface_name,NEW.source_key_hash,NEW.last_batch_id,
            NEW.schema_hash,NEW.row_hash,NEW.payload,NEW.local_sync_completed_at)
        RETURNING generation INTO g;
        INSERT INTO sync_delivery.current_revision VALUES(NEW.interface_name,NEW.source_key_hash,g)
        ON CONFLICT(interface_name,source_key_hash) DO UPDATE SET generation=excluded.generation;
        INSERT INTO sync_delivery.pending(destination,interface_name,mapping_hash,source_key_hash,desired)
        SELECT destination,interface_name,mapping_hash,NEW.source_key_hash,g
        FROM sync_delivery.route WHERE interface_name=NEW.interface_name AND active
        ON CONFLICT(destination,interface_name,mapping_hash,source_key_hash)
        DO UPDATE SET desired=excluded.desired;
    END IF;
    INSERT INTO sync_delivery.membership VALUES(NEW.last_batch_id,NEW.interface_name,
        (NEW.source_window_start AT TIME ZONE 'Asia/Shanghai')::date,NEW.source_key_hash,g)
    ON CONFLICT(batch_id,source_key_hash) DO NOTHING;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS delivery_observe ON cache_raw.source_record;
CREATE TRIGGER delivery_observe AFTER INSERT OR UPDATE ON cache_raw.source_record
    FOR EACH ROW EXECUTE FUNCTION sync_delivery.observe_raw();
-- 只为升级时可见的 current 创建 revision。不会生成虚构的历史成员关系。
INSERT INTO sync_delivery.revision(interface_name,source_key_hash,batch_id,schema_hash,
    row_hash,payload,completed_at)
SELECT r.interface_name,r.source_key_hash,r.last_batch_id,r.schema_hash,
    r.row_hash,r.payload,r.local_sync_completed_at FROM cache_raw.source_record r
WHERE NOT EXISTS(SELECT 1 FROM sync_delivery.current_revision v
    WHERE v.interface_name=r.interface_name AND v.source_key_hash=r.source_key_hash);
INSERT INTO sync_delivery.current_revision
SELECT interface_name,source_key_hash,max(generation) FROM sync_delivery.revision
GROUP BY interface_name,source_key_hash ON CONFLICT DO NOTHING;
COMMIT;
