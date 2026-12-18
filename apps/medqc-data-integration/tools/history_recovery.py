"""仅本机隔离库。一次只处理一个合同，输入源键摘要，不访问客户源。"""

import argparse
import hashlib
import json
import os
import re
import sys
from contextlib import ExitStack, closing, contextmanager
from datetime import date
from pathlib import Path
from uuid import uuid4, UUID, uuid5
import psycopg2
import upgrade_final as up
from medqc_ingest import field_restore, anesthesia_method
from medqc_ingest.config import PassfilePostgresSettings
from medqc_ingest.delivery import contract_identity
from medqc_ingest.domain import (
    IngestError,
    canonical_json,
    sha256_hex,
    project_record,
    advisory_lock_key,
    schema_signature,
)
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.repositories.postgres import PostgresCdmRepository
from dataclasses import replace

FIELDS = {
    **{k: tuple(v) for k, v in field_restore.ADDITIONS.items()},
    "web.anesthesia_record": ("anesthesia_method",),
}
# 只对合成样本定义正向状态，不能据此推断院方编码。
STATUS = {
    "web.exam_item_report": ("report_status", "已审核"),
    "web.labtest_master": ("labtest_result_status", "已审核"),
    "web.anesthesia_record": ("document_status", "有效"),
}
# DSH AUDIT-R2 表 02。只证明既有发布行可继续核验补列，不提供首次发布资格。
FIELD_STATUS = {
    "web.exam_item_report": "已出报告",
    "web.labtest_master": None,
    "web.anesthesia_record": "保存",
}
MODES = ("inspect", "plan", "dry-run", "apply", "resume", "verify", "rollback-plan")
AUDIT = "sync_delivery.history_action_v1"


class Block(ValueError):
    pass


def need(ok, reason):
    if not ok:
        raise Block(reason)


def digest(value):
    return sha256_hex(canonical_json(value))


def one(q, sql, args=()):
    q.execute(sql, args)
    row = q.fetchone()
    need(q.fetchone() is None, "multiple")
    return row


def protected(path):
    need(
        path.is_file()
        and not path.is_symlink()
        and path.stat().st_uid == os.geteuid()
        and not path.stat().st_mode & 0o077,
        "private_file",
    )
    return path.read_bytes()


