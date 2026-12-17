"""仅为合成库回归提供按测试夹具导出的校验函数。"""

import json
import os
import subprocess
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

import psycopg2

from medqc_ingest.control.cache_day_proof import valid_cache_dependency
from medqc_ingest.control.profiles import FOUR_DOCUMENT_SCHEDULE_INTERFACES

DAY = JOB = None
BATCHES = {}
SCHEMAS = {
    "control": ("sync_control",),
    "ingest": ("sync_ops", "sync_delivery", "cache_raw"),
    "cdm": ("cdm", "sync_delivery", "sync_material"),
}


def readonly(settings):
    connection = psycopg2.connect(**settings, options="-c default_transaction_read_only=on")
    connection.set_session(isolation_level="REPEATABLE READ", readonly=True)
    return closing(connection)


def evidence(q):
    q.execute("SELECT status, record_json FROM sync_control.job WHERE job_id=%s", (JOB,))
    row = q.fetchone()
    if not row or row[0] != "succeeded" or row[1].get("source") != "schedule":
        raise ValueError("prior_job_missing")
    req = row[1]["request"]
    plan = req["daily_dual_evidence"]
    data = plan["dependencies"]
    if (
        (req.get("start_date"), req.get("end_date")) != (DAY, DAY)
        or not plan.get("four_documents")
        or "roster_mode" in plan
        or data.keys() != FOUR_DOCUMENT_SCHEDULE_INTERFACES
        or data.keys() != BATCHES.keys()
    ):
        raise ValueError("prior_job_scope")
    for name, proof in data.items():
        batch, n = BATCHES[name]
        if not valid_cache_dependency(proof) or (
            proof["batch"],
            proof["selected"],
            proof["written"],
        ) != (batch, n, n):
            raise ValueError("dependency_drift_" + name)
    return data


def copy_rows(source, target, table, select, params, expected=None):
    source.execute(select + " LIMIT 0", params)
    names = [field.name for field in source.description]
    columns = ",".join(psycopg2.extensions.quote_ident(n, target) for n in names)
    statement = source.mogrify(select, params).decode("utf-8")
    with TemporaryFile(mode="w+b") as buffer:
        source.copy_expert(f"COPY ({statement}) TO STDOUT (FORMAT CSV)", buffer)
        count = source.rowcount
        if expected is not None and expected != count:
            raise ValueError(f"rows_{table}_expected_{expected}_got_{count}")
        buffer.seek(0)
        target.copy_expert(f"COPY {table} ({columns}) FROM STDIN (FORMAT CSV)", buffer)
        if target.rowcount != count:
            raise ValueError("copy_readback_" + table)
    return count


def restore_control(q, t, proofs):
    q.execute(
        """
        SELECT p.job_id::text, e.unit_id::text, p.unit_id::text
        FROM sync_control.job_unit p
        JOIN sync_control.job j ON j.job_id=p.job_id AND j.status='succeeded'
        JOIN sync_control.job_unit e ON e.job_id=p.job_id
          AND e.record_json->>'phase'='extract' AND e.status='succeeded'
          AND e.record_json->>'interface_name'=p.record_json->>'interface_name'
          AND e.record_json->>'source_date'=p.record_json->>'source_date'
        JOIN jsonb_each(%s::jsonb) d ON d.key=p.record_json->>'interface_name'
           AND p.unit_id::text=d.value->>'operation'
        WHERE p.record_json->>'source_date'=%s AND p.record_json->>'phase'='publish'
          AND j.record_json->'request'->>'plan_version'='2'
          AND j.record_json->'request'->>'mode'='replay'
          AND NOT (j.record_json->'request' ? 'cohort_id')
          AND p.status='succeeded'
          AND e.record_json->'result'->>'batch_id'=d.value->>'batch'
          AND p.record_json->'result'->>'selected'=d.value->>'selected'
          AND p.record_json->'result'->>'written'=d.value->>'written'
        """,
        (json.dumps(proofs), DAY),
    )
    rows = q.fetchall()
    if len(rows) != 6 or len({row[2] for row in rows}) != 6:
        raise ValueError("control_publish_extract_pair")
    jobs = [JOB, *sorted({row[0] for row in rows})]
    units = [unit for _, extract, publish in rows for unit in (extract, publish)]
    copy_rows(
        q,
        t,
        "sync_control.job",
        """
        SELECT * FROM sync_control.job WHERE job_id=ANY(%s::uuid[])
    """,
        (jobs,),
        len(jobs),
    )
    count = copy_rows(
        q,
        t,
        "sync_control.job_unit",
        """
        SELECT * FROM sync_control.job_unit
        WHERE (job_id=%s AND status='succeeded') OR unit_id=ANY(%s::uuid[])
    """,
        (JOB, units),
        13,
    )
    return {"jobs": len(jobs), "units": count}


