-- 仅独立 CDM 的服务元数据；不执行业务应用迁移，不改变临床表。
BEGIN;
CREATE SCHEMA IF NOT EXISTS sync_delivery;
CREATE TABLE IF NOT EXISTS sync_delivery.identity (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    epoch uuid NOT NULL DEFAULT gen_random_uuid()
);
INSERT INTO sync_delivery.identity(singleton) VALUES(true) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS sync_delivery.contract (
    interface_name text PRIMARY KEY, source_epoch uuid NOT NULL, mapping_hash text NOT NULL,
    activation bigint NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sync_delivery.receipt (
    source_epoch uuid NOT NULL, interface_name text NOT NULL, source_key_hash text NOT NULL,
    generation bigint NOT NULL, mapping_hash text NOT NULL, activation bigint NOT NULL,
    target_key_hash text NOT NULL,
    PRIMARY KEY(source_epoch,interface_name,source_key_hash),
    UNIQUE(source_epoch,interface_name,target_key_hash)
);
CREATE TABLE IF NOT EXISTS sync_delivery.operation (
    operation_id uuid PRIMARY KEY, source_epoch uuid NOT NULL, interface_name text NOT NULL,
    mapping_hash text NOT NULL, selected bigint NOT NULL, written bigint NOT NULL,
    queue_hash text NOT NULL, scope_hash text NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_delivery.operation_item (
    operation_id uuid NOT NULL REFERENCES sync_delivery.operation DEFERRABLE INITIALLY DEFERRED,
    source_key_hash text NOT NULL, generation bigint NOT NULL,
    PRIMARY KEY(operation_id,source_key_hash)
);
COMMIT;
