"""RX01b 停机升级。仅提供显式事务步骤，命令行不接受连接串、不自动执行写入。"""

import argparse
import json
from dataclasses import replace
from pathlib import Path

from medqc_ingest.control.accepted import (
    DISCHARGE_TIME_REVISION,
    PROFILE,
    SAFECHECK_REVISION,
    UNIFIED_REVISION,
    AcceptedManualCatalog,
)
from medqc_ingest.delivery import contract_identity
from medqc_ingest.domain import canonical_json, sha256_hex
from medqc_ingest.repositories.postgres import PostgresCdmRepository

ROOT = Path(__file__).resolve().parents[1]
DELIVERY = "discharge-time-v1:delivery-1"
CHANGED = ("web.anesthesia_record", "web.exam_item_report", "web.labtest_master")
DDL = (
    "control_migrations/002_execution_identity_retry.sql",
    "control_migrations/003_daily_followup_lookup.sql",
    "candidate_setup/sf03-exam.sql",
    "candidate_setup/sf03-lab.sql",
    "candidate_setup/anesthesia-method.sql",
)
COLUMNS = (
    ("sync_control.job", "binding_identity", "character varying(67)"),
    ("sync_control.job", "next_retry_at", "timestamp with time zone"),
    ("cdm.exam_item_report", "order_id", "text"),
    ("cdm.labtest_master", "sample_datetime", "timestamp without time zone"),
    ("cdm.labtest_master", "received_datetime", "timestamp without time zone"),
    ("cdm.anesthesia_record", "anesthesia_method", "text"),
)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def specs(revision):
    return AcceptedManualCatalog(projection_revision=revision).get(PROFILE).specs


def schema_state(control, cdm):
    """以完整定义判定，单个对象错误优先于缺失。"""
    found = []
    for table, col, kind in COLUMNS:
        q = control if table.startswith("sync_control.") else cdm
        q.execute("SELECT relkind FROM pg_class WHERE oid=to_regclass(%s)", (table,))
        if q.fetchone() != ("r",):
            return "conflict"
        q.execute(
            """SELECT format_type(atttypid,atttypmod),attnotnull,atthasdef,
                     attgenerated,attidentity FROM pg_attribute
                     WHERE attrelid=%s::regclass AND attname=%s AND NOT attisdropped""",
            (table, col),
        )
        row = q.fetchone()
        if row and row != (kind, False, False, "", ""):
            return "conflict"
        found.append(bool(row))
    for name, expected in DEFINITIONS.items():
        if name.startswith("job_") and name != "job_retry_due":
            control.execute(
                """SELECT pg_get_constraintdef(oid),convalidated AND NOT connoinherit
                  FROM pg_constraint WHERE conrelid='sync_control.job'::regclass AND conname=%s""",
                (name,),
            )
        else:
            control.execute(
                """SELECT pg_get_indexdef(c.oid),i.indisvalid AND i.indisready
                  FROM pg_class c LEFT JOIN pg_index i ON i.indexrelid=c.oid
                  WHERE c.oid=to_regclass(%s)""",
                ("sync_control." + name,),
            )
        row = control.fetchone()
        if row and row != (expected, True):
            return "conflict"
        if name == "unit_retry_candidates":
            if not row:
                return "conflict"
        else:
            found.append(bool(row))
    return "present" if all(found) else "partial" if any(found) else "absent"


def migrate(control, cdm):
    for q in (control, cdm):
        q.execute("SET LOCAL lock_timeout='3s'")
        q.execute("SET LOCAL search_path=pg_catalog")
        q.execute("SELECT current_user,current_setting('server_version_num')::int/10000")
        require(q.fetchone() == ("medqc_owner", 16), "owner_or_version")
    control.execute("LOCK TABLE sync_control.job,sync_control.job_unit IN SHARE ROW EXCLUSIVE MODE")
    control.execute(
        "SELECT count(*) FROM sync_control.job WHERE status IN "
        "('running','queued','recovery_required')"
    )
    require(control.fetchone() == (0,), "jobs_not_drained")
    state = schema_state(control, cdm)
    if state == "present":
        return False
    require(state == "absent", state)
    for path in DDL:
        sql = (ROOT / path).read_text(encoding="utf8")
        if path == DDL[1]:
            control.execute(sql)
            continue
        require(sql.count("BEGIN;") == sql.count("COMMIT;") == 1, "ddl_boundary")
        q = control if path.startswith("control_") else cdm
        q.execute(sql.split("BEGIN;", 1)[1].split("COMMIT;", 1)[0])
    require(schema_state(control, cdm) == "present", "ddl_verify")
    return True


def queue(mapping, activation):
    return sha256_hex(canonical_json([mapping, activation]))