def restore_ingest(q, t, proofs):
    names = sorted(proofs)
    batches = [proofs[n]["batch"] for n in names]
    count_rows = sum(BATCHES[n][1] for n in names)
    q.execute(
        """
        SELECT interface_name,batch_id,rows_fetched,rows_inserted+rows_updated+rows_unchanged
        FROM sync_ops.sync_batch
        WHERE batch_id=ANY(%s) AND status='succeeded'
          AND window_start AT TIME ZONE 'Asia/Shanghai'=%s::date
          AND window_end AT TIME ZONE 'Asia/Shanghai'=(%s::date+1)
    """,
        (batches, DAY, DAY),
    )
    if {n: (b, f, c) for n, b, f, c in q.fetchall()} != {
        n: (BATCHES[n][0], BATCHES[n][1], BATCHES[n][1]) for n in names
    }:
        raise ValueError("ingest_batch_evidence")
    copy_rows(
        q,
        t,
        "sync_ops.source_interface",
        """
        SELECT * FROM sync_ops.source_interface WHERE interface_name=ANY(%s)
    """,
        (names,),
        6,
    )
    copy_rows(
        q,
        t,
        "sync_ops.sync_batch",
        "SELECT * FROM sync_ops.sync_batch WHERE batch_id=ANY(%s)",
        (batches,),
        6,
    )
    copy_rows(q, t, "sync_delivery.identity", "SELECT * FROM sync_delivery.identity", (), 1)
    copy_rows(
        q,
        t,
        "sync_delivery.revision",
        """
        SELECT r.* FROM sync_delivery.revision r WHERE EXISTS (
          SELECT 1 FROM sync_delivery.membership m
          WHERE (m.interface_name,m.source_key_hash,m.generation)=
                (r.interface_name,r.source_key_hash,r.generation)
          AND m.source_date=%s AND m.batch_id=ANY(%s)
        )
    """,
        (DAY, batches),
    )
    copy_rows(
        q,
        t,
        "sync_delivery.membership",
        """
        SELECT * FROM sync_delivery.membership WHERE source_date=%s AND batch_id=ANY(%s)
    """,
        (DAY, batches),
        count_rows,
    )
    t.execute("""
        SELECT interface_name,batch_id,count(*) FROM sync_delivery.membership
        GROUP BY interface_name,batch_id
    """)
    actual = {n: (batch, count) for n, batch, count in t.fetchall()}
    if actual != {name: item for name, item in BATCHES.items() if item[1] > 0}:
        raise ValueError("ingest_membership_readback")
    for table, column in (
        ("sync_ops.sync_batch", "batch_id"),
        ("sync_delivery.revision", "generation"),
    ):
        t.execute(
            f"SELECT setval(pg_get_serial_sequence(%s,%s),max({column})) FROM {table}",
            (table, column),
        )
    return {"batches": 6, "members": count_rows}


def restore_cdm(q, t, proofs):
    names = sorted(proofs)
    operations = [proofs[name]["operation"] for name in names]
    count_rows = sum(BATCHES[name][1] for name in names)
    q.execute(
        """
        SELECT interface_name, operation_id::text, selected, written
        FROM sync_delivery.operation WHERE operation_id=ANY(%s::uuid[])
    """,
        (operations,),
    )
    if {n: (op, s, w) for n, op, s, w in q.fetchall()} != {
        n: (p["operation"], p["selected"], p["written"]) for n, p in proofs.items()
    }:
        raise ValueError("cdm_operation_evidence")
    copy_rows(q, t, "sync_delivery.identity", "SELECT * FROM sync_delivery.identity", (), 1)
    copy_rows(
        q,
        t,
        "sync_delivery.contract",
        """
        SELECT * FROM sync_delivery.contract WHERE interface_name=ANY(%s) AND NOT bootstrap_required
    """,
        (names,),
        6,
    )
    for table in ("operation", "operation_item"):
        copy_rows(
            q,
            t,
            "sync_delivery." + table,
            f"""
            SELECT * FROM sync_delivery.{table} WHERE operation_id=ANY(%s::uuid[])
        """,
            (operations,),
            6 if table == "operation" else count_rows,
        )
    copy_rows(
        q,
        t,
        "sync_delivery.receipt",
        """
        SELECT r.* FROM sync_delivery.receipt r
        JOIN sync_delivery.contract c USING(interface_name,source_epoch,mapping_hash,activation)
        WHERE EXISTS (
          SELECT 1 FROM sync_delivery.operation o JOIN sync_delivery.operation_item i
          USING(operation_id)
          WHERE o.operation_id=ANY(%s::uuid[]) AND o.interface_name=r.interface_name
            AND i.source_key_hash=r.source_key_hash AND i.generation=r.generation
        )
    """,
        (operations,),
        count_rows,
    )
    t.execute("""
        SELECT setval(pg_get_serial_sequence('sync_delivery.operation','commit_order'),
                      max(commit_order)) FROM sync_delivery.operation
    """)
    return {"operations": 6, "items": count_rows, "receipts": count_rows}


def export_schema(source, target, role, folder):
    with TemporaryDirectory(dir=folder) as path:
        archive = str(Path(path) / "schema.dump")
        env = os.environ.copy()
        for settings, command in (
            (
                source,
                [
                    "pg_dump",
                    "--schema-only",
                    "--format=custom",
                    "--file",
                    archive,
                    *(f"--schema={schema}" for schema in SCHEMAS[role]),
                ],
            ),
            (
                target,
                [
                    "pg_restore",
                    "--no-owner",
                    "--no-privileges",
                    "--single-transaction",
                    "--exit-on-error",
                ],
            ),
        ):
            conn = psycopg2.extensions.make_dsn(**settings)
            env["PGOPTIONS"] = "-c default_transaction_read_only=" + (
                "on" if settings is source else "off"
            )
            archive_args = [archive] if settings is target else []
            subprocess.run(
                [*command, "--no-password", "--dbname", conn, *archive_args],
                env=env,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
