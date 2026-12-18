"""已投递麻醉单升级。沿用投递事务、合同激活和回执，不允许全行覆盖。"""

from medqc_ingest.domain import ErrorKind, IngestError, canonical_json, sha256_hex


def check(ok):
    if not ok:
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "anesthesia_history_conflict")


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
    check(target.qualified_name == "cdm.anesthesia_record")
    keys = {k: projected[k] for k in target.primary_key}
    where = " AND ".join(f"{k}=%s" for k in keys)
    if receipt is None:
        # 字段恢复不兼做缺行补写。日常新增禁止接管外来同键行。
        check(not bootstrap)
        return
    if incremental and not bootstrap and receipt[2] == activation - 1:
        # 旧回执只接受同一完整键自然产生的更高代际，禁止借增量重发旧材料。
        check(receipt[1] == prior_mapping and receipt[0] < generation)
        q.execute(f"SELECT 1 FROM {target.qualified_name} WHERE {where} FOR UPDATE", tuple(keys.values()))
        check(q.fetchone() == (1,))
    elif receipt[2] == activation:
        check(not bootstrap and receipt[1] == mapping and receipt[0] <= generation)
        q.execute(
            f"SELECT 1 FROM cdm.anesthesia_record WHERE {where} FOR UPDATE", tuple(keys.values())
        )
        check(q.fetchone() == (1,))
    else:
        check(bootstrap and receipt == (generation, prior_mapping, activation - 1))
    q.execute(
        """SELECT target_key_hash FROM sync_delivery.receipt WHERE source_epoch=%s
                 AND interface_name='web.anesthesia_record' AND source_key_hash=%s FOR UPDATE""",
        (epoch, source_key),
    )
    check(q.fetchone() == (sha256_hex(canonical_json(keys)),))


def restore_field(q, target, projected):
    field = "anesthesia_method"
    method = projected[field]
    check(isinstance(method, str) and method.strip())
    keys = {k: projected[k] for k in target.primary_key}
    # 投影列来自已校验的正式合同。用数据库类型比较日期和数值。
    where = " AND ".join(f"{k}=%s" for k in keys)
    others = [k for k in target.target_columns if k != field]
    match = " AND ".join(f"{k} IS NOT DISTINCT FROM %s" for k in others)
    q.execute(
        f"SELECT {field}, ({match}) FROM cdm.anesthesia_record WHERE {where} FOR UPDATE",
        (*[projected[k] for k in others], *keys.values()),
    )
    row = q.fetchone()
    check(row and row[1] and row[0] in (None, method))
    if row[0] is None:
        q.execute(
            f"UPDATE cdm.anesthesia_record SET {field}=%s WHERE {where} AND {field} IS NULL",
            (method, *keys.values()),
        )
        check(q.rowcount == 1)
    q.execute(
        f"SELECT {field}, ({match}) FROM cdm.anesthesia_record WHERE {where}",
        (*[projected[k] for k in others], *keys.values()),
    )
    check(q.fetchone() == (method, True))
    return 1


def insert_new(q, target, projected):
    cols = target.target_columns
    params = ",".join(["%s"] * len(cols))
    q.execute(
        f"INSERT INTO cdm.anesthesia_record({','.join(cols)}) "
        f"VALUES({params}) ON CONFLICT DO NOTHING",
        tuple(projected[k] for k in cols),
    )
    check(q.rowcount == 1)
    return 1