def transition(ingest, cdm, *, apply=False, safecheck=False):
    """两个外层事务由维护窗口调用方管理。先全量核验，后创建空增量路由。"""
    if apply:
        for q in (ingest, cdm):
            q.execute("SET LOCAL lock_timeout='3s'")
            q.execute("SELECT current_user")
            require(q.fetchone() == ("medqc_owner",), "role")
        ingest.execute(
            "LOCK TABLE cache_raw.source_record,sync_delivery.route,"
            "sync_delivery.pending IN SHARE ROW EXCLUSIVE MODE"
        )
        cdm.execute(
            "LOCK TABLE sync_delivery.contract,sync_delivery.receipt IN SHARE ROW EXCLUSIVE MODE"
        )
    ingest.execute("SELECT epoch::text FROM sync_delivery.identity")
    (source,) = ingest.fetchone()
    cdm.execute("SELECT epoch::text FROM sync_delivery.identity")
    (dest,) = cdm.fetchone()
    if safecheck:
        old, new = specs(UNIFIED_REVISION), specs(SAFECHECK_REVISION)
        changed = ("web.surgery_safecheck_record",)
    else:
        old, new = specs(DISCHARGE_TIME_REVISION), specs(UNIFIED_REVISION)
        changed = CHANGED
    require(old.keys() == new.keys() and len(old) == 40, "catalog")
    from medqc_ingest.record_lifecycle import record_contracts

    clinical = [meta.spec.name for meta in record_contracts().values()]
    require(len(set(clinical)) == 4, "clinical_catalog")
    cdm.execute(
        "SELECT count(*) FROM sync_delivery.contract WHERE interface_name=ANY(%s) "
        "AND source_epoch=%s AND activation>0 AND NOT bootstrap_required",
        (clinical, source),
    )
    require(cdm.fetchone() == (4,), "clinical_activation")
    repo = PostgresCdmRepository(None)
    repo._connection = cdm.connection
    plan = []
    for name in sorted(old):

        def effective(spec):
            return replace(spec, publish=repo.prepare_target_contract(spec.publish))

        left, right = effective(old[name]), effective(new[name])
        a, b = [contract_identity(s, DELIVERY) for s in (left, right)]
        require((a != b) == (name in changed), "scope")
        cdm.execute(
            "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required "
            "FROM sync_delivery.contract WHERE interface_name=%s",
            (name,),
        )
        row = cdm.fetchone()
        require(row and row[0] == source and not row[3], "epoch_or_bootstrap")
        if name not in changed:
            require(row[1] == a, "unchanged_mapping")
            continue
        require(row[1] in (a, b), "mapping_drift")
        active = row[1] == b
        activation = row[2] - int(active)
        require(activation >= 1, "activation")
        prev, nxt = queue(a, activation), queue(b, activation + 1)
        ingest.execute(
            "SELECT mapping_hash FROM sync_delivery.route WHERE destination=%s "
            "AND interface_name=%s AND active",
            (dest, name),
        )
        require(ingest.fetchall() == [(nxt if active else prev,)], "route_drift")
        cdm.execute(
            """SELECT count(*) FROM sync_delivery.receipt WHERE interface_name=%s AND
                    (source_epoch<>%s OR NOT ((mapping_hash=%s AND activation=%s) OR
                    (%s AND mapping_hash=%s AND activation=%s)))""",
            (name, source, a, activation, active, b, activation + 1),
        )
        require(cdm.fetchone() == (0,), "receipt_drift")
        ingest.execute(
            "SELECT source_fields FROM sync_delivery.key_contract "
            "WHERE interface_name=%s AND mapping_hash=%s",
            (name, nxt if active else prev),
        )
        key = ingest.fetchone()
        require(key and tuple(key[0]) == right.publish.source_key_fields, "key_drift")
        if not active:
            ingest.execute(
                """SELECT 1 FROM sync_delivery.pending WHERE destination=%s
                       AND interface_name=%s AND (mapping_hash=%s OR
                       (mapping_hash=%s AND desired<>acknowledged)) LIMIT 1""",
                (dest, name, nxt, prev),
            )
            require(not ingest.fetchone(), "pending")
        plan.append((name, a, b, activation, prev, nxt, active))
    require(len({r[-1] for r in plan}) == 1, "partial_activation")
    if apply and not plan[0][-1]:
        for name, a, b, activation, prev, nxt, _ in plan:
            ingest.execute(
                "UPDATE sync_delivery.route SET active=false WHERE destination=%s "
                "AND interface_name=%s AND mapping_hash=%s AND active",
                (dest, name, prev),
            )
            require(ingest.rowcount == 1, "route_race")
            ingest.execute(
                "INSERT INTO sync_delivery.route VALUES(%s,%s,%s,true)", (dest, name, nxt)
            )
            ingest.execute(
                "INSERT INTO sync_delivery.key_contract SELECT interface_name,%s,"
                "source_fields FROM sync_delivery.key_contract WHERE interface_name=%s "
                "AND mapping_hash=%s",
                (nxt, name, prev),
            )
            require(ingest.rowcount == 1, "key_contract")
            ingest.execute(
                "INSERT INTO sync_delivery.key_owner SELECT interface_name,%s,"
                "source_key_hash,key_hash FROM sync_delivery.key_owner "
                "WHERE interface_name=%s AND mapping_hash=%s",
                (nxt, name, prev),
            )
            cdm.execute(
                "UPDATE sync_delivery.contract SET activation=activation+1,mapping_hash=%s "
                "WHERE interface_name=%s AND mapping_hash=%s AND activation=%s "
                "AND source_epoch=%s AND NOT bootstrap_required",
                (b, name, a, activation, source),
            )
            require(cdm.rowcount == 1, "activation_race")
    return plan