def save(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def valid_keys(keys):
    need(
        isinstance(keys, list)
        and 0 < len(keys) <= 5000
        and all(isinstance(k, str) and re.fullmatch("[0-9a-f]{64}", k) for k in keys)
        and len(set(keys)) == len(keys),
        "key_list",
    )
    return sorted(keys)


@contextmanager
def session(settings, name, write=False):
    need(name in FIELDS, "special_adapter_required")
    with ExitStack() as stack:
        qs = []
        for cfg, role in zip(settings, ("ingest", "cdm"), strict=True):
            require_isolated_target(cfg, role)
            need(cfg.port == 62996, "isolated_port")
            conn = stack.enter_context(closing(psycopg2.connect(**cfg.connection_kwargs())))
            conn.set_session(
                readonly=not write, isolation_level="READ COMMITTED" if write else "REPEATABLE READ"
            )
            q = stack.enter_context(conn.cursor())
            q.execute(
                "SET LOCAL search_path=pg_catalog; SET LOCAL timezone='UTC'; SET LOCAL lock_timeout='2s'"
            )
            need(
                one(
                    q,
                    "SELECT current_setting('cluster_name'),current_setting('server_version_num')::int/10000,current_database(),inet_server_addr()::text",
                )
                == ("delivery_synthetic", 16, cfg.database, "127.0.0.1/32"),
                "isolated_cluster",
            )
            qs.append(q)
        i, c = qs
        if write:
            # 排他维护批次。与日批共用目标锁，表锁防止并发新键、归属和未提交原始版本漂移。
            for key, shared in (("delivery:destination", "_shared"), ("target:" + name, "")):
                need(
                    one(
                        c,
                        "SELECT pg_try_advisory_xact_lock" + shared + "(%s)",
                        (advisory_lock_key(key),),
                    )
                    == (True,),
                    "busy",
                )
            i.execute("""LOCK TABLE cache_raw.source_record,sync_delivery.current_revision,
            cache_raw.replay_review,sync_delivery.revision,sync_delivery.membership,sync_ops.sync_batch,sync_ops.source_schema,
            sync_delivery.route,sync_delivery.pending,sync_delivery.identity,sync_delivery.destination_binding,
            sync_delivery.destination_anchor,sync_delivery.key_contract,sync_delivery.key_owner
            IN SHARE ROW EXCLUSIVE MODE""")
            c.execute(
                "LOCK TABLE sync_delivery.identity,sync_delivery.contract,sync_delivery.receipt,"
                "sync_delivery.operation,sync_delivery.operation_item,"
                + AUDIT
                + ",cdm."
                + name[4:]
                + " IN SHARE ROW EXCLUSIVE MODE"
            )
        yield i, c


class Context:
    def __init__(self, i, c, name, *, endpoint=("127.0.0.1", 62996)):
        self.i, self.c, self.name = i, c, name
        repo = PostgresCdmRepository(None)
        repo._connection = c.connection

        def spec(rev):
            s = up.specs(rev)[name]
            return replace(s, publish=repo.prepare_target_contract(s.publish))

        self.spec = spec(up.UNIFIED_REVISION)
        self.old = spec(up.DISCHARGE_TIME_REVISION)
        self.m = contract_identity(self.spec, up.DELIVERY)
        self.prev = contract_identity(self.old, up.DELIVERY)
        self.t = t = self.spec.publish
        self.table = t.qualified_name
        self.fields = FIELDS[name]
        need(
            self.table == "cdm." + name[4:]
            and set(self.old.publish.target_columns) == set(t.target_columns) - set(self.fields),
            "projection",
        )
        self.src = one(i, "SELECT epoch::text FROM sync_delivery.identity")[0]
        self.dst = one(c, "SELECT epoch::text FROM sync_delivery.identity")[0]
        db = one(
            c,
            "SELECT current_database(),oid::bigint FROM pg_database WHERE datname=current_database()",
        )
        self.binding = digest([endpoint[0].lower(), endpoint[1], *db])
        need(
            one(
                i,
                "SELECT binding_hash FROM sync_delivery.destination_binding WHERE destination=%s",
                (self.dst,),
            )
            == (self.binding,),
            "destination_binding",
        )
        anchor = one(
            i,
            "SELECT operation_id::text,commit_order FROM sync_delivery.destination_anchor WHERE destination=%s AND interface_name=%s",
            (self.dst, name),
        )
        need(
            anchor
            and one(
                c,
                "SELECT 1 FROM sync_delivery.operation WHERE operation_id=%s AND commit_order=%s AND interface_name=%s AND source_epoch=%s",
                (*anchor, name, self.src),
            ),
            "anchor",
        )
        active = one(
            c,
            "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required FROM sync_delivery.contract WHERE interface_name=%s",
            (name,),
        )
        need(
            active and active[:2] == (self.src, self.m) and not active[3] and active[2] > 1,
            "activation",
        )
        self.a = active[2]
        self.route = up.queue(self.m, self.a)
        self.previous = up.queue(self.prev, self.a - 1)
        need(
            one(
                i,
                "SELECT mapping_hash FROM sync_delivery.route WHERE destination=%s AND interface_name=%s AND active",
                (self.dst, name),
            )
            == (self.route,),
            "route_drift",
        )
        need(
            one(
                i,
                "SELECT active FROM sync_delivery.route WHERE destination=%s AND interface_name=%s AND mapping_hash=%s",
                (self.dst, name, self.previous),
            )
            == (False,),
            "old_route",
        )
        for route in (self.route, self.previous):
            need(
                one(
                    i,
                    "SELECT source_fields FROM sync_delivery.key_contract WHERE interface_name=%s AND mapping_hash=%s",
                    (name, route),
                )
                == (list(t.source_key_fields),),
                "key_contract",
            )
        self.contract = digest(
            [self.src, self.dst, self.binding, self.m, self.a, self.prev, self.route, self.previous]
        )
        self.where = " AND ".join(k + "=%s" for k in t.primary_key)

    def preload(self, keys):
        # 原库 operation_item / revision 无按源键的独立索引。每批只扫描一次。
        self.i.execute(
            """SELECT source_key_hash,max(generation),count(*) FROM sync_delivery.revision
        WHERE interface_name=%s AND source_key_hash=ANY(%s) GROUP BY 1""",
            (self.name, keys),
        )
        self.generations = {k: (g, n) for k, g, n in self.i}
        self.c.execute(
            """WITH counts AS (
            SELECT operation_id,count(*) n FROM sync_delivery.operation_item GROUP BY 1
        )
        SELECT x.source_key_hash,x.generation,o.source_epoch::text,o.operation_id::text,
               o.mapping_hash,o.queue_hash,o.scope_hash,o.commit_order,o.selected,o.written,t.n
        FROM sync_delivery.operation_item x JOIN sync_delivery.operation o USING(operation_id)
        JOIN counts t USING(operation_id)
        WHERE o.interface_name=%s AND x.source_key_hash=ANY(%s)
        ORDER BY o.commit_order""",
            (self.name, keys),
        )
        self.ops = {}
        for k, g, epoch, *op in self.c:
            self.ops.setdefault(k, []).append((g, epoch, tuple(op)))
        # operation_item 没有逐行 written。按 #217 的同激活回执命中规则
        # 重建混合批次的首次出现次数，必须与实际写入数对平。
        mixed = {op[0] for rows in self.ops.values() for _, _, op in rows if 0 < op[6] < op[5]}
        self.mixed_verified = set()
        if mixed:
            self.c.execute(
                """WITH history AS (
                  SELECT o.operation_id,o.written,
                    row_number() OVER (PARTITION BY o.source_epoch,o.interface_name,
                        o.mapping_hash,o.queue_hash,x.source_key_hash,x.generation
                        ORDER BY o.commit_order) AS occurrence
                  FROM sync_delivery.operation_item x
                  JOIN sync_delivery.operation o USING(operation_id)
                  WHERE o.interface_name=%s AND o.source_epoch=%s
                )
                SELECT operation_id::text FROM history WHERE operation_id=ANY(%s::uuid[])
                GROUP BY operation_id,written HAVING count(*) FILTER (WHERE occurrence=1)=written""",
                (self.name, self.src, sorted(mixed)),
            )
            self.mixed_verified = {oid for (oid,) in self.c}
        self.c.execute(
            """SELECT source_epoch::text,generation,mapping_hash,activation,target_key_hash,source_key_hash
        FROM sync_delivery.receipt WHERE interface_name=%s""",
            (self.name,),
        )
        self.by_source = {}
        self.by_target = {}
        for r in self.c:
            self.by_source.setdefault(r[5], []).append(r)
            self.by_target.setdefault(r[4], []).append(r)

        self.i.execute(
            """SELECT r.source_key_hash,r.source_key,r.payload,r.row_hash,r.schema_hash,v.generation,v.completed_at,
            v.batch_id,r.last_batch_id,r.last_seen_at,r.local_sync_completed_at,
            (v.interface_name=r.interface_name AND v.source_key_hash=r.source_key_hash AND
             v.row_hash=r.row_hash AND v.payload=r.payload AND v.schema_hash=r.schema_hash),
            sync_delivery.target_key_hash(r.payload,%s::text[])
            FROM cache_raw.source_record r JOIN sync_delivery.current_revision x USING(interface_name,source_key_hash)
            JOIN sync_delivery.revision v ON v.generation=x.generation
            WHERE r.interface_name=%s AND r.source_key_hash=ANY(%s)""",
            (list(self.t.source_key_fields), self.name, keys),
        )
        self.raw = {}
        self.hashes = {}
        for row in self.i:
            need(row[0] not in self.raw, "duplicate_source")
            self.raw[row[0]] = row[1:-1]
            self.hashes[row[0]] = bytes(row[-1])
        self.i.execute(
            """SELECT mapping_hash,key_hash,source_key_hash FROM sync_delivery.key_owner
            WHERE interface_name=%s AND mapping_hash=ANY(%s) AND key_hash=ANY(%s::bytea[])""",
            (self.name, [self.route, self.previous], list(self.hashes.values())),
        )
        self.owners = {}
        for route, owner, k in self.i:
            self.owners.setdefault((route, bytes(owner)), []).append((k,))
        self.i.execute(
            """SELECT m.source_key_hash,m.generation,m.batch_id,m.source_date::text
            FROM sync_delivery.membership m JOIN sync_ops.sync_batch b USING(batch_id,interface_name)
            WHERE m.interface_name=%s AND m.source_key_hash=ANY(%s) AND b.status='succeeded'
            ORDER BY m.batch_id""",
            (self.name, keys),
        )
        self.members = {}
        for k, g, b, d in self.i:
            self.members.setdefault((k, g), []).append((b, d))
        self.i.execute(
            "SELECT source_key_hash FROM cache_raw.replay_review WHERE interface_name=%s AND source_key_hash=ANY(%s)",
            (self.name, keys),
        )
        self.reviews = {k for (k,) in self.i}
        self.schema = schema_signature(self.spec.source_columns)[0]
        self.schema_cols = one(
            self.i,
            "SELECT column_names FROM sync_ops.source_schema WHERE interface_name=%s AND schema_hash=%s",
            (self.name, self.schema),
        )
        self.i.execute(
            """SELECT mapping_hash,source_key_hash,desired,acknowledged FROM sync_delivery.pending
          WHERE destination=%s AND interface_name=%s AND mapping_hash=ANY(%s) AND source_key_hash=ANY(%s)""",
            (self.dst, self.name, [self.route, self.previous], keys),
        )
        self.pending = {(route, k): (d, a) for route, k, d, a in self.i}

    def freeze(self, key, start, end):
        n = self.name
        row = self.raw.get(key)
        need(row and row[-1], "raw_revision")
        sk, payload, rh, sh, g, at, batch, last, *_ = row
        cols = self.spec.source_columns
        need(set(payload) == set(cols), "raw_field_absent")
        need(
            sk == {k: payload[k] for k in self.spec.key_fields}
            and all(isinstance(v, str) and v.strip() for v in sk.values())
            and digest(sk) == key,
            "identity",
        )
        need(
            digest(payload) == rh and sh == self.schema and self.schema_cols == (list(cols),),
            "raw_hash",
        )
        need(self.generations.get(key, (None,))[0] == g, "stale_revision")
        members = self.members.get((key, g), [])
        need(
            {batch, last} <= set(b for b, d in members)
            and any(start <= d <= end for b, d in members),
            "membership",
        )
        need(key not in self.reviews, "unresolved_review")
        for route in (self.route, self.previous):
            owners = self.owners.get((route, self.hashes[key]), [])
            need(
                (owners == [(key,)] if route == self.route else owners in ([], [(key,)])),
                "key_owner",
            )
        reasons = {}
        clean = dict(payload)
        for f in self.fields:
            value = payload[f]
            if value is None:
                reasons[f] = "null"
            elif not isinstance(value, str):
                raise Block("raw_type")
            elif not value.strip():
                reasons[f] = "blank"
                clean[f] = None
        try:
            projected = project_record(self.spec, clean, at)
        except (IngestError, ValueError, OverflowError):
            raise Block("invalid_projection") from None
        for f in self.fields:
            if projected[f] is None:
                reasons.setdefault(f, "no_exact_value")
        keys = {k: projected[k] for k in self.t.primary_key}
        # 与 delivery.py 的 receipt 完全同构，非 ingest 侧的有序值数组哈希。
        th = sha256_hex(canonical_json({k: projected[k] for k in self.t.primary_key}))
        pin = digest([key, rh, sh, g, str(at), str(row[8]), str(row[9]), members, th])
        return projected, keys, th, g, pin, reasons

    def examine(self, key, scope):
        p, keys, th, g, pin, reasons = self.freeze(key, scope["start"], scope["end"])
        matches = set(self.by_source.get(key, ())) | set(self.by_target.get(th, ()))
        need(len(matches) <= 1, "receipt_collision")
        r = next(iter(matches), None)
        field, synthetic = STATUS[self.name]
        state = self.raw[key][1][field]
        waiting = self.pending.get((self.route, key))
        history = self.ops.get(key, [])
        ops = [op for gen, epoch, op in history if gen == g and epoch == self.src]
        need(all(gen <= g and epoch == self.src for gen, epoch, _ in history), "operation_epoch")
        curr = one(
            self.c,
            "SELECT to_jsonb(t) FROM " + self.table + " t WHERE " + self.where,
            tuple(keys.values()),
        )
        fill = []
        if r:
            need(curr, "receipt_without_target")
        if scope["category"] == "field":
            need(state == FIELD_STATUS[self.name], "lifecycle_unconfirmed_or_revoked")
            if self.name == "web.exam_item_report" and curr:
                # 旧检查投影不写 document_status。有独立状态时不能推断与报告状态等价。
                need(curr[0].get("document_status") is None, "unverified_target_status")
            if state is None:
                need(r, "null_lab_requires_published_field")
        else:
            need(state == synthetic, "lifecycle_unconfirmed_or_revoked")
        if r:
            need(
                r[0] == self.src
                and r[1] == g
                and r[4:] == (th, key)
                and r[2:4] in ((self.m, self.a), (self.prev, self.a - 1)),
                "receipt_drift",
            )
            route = up.queue(r[2], r[3])
            # 首次必须可能写入，重放必须可能命中回执，两者都要有完整逐键证据。
            need(
                ops
                and all(
                    op[1:3] == (r[2], route)
                    and op[5] == op[7] > 0
                    and (0 < op[6] <= op[5] if idx == 0 else 0 <= op[6] < op[5])
                    and bool(re.fullmatch("[0-9a-f]{64}", op[3]))
                    and (idx == 0 or ops[idx - 1][4] < op[4])
                    for idx, op in enumerate(ops)
                ),
                "operation",
            )
            mixed = [op for op in ops if 0 < op[6] < op[5]]
            need(all(op[0] in self.mixed_verified for op in mixed), "mixed_count_unproven")
            if len(ops) > 1 or mixed:
                replay_scopes = {
                    digest({"source_date": d, "batches": [b]}) for b, d in self.members[key, g]
                }
                need(all(op[3] in replay_scopes for op in ops[1:] + mixed), "unproven_replay")
            if route == self.previous:
                need(
                    waiting is None
                    and self.pending.get((route, key)) == (g, g)
                    and self.owners.get((route, self.hashes[key])) == [(key,)],
                    "old_pending",
                )
            else:
                need(waiting and waiting[0] == g, "pending")
            unchanged = [col for col in self.t.target_columns if col not in self.fields]
            check_sql = " AND ".join(col + " IS NOT DISTINCT FROM %s" for col in unchanged)
            need(
                one(
                    self.c,
                    "SELECT " + check_sql + " FROM " + self.table + " WHERE " + self.where,
                    tuple(p[k] for k in unchanged) + tuple(keys.values()),
                )
                == (True,),
                "clinical_drift",
            )
            for col in self.fields:
                if curr[0][col] is None:
                    if p[col] is not None:
                        fill.append(col)
                else:
                    need(
                        one(
                            self.c,
                            "SELECT "
                            + col
                            + " IS NOT DISTINCT FROM %s FROM "
                            + self.table
                            + " WHERE "
                            + self.where,
                            (p[col], *keys.values()),
                        )
                        == (True,),
                        "value_conflict" if col in self.fields else "clinical_drift",
                    )
            status = (
                "fill"
                if fill
                else ("no_source_value" if len(reasons) == len(self.fields) else "equal")
            )
            if scope["category"] == "row":
                status = "already_present"
        else:
            need(not curr, "unowned_target")
            need(scope["category"] == "row", "never_published")
            need(waiting == (g, 0) and not ops, "pending_or_previous_operation")
            need(not history, "historical_operation")
            need(self.generations[key][1] == 1, "multiple_versions")
            status = "insert"
        return (
            dict(
                key=key,
                status=status,
                pin=pin,
                target=th,
                generation=g,
                columns=fill,
                reasons=reasons,
                before=digest(curr),
                proof=digest([r, ops]),
                pending=waiting and list(waiting),
            ),
            p,
            keys,
            ops,
        )

    def unchanged(self, entries):
        # 精确保护未授权的目标行。稳定排序、流式计算，不导出整行。
        # 每次 Context 锁定唯一接口与 schema.table，回执摘要仅在此表内使用。
        targets = {e["target"] for e in entries if e["status"] in ("fill", "insert")}
        # 仅输出主键和完整行摘要，避免逐行传输未授权临床材料。
        cols = ",".join(self.t.primary_key)
        self.c.execute(
            "SELECT "
            + cols
            + ",sha256(convert_to(to_jsonb(t)::text,'UTF8')) FROM "
            + self.table
            + " t ORDER BY "
            + cols
        )
        stamp = hashlib.sha256()
        for row in self.c:
            if digest(dict(zip(self.t.primary_key, row[:-1], strict=True))) not in targets:
                stamp.update(row[-1])
        return stamp.hexdigest()

    def action(self, plan, entry, approval, mode, plan_sha):
        key = entry["key"]
        job = plan["id"]
        log = one(
            self.c,
            "SELECT plan_sha,approval,after_hash,proof FROM "
            + AUDIT
            + " WHERE run_id=%s AND source_key_hash=%s",
            (job, key),
        )
        now, p, keys, ops = self.examine(key, plan["scope"])
        need(now["pin"] == entry["pin"], "source_drift")
        op = str(uuid5(UUID(job), key))
        is_row = entry["status"] == "insert"
        write = mode in ("apply", "resume")
        if log:
            need(log[0] == plan_sha and (not write or log[1] == approval), "approval_changed")
            need((now["before"], now["proof"]) == log[2:], "after_drift")
            need(now["status"] in ("already_present", "equal"), "after_state")
            if is_row:
                need(ops[0][0] == op and ops[0][3] == plan_sha, "recovery_operation")
                if now["pending"] == entry["pending"] and write:
                    self.ack(entry, op, ops[0][4])
                    return "ack_only"
                need(now["pending"] == [entry["generation"]] * 2, "ack_required")
            else:
                need(now["pending"] == entry["pending"], "pending_drift")
            return "verified"
        need(entry == now, "plan_drift")
        need(mode not in ("verify", "rollback-plan"), "not_applied")
        if not write:
            return "ready"
        g = entry["generation"]
        if is_row:
            adapter = anesthesia_method if self.name == "web.anesthesia_record" else field_restore
            adapter.insert_new(self.c, self.t, p)
            self.c.execute(
                """INSERT INTO sync_delivery.receipt
            (source_epoch,interface_name,source_key_hash,generation,mapping_hash,activation,target_key_hash)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (self.src, self.name, key, g, self.m, self.a, entry["target"]),
            )
            self.c.execute(
                """INSERT INTO sync_delivery.operation
            (operation_id,source_epoch,interface_name,mapping_hash,selected,written,queue_hash,scope_hash)
            VALUES (%s,%s,%s,%s,1,1,%s,%s) RETURNING commit_order""",
                (op, self.src, self.name, self.m, self.route, plan_sha),
            )
            order = self.c.fetchone()[0]
            self.c.execute(
                "INSERT INTO sync_delivery.operation_item VALUES(%s,%s,%s)", (op, key, g)
            )
            self.ack(entry, op, order)
        else:
            cols = now["columns"]
            need(cols and set(cols) <= set(self.fields), "column_scope")
            extras = "SELECT to_jsonb(t) - %s::text[] FROM " + self.table + " t WHERE " + self.where
            params = (cols, *keys.values())
            original = one(self.c, extras, params)
            self.c.execute(
                "UPDATE "
                + self.table
                + " SET "
                + ",".join(k + "=%s" for k in cols)
                + " WHERE "
                + self.where
                + " AND "
                + " AND ".join(k + " IS NULL" for k in cols),
                tuple(p[k] for k in cols) + tuple(keys.values()),
            )
            need(self.c.rowcount == 1 and one(self.c, extras, params) == original, "target_changed")
        if is_row:
            # 只重读本次新插入对象。不得重用插入前的空回执，或替换同批其他键的快照。
            fresh = Context(self.i, self.c, self.name)
            fresh.preload([key])
        else:
            fresh = self
        after = fresh.examine(key, plan["scope"])[0]
        need(
            after["status"] in ("already_present", "equal") and after["pin"] == entry["pin"],
            "readback",
        )
        self.c.execute(
            "INSERT INTO "
            + AUDIT
            + "(run_id,plan_sha,approval,interface_name,source_key_hash,category,generation,before_hash,after_hash,proof,fields) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                job,
                plan_sha,
                approval,
                self.name,
                key,
                entry["status"],
                g,
                entry["before"],
                after["before"],
                after["proof"],
                entry["columns"],
            ),
        )
        return entry["status"]

    def ack(self, entry, op, order):
        self.i.execute(
            """UPDATE sync_delivery.pending SET acknowledged=desired WHERE destination=%s
        AND interface_name=%s AND mapping_hash=%s AND source_key_hash=%s AND desired=%s AND acknowledged=0""",
            (self.dst, self.name, self.route, entry["key"], entry["generation"]),
        )
        need(self.i.rowcount == 1, "ack_drift")
        self.i.execute(
            """UPDATE sync_delivery.destination_anchor SET operation_id=%s,commit_order=%s
           WHERE destination=%s AND interface_name=%s AND commit_order<%s""",
            (op, order, self.dst, self.name, order),
        )


def plan_for(settings, name, category, start, end, keys=None, limit=100, batch=10):
    need(
        category in ("field", "row")
        and date.fromisoformat(start) <= date.fromisoformat(end)
        and all(d == date.fromisoformat(d).isoformat() for d in (start, end))
        and 0 < batch <= limit <= 5000,
        "scope",
    )
    scope = dict(name=name, category=category, start=start, end=end, limit=limit, batch=batch)
    with session(settings, name) as (i, c):
        ctx = Context(i, c, name)
        if keys is None:
            i.execute(
                "SELECT DISTINCT source_key_hash FROM sync_delivery.membership WHERE interface_name=%s AND source_date BETWEEN %s AND %s ORDER BY 1 LIMIT %s",
                (name, start, end, limit + 1),
            )
            keys = [k for (k,) in i.fetchall()]
        need(len(keys) <= limit, "limit_exceeded")
        entries = []
        keys = valid_keys(keys)
        ctx.preload(keys)
        for k in keys:
            try:
                e = ctx.examine(k, scope)[0]
                if e["pending"] and e["status"] != "insert":
                    need(e["pending"] == [e["generation"]] * 2, "outstanding_delivery")
            except Block as exc:
                e = {"key": k, "status": "review", "reason": str(exc)}
            entries.append(e)
        return dict(
            format="history-v3",
            id=str(uuid4()),
            scope=scope,
            contract=ctx.contract,
            protected=ctx.unchanged(entries),
            entries=entries,
        )


def selected(plan):
    return [e for e in plan["entries"] if e["status"] in ("fill", "insert")]


def authorize(plan, approval):
    need(
        isinstance(approval, dict)
        and set(approval) == {"ref", "sha256", "count", "category"}
        and approval["sha256"] == digest(plan)
        and approval["count"] == len(selected(plan))
        and approval["category"] == plan["scope"]["category"]
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,95}", approval["ref"]),
        "approval",
    )
    return approval["ref"]


def run(settings, plan, mode, approval=None, fault=lambda stage: None):
    need(mode in MODES[2:] and plan["format"] == "history-v3", "mode")
    write = mode in ("apply", "resume")
    ref = authorize(plan, approval) if write else None
    scope = plan["scope"]
    items = plan["entries"]
    need(
        [e["key"] for e in items] == valid_keys([e["key"] for e in items])
        and 0 < scope["batch"] <= scope["limit"] <= 5000
        and len(items) <= scope["limit"],
        "manifest",
    )
    actions = selected(plan)
    need(len({e["target"] for e in actions}) == len(actions), "target_collision")
    need(not write or actions, "no_actions")
    need(
        scope["category"] in ("field", "row")
        and all(
            e["status"] == ("fill" if scope["category"] == "field" else "insert") for e in actions
        ),
        "category",
    )
    need(
        set(entry["status"] for entry in items)
        <= {"fill", "insert", "review", "equal", "no_source_value", "already_present"},
        "manifest_status",
    )
    results = []
    # 每批重算，CDM 先提交。续跑只在审计与目标后像完全一致时确认待办。
    plan_sha = digest(plan)
    size = scope["batch"]
    for offset in range(0, max(len(actions), 1), size):
        try:
            position = offset + 1
            with session(settings, scope["name"], write) as (i, c):
                ctx = Context(i, c, scope["name"])
                need(ctx.contract == plan["contract"], "contract_drift")
                need(ctx.unchanged(items) == plan["protected"], "protected_drift")
                chunk = actions[offset : offset + size]
                ctx.preload([e["key"] for e in chunk])
                done = []
                for item in actions[offset : offset + size]:
                    position = offset + len(done) + 1
                    status = ctx.action(plan, item, ref, mode, plan_sha)
                    done.append(dict(position=offset + len(done) + 1, status=status))
                    if mode == "rollback-plan":
                        done[-1].update(
                            action="review_insert_dependency"
                            if item["status"] == "insert"
                            else "restore_null_only_if_unchanged",
                            columns=item["columns"],
                            before=item["before"],
                        )
                if write:
                    need(ctx.unchanged(items) == plan["protected"], "protected_drift")
                    fault("before_cdm")
                    c.connection.commit()
                    fault("after_cdm")
                    i.connection.commit()
                results.extend(done)
        except (Block, psycopg2.Error, IngestError) as exc:
            reason = str(exc) if isinstance(exc, Block) else "database_or_contract"
            if isinstance(exc, psycopg2.Error) and exc.pgcode == "55P03":
                reason = "lock_busy"
            results.append(
                dict(
                    position=position,
                    status="blocked_batch",
                    reason=reason,
                )
            )
            break
    blocked = any(x["status"] == "blocked_batch" for x in results)
    review = sum(e["status"] == "review" for e in items)
    skipped = len(items) - len(actions) - review
    return dict(
        id=plan["id"],
        sha256=digest(plan),
        mode=mode,
        candidates=len(actions),
        reviewed=review,
        skipped=skipped,
        results=results,
        status="blocked" if blocked else "partial" if review or skipped else "ok",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", default="inspect", choices=MODES)
    for name in ("ingest", "cdm", "user"):
        parser.add_argument("--" + name, required=True)
    for name in ("passfile", "keys", "approval", "plan", "report"):
        parser.add_argument("--" + name, type=Path, required=name in ("passfile", "report"))
    parser.add_argument("--interface")
    parser.add_argument("--category", choices=("row", "field"))
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--sha256")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--batch", type=int)
    a = parser.parse_args()
    protected(a.passfile)
    settings = [
        PassfilePostgresSettings("127.0.0.1", 62996, db, a.user, a.passfile)
        for db in (a.ingest, a.cdm)
    ]
    need(not a.report.exists() and a.report.parent.is_dir(), "report_path")
    if a.mode in MODES[:2]:
        need(a.interface and a.start and a.end and a.category and not a.approval, "scope")
        plan = plan_for(
            settings,
            a.interface,
            a.category,
            a.start,
            a.end,
            json.loads(protected(a.keys)) if a.keys else None,
            100 if a.limit is None else a.limit,
            10 if a.batch is None else a.batch,
        )
        if a.mode == "plan":
            need(a.plan, "plan_path")
            save(a.plan, canonical_json(plan).encode())
        report = dict(
            mode=a.mode,
            sha256=digest(plan),
            status="partial" if len(selected(plan)) != len(plan["entries"]) else "ok",
            candidates=len(selected(plan)),
            rows=[
                {k: v for k, v in e.items() if k in ("status", "reason", "reasons", "columns")}
                for e in plan["entries"]
            ],
        )
    else:
        need(a.plan and not any((a.interface, a.start, a.end, a.category, a.keys)), "plan_only")
        need(a.limit is None and a.batch is None, "frozen_limits")
        data = protected(a.plan)
        plan = json.loads(data)
        need(digest(plan) == a.sha256 == hashlib.sha256(data).hexdigest(), "manifest_digest")
        report = run(
            settings, plan, a.mode, json.loads(protected(a.approval)) if a.approval else None
        )
    save(a.report, canonical_json(report).encode())
    print(json.dumps({k: v for k, v in report.items() if k not in ("rows", "results")}))
    return 0 if report.get("status", "ok") == "ok" else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "reason": str(e) if isinstance(e, Block) else type(e).__name__,
                }
            )
        )
        sys.exit(1)
