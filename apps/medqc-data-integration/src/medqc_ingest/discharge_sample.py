"""按旧任务与完整出院证据摘要，为院内隔离回放导出四类原始合同列。"""

import argparse
import hashlib
import json
import os
import re
from contextlib import closing
from datetime import date
from pathlib import Path
from uuid import UUID

import psycopg2
from psycopg2 import sql

from medqc_ingest.clinical_daily import KEYS, require
from medqc_ingest.clinical_primary import KINDS
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.postgres import PostgresJobRepository
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.discharge_roster_check import inspect_scope
from medqc_ingest.domain import IngestError, canonical_json


def _private_file(path, mode):
    return open(path, mode, opener=lambda name, flags: os.open(name, flags, 0o600))


def _restore_script(tables, *, schema=()):
    lines = [
        r"\set ON_ERROR_STOP on",
        "BEGIN;",
        "SELECT current_database() ~ '^medqc_sync_control_acceptance_20991101[0-9]{6}$' "
        "AND :'HOST' = '127.0.0.1' AND :'PORT'::int BETWEEN 1025 AND 65535 "
        "AND :'PORT'::int <> 5432 AS isolated_target \\gset",
        r"\if :isolated_target",
        "SET LOCAL TIME ZONE 'UTC';",
        *schema,
    ]
    for kind, item in tables.items():
        fields = [item["schema"], kind, *item["columns"]]
        require(all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", f) for f in fields), "sample_column")
        columns = ",".join(f'"{c}"' for c in item["columns"])
        lines.append(
            rf"""\copy "{item["schema"]}"."{kind}" ({columns}) FROM '{kind}.csv' """
            "WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')"
        )
    lines.extend([r"\else", r"\echo wrong_isolation_endpoint", "SELECT 1/0;", r"\endif", "COMMIT;"])
    return "\n".join(lines) + "\n"


def _source_schema(contracts):
    statements = [
        "CREATE SCHEMA cache;",
        "CREATE TABLE cache.clinical_patient_visit_cache_data "
        "(institute_id text NOT NULL, patient_id text NOT NULL, visit_id text NOT NULL);",
    ]
    for kind in KINDS:
        contract = contracts[kind]
        metadata = json.loads(contract.metadata_json)
        fields = []
        for column in metadata["columns"]:
            name, data_type = column["name"], column["formatted_type"]
            require(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name), "sample_column")
            require(
                re.fullmatch(
                    r"text|bigint|bit\(1\)|character varying\([0-9]+\)|timestamp with time zone",
                    data_type,
                ),
                "sample_column_type",
            )
            fields.append(f'"{name}" {data_type}' + ("" if column["nullable"] else " NOT NULL"))
        keys = ",".join(f'"{key}"' for key in contract.native_primary_key)
        statements.append(f"CREATE TABLE public.{kind} ({','.join(fields)}, PRIMARY KEY ({keys}));")
    return statements