DEFINITIONS = {
    "job_binding_identity_format": "CHECK (((binding_identity IS NULL) OR ((binding_identity)::text ~ '^v1:[0-9a-f]{64}$'::text)))",
    "job_retry_only_failed": "CHECK (((next_retry_at IS NULL) OR (status = 'failed'::text)))",
    "job_retry_due": "CREATE INDEX job_retry_due ON sync_control.job USING btree (next_retry_at, created_at, job_id) WHERE ((status = 'failed'::text) AND (next_retry_at IS NOT NULL))",
    "unit_retry_candidates": "CREATE INDEX unit_retry_candidates ON sync_control.job_unit USING btree (job_id) WHERE ((status = 'failed'::text) AND (((record_json -> 'result'::text) ->> 'retry_policy'::text) = 'bounded'::text))",
    "daily_followup_publish_lookup": "CREATE INDEX daily_followup_publish_lookup ON sync_control.job_unit USING btree (((record_json ->> 'source_date'::text)), ((record_json ->> 'interface_name'::text)), job_id) WHERE (((record_json ->> 'phase'::text) = 'publish'::text) AND ((record_json ->> 'interface_name'::text) = ANY (ARRAY['web.mr'::text, 'web.daily_course_record'::text])))",
}


def identity_snapshot(control, ingest, cdm, expected=None):
    """按正式投递算法验证现有绑定。不创建绑定，不修改 epoch。"""
    result = {}
    for name, cur in (("control", control), ("ingest", ingest), ("cdm", cdm)):
        cur.execute(
            "SELECT current_database(),oid::bigint FROM pg_database "
            "WHERE datname=current_database()"
        )
        database, oid = cur.fetchone()
        item = result[name] = {"database": database, "oid": oid}
        if name != "control":
            cur.execute("SELECT epoch::text FROM sync_delivery.identity")
            rows = cur.fetchall()
            require(len(rows) == 1 and rows[0][0], "database_epoch")
            item["epoch"] = rows[0][0]
    params = cdm.connection.get_dsn_parameters()
    binding = sha256_hex(
        canonical_json([params["host"].lower(), int(params["port"]), database, oid])
    )
    ingest.execute(
        "SELECT binding_hash FROM sync_delivery.destination_binding WHERE destination=%s",
        (result["cdm"]["epoch"],),
    )
    require(ingest.fetchall() == [(binding,)], "destination_binding_mismatch")
    result["destination_binding"] = binding
    digest = sha256_hex(canonical_json(result))
    require(expected is None or expected == digest, "database_identity_changed")
    return {"identity": result, "sha256": digest}


def identity_check(expected):
    from contextlib import ExitStack, closing

    import psycopg2

    with ExitStack() as stack:
        cursors = []
        for name in ("control", "ingest", "cdm"):
            conn = stack.enter_context(
                closing(psycopg2.connect(service="review_" + name, connect_timeout=5))
            )
            conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
            cur = stack.enter_context(conn.cursor())
            cur.execute("SET LOCAL ROLE medqc_owner;SET LOCAL search_path=pg_catalog")
            cur.execute(
                "SELECT current_database(),current_user,current_setting('transaction_read_only')"
            )
            require(
                cur.fetchone() == ("medqc_sync_" + name, "medqc_owner", "on"), "identity_target"
            )
            cursors.append(cur)
        return identity_snapshot(*cursors, expected=expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--identity", action="store_true")
    parser.add_argument("--expect")
    args = parser.parse_args()
    if args.identity or args.expect is not None:
        try:
            print(json.dumps(identity_check(args.expect)))
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": str(exc)
                        if type(exc) is ValueError
                        and str(exc)
                        in {
                            "database_epoch",
                            "destination_binding_mismatch",
                            "database_identity_changed",
                            "identity_target",
                        }
                        else type(exc).__name__,
                    }
                )
            )
            raise SystemExit(1) from None
        raise SystemExit(0)
    print(
        json.dumps(
            {
                "projection_revision": UNIFIED_REVISION,
                "delivery_revision": DELIVERY,
                "changes": CHANGED,
                "migrations": DDL,
                "writes": False,
            }
        )
    )
