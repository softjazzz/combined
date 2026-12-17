-- 仅 ingest 保护元数据；不改临床 raw，不伪造既有确认锚点。
BEGIN;
LOCK TABLE cache_raw.source_record IN SHARE ROW EXCLUSIVE MODE;
CREATE TABLE IF NOT EXISTS sync_delivery.destination_binding (
    destination uuid PRIMARY KEY, binding_hash text NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_delivery.destination_anchor (
    destination uuid NOT NULL, interface_name text NOT NULL,
    operation_id uuid NOT NULL, commit_order bigint NOT NULL,
    PRIMARY KEY(destination,interface_name)
);
CREATE TABLE IF NOT EXISTS sync_delivery.key_contract (
    interface_name text NOT NULL, mapping_hash text NOT NULL, source_fields text[] NOT NULL,
    PRIMARY KEY(interface_name,mapping_hash)
);
CREATE TABLE IF NOT EXISTS sync_delivery.key_owner (
    interface_name text NOT NULL, mapping_hash text NOT NULL, source_key_hash text NOT NULL,
    key_hash bytea NOT NULL,
    PRIMARY KEY(interface_name,mapping_hash,source_key_hash)
);
CREATE INDEX IF NOT EXISTS key_owner_lookup ON sync_delivery.key_owner
    (interface_name,mapping_hash,key_hash);
CREATE OR REPLACE FUNCTION sync_delivery.target_key_hash(value jsonb, fields text[])
RETURNS bytea LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT sha256(convert_to(jsonb_agg(value->>field ORDER BY position)::text,'UTF8'))
    FROM unnest(fields) WITH ORDINALITY AS keys(field,position)
$$;
CREATE OR REPLACE FUNCTION sync_delivery.observe_target_keys() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO sync_delivery.key_owner(interface_name,mapping_hash,source_key_hash,key_hash)
    SELECT NEW.interface_name,mapping_hash,NEW.source_key_hash,
        sync_delivery.target_key_hash(NEW.payload,source_fields)
    FROM sync_delivery.key_contract WHERE interface_name=NEW.interface_name
    ON CONFLICT(interface_name,mapping_hash,source_key_hash) DO UPDATE SET key_hash=excluded.key_hash
    WHERE sync_delivery.key_owner.key_hash IS DISTINCT FROM excluded.key_hash;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS delivery_target_keys ON cache_raw.source_record;
CREATE TRIGGER delivery_target_keys AFTER INSERT OR UPDATE ON cache_raw.source_record
    FOR EACH ROW EXECUTE FUNCTION sync_delivery.observe_target_keys();
COMMIT;