def export_scope(binding, natives, folder):
    """四类源行和索引共享同一只读快照。完整 manifest 最后生成。"""
    folder.mkdir(mode=0o700, exist_ok=False)
    metadata = {}
    with closing(
        psycopg2.connect(
            **binding.source.connection_kwargs(), options="-c default_transaction_read_only=on"
        )
    ) as conn:
        conn.set_client_encoding("UTF8")
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with conn.cursor() as q:
            q.execute("SET LOCAL TIME ZONE 'UTC'")
            q.execute("SET LOCAL statement_timeout='30s'")
            q.execute("SELECT current_database(),current_setting('transaction_read_only'),now()")
            db, mode, timestamp = q.fetchone()
            require(db == binding.source.database and mode == "on", "sample_source_scope")
            for kind in ("clinical_patient_visit_cache_data", *KINDS):
                index = kind == "clinical_patient_visit_cache_data"
                if index:
                    columns, keys, schema = KEYS[:3], KEYS[:3], "cache"
                else:
                    contract = binding.contracts[kind]
                    contract.validate_native_metadata(conn)
                    columns, schema = contract.columns, contract.schema
                    require(schema == "public" and contract.table == kind, "sample_contract")
                    keys = tuple(dict(contract.mappings)[k] for k in KEYS)
                ids = sql.Identifier
                select = sql.SQL(
                    "SELECT {cols} FROM {table} s JOIN unnest(%s::text[],%s::text[],%s::text[]) "
                    "AS k(i,p,v) ON ({case})=(k.i,k.p,k.v) ORDER BY {order}"
                ).format(
                    cols=sql.SQL(",").join(ids("s", c) for c in columns),
                    table=ids(schema, kind),
                    case=sql.SQL(",").join(ids("s", c) for c in keys[:3]),
                    order=sql.SQL(",").join(ids("s", c) for c in keys),
                )
                params = tuple(map(list, zip(*natives, strict=True)))
                if index:
                    q.execute(select, params)
                    require(set(q.fetchall()) == set(natives), "sample_binding_changed")
                statement = q.mogrify(select, params).decode("utf-8")
                with _private_file(folder / (kind + ".csv"), "xb") as out:
                    q.copy_expert(f"COPY ({statement}) TO STDOUT WITH (FORMAT CSV, HEADER)", out)
                q.execute(sql.SQL("SELECT count(*) FROM ({}) v").format(select), params)
                count = q.fetchone()[0]
                with (folder / (kind + ".csv")).open("rb") as source:
                    checksum = hashlib.sha256()
                    for chunk in iter(lambda: source.read(65536), b""):
                        checksum.update(chunk)
                metadata[kind] = {
                    "schema": schema,
                    "columns": list(columns),
                    "rows": count,
                    "sha256": checksum.hexdigest(),
                }
    return {"sample_time_utc": timestamp.isoformat(), "tables": metadata}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-config", type=Path, required=True)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--prior-four-job", type=UUID, required=True)
    parser.add_argument("--expect-anchor-sha256", required=True)
    parser.add_argument("--expect-cases", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        runtime = ControlRuntime.load(args.worker_config, role="worker")
        settings = runtime.load_bindings()
        binding = settings["clinical_primary_pilot"]
        job = PostgresJobRepository(runtime.postgres).get_job(str(args.prior_four_job))
        proof, bound = inspect_scope(job, args.day, binding, settings["daily_dual"].visit_index)
        require(
            proof["anchor_sha256"] == args.expect_anchor_sha256
            and 0 < len(bound) == args.expect_cases == proof["discharge_only"],
            "sample_scope_changed",
        )
        result = export_scope(binding, tuple(bound.values()), args.output)
        result.update(
            day=args.day.isoformat(),
            prior_job=str(args.prior_four_job),
            anchor_sha256=proof["anchor_sha256"],
            cases=len(bound),
        )
        with _private_file(args.output / "load-clinical.psql", "xb") as target:
            script = _restore_script(result["tables"], schema=_source_schema(binding.contracts))
            target.write(script.encode("utf-8"))
        with _private_file(args.output / "manifest.json", "xb") as target:
            target.write((json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        checks = {kind + ".csv": info["sha256"] for kind, info in result["tables"].items()}
        for name in ("manifest.json", "load-clinical.psql"):
            checks[name] = hashlib.sha256((args.output / name).read_bytes()).hexdigest()
        with _private_file(args.output / "CHECKSUMS.txt", "xb") as target:
            target.write("".join(f"{v}  {k}\n" for k, v in sorted(checks.items())).encode())
    except (ControlError, IngestError) as error:
        print(canonical_json({"error": error.location}))
        return 1
    except (psycopg2.Error, OSError) as error:
        print(
            canonical_json({"error": type(error).__name__, "code": getattr(error, "pgcode", None)})
        )
        return 1
    print(
        canonical_json(
            {
                "cases": len(bound),
                "counts": {kind: result["tables"][kind]["rows"] for kind in KINDS},
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
