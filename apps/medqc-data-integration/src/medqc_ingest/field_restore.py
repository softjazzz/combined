"""仅恢复既有投影遗漏的明确源列。复用 v2 投递的锁、事务、回执和全量核对。"""

from medqc_ingest.domain import ErrorKind, IngestError, canonical_json, sha256_hex

ADDITIONS = {
    "web.exam_item_report": {"order_id": "text"},
    "web.labtest_master": {"sample_datetime": "datetime", "received_datetime": "datetime"},
}


def fields_for(name, target):
    fields = tuple(ADDITIONS.get(name, ()))
    if not fields or not set(fields).intersection(target.required_columns):
        return ()
    check(
        target.qualified_name == "cdm." + name[4:] and set(fields) <= set(target.required_columns)
    )
    return fields


def check(ok):
    if not ok:
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "field_history_conflict")


def protect(
    q,
    target,
    projected,
    receipt,
    activation,
    generation,
    epoch,
    source_key,
    mapping,
    prior_mapping,
    bootstrap,
    incremental=False,
):
    table = target.qualified_name
    keys = {k: projected[k] for k in target.primary_key}
    where = " AND ".join(f"{k}=%s" for k in keys)
    if receipt is None:
        check(not bootstrap)
        return
    if incremental and not bootstrap and receipt[2] == activation - 1:
        # 旧回执只接受同一完整键自然产生的更高代际，禁止借增量重发旧材料。
        check(receipt[1] == prior_mapping and receipt[0] < generation)
        q.execute(f"SELECT 1 FROM {target.qualified_name} WHERE {where} FOR UPDATE", tuple(keys.values()))
        check(q.fetchone() == (1,))
    elif receipt[2] == activation:
        check(not bootstrap and receipt[1] == mapping and receipt[0] <= generation)
        q.execute(f"SELECT 1 FROM {table} WHERE {where} FOR UPDATE", tuple(keys.values()))
        check(q.fetchone() == (1,))
    else:
        check(bootstrap and receipt == (generation, prior_mapping, activation - 1))
    q.execute(
        """SELECT target_key_hash FROM sync_delivery.receipt WHERE source_epoch=%s
                 AND interface_name=%s AND source_key_hash=%s FOR UPDATE""",
        (epoch, "web." + target.table, source_key),
    )
    check(q.fetchone() == (sha256_hex(canonical_json(keys)),))


def restore_field(q, target, projected):
    cols = tuple(ADDITIONS["web." + target.table])
    others = [k for k in target.target_columns if k not in cols]
    # 一次锁定并比较原投影全列。既有非空扩展值只能相等，禁止清空或选版本。
    where = " AND ".join(f"{k} IS NOT DISTINCT FROM %s" for k in others)
    args = tuple(projected[k] for k in others)
    values = tuple(projected[k] for k in cols)
    select = f"SELECT {','.join(cols)} FROM {target.qualified_name} WHERE {where}"
    q.execute(select + " FOR UPDATE", args)
    old = q.fetchone()
    check(old and all(a is None or a == b for a, b in zip(old, values, strict=True)))
    if old != values:
        changes = ",".join(f"{k}=%s" for k in cols)
        q.execute(f"UPDATE {target.qualified_name} SET {changes} WHERE {where}", values + args)
        check(q.rowcount == 1)
    q.execute(select, args)
    check(q.fetchone() == values)
    return 1  # 完成回执升级的行数，包括原值为空且仍应为空的记录


def insert_new(q, target, projected):
    cols = target.target_columns
    params = ",".join(["%s"] * len(cols))
    q.execute(
        f"INSERT INTO {target.qualified_name}({','.join(cols)}) "
        f"VALUES({params}) ON CONFLICT DO NOTHING",
        tuple(projected[k] for k in cols),
    )
    check(q.rowcount == 1)
    return 1
