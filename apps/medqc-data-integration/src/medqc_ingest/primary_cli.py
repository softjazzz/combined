"""默认禁用的候选校验与只读预检入口；不提供现场写入命令。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from contextlib import closing
from pathlib import Path
from typing import Any

from medqc_ingest.clinical_daily import clinical_source_database, require
from medqc_ingest.clinical_primary import CONTRACT, KINDS, PrimaryContract, PrimaryPolicy
from medqc_ingest.config import _pg_settings
from medqc_ingest.domain import ErrorKind, IngestError, canonical_json
from medqc_ingest.repositories.postgres import _connect, _ident


def load_plan(path: Path, checksum: str) -> tuple[dict[str, PrimaryContract], list[PrimaryPolicy]]:
    content = path.read_bytes()
    require(
        len(content) <= 262144 and hashlib.sha256(content).hexdigest() == checksum,
        "primary_plan_hash",
    )
    data = json.loads(content)
    require(
        data.get("version") == CONTRACT and data.get("enabled") is False,
        "primary_plan_disabled_required",
    )
    require(set(data["contracts"]) == set(KINDS), "primary_contract_set")
    contracts = {}
    for kind, entry in data["contracts"].items():
        if "metadata_json" in entry:
            from medqc_ingest.primary_metadata import MetadataContract

            cls = MetadataContract
            if "lifecycle_mode" in entry:
                from medqc_ingest.record_lifecycle import MODE, RecordLifecycleContract

                require(entry["lifecycle_mode"] == MODE, "clinical_record_lifecycle_mode")
                cls = RecordLifecycleContract
            contracts[kind] = cls(
                tuple(entry["columns"]),
                tuple(tuple(m) for m in entry["mappings"]),
                entry["schema"],
                entry["table"],
                entry["metadata_json"],
                tuple(tuple(v) for v in entry.get("lifecycle_approvals", [])),
            )
        else:
            contracts[kind] = PrimaryContract(
                tuple(entry["columns"]),
                tuple(tuple(m) for m in entry["mappings"]),
                entry["schema"],
                entry["table"],
            )
        require(contracts[kind].table == kind, "primary_contract_kind")
    policies = [PrimaryPolicy.from_dict(p) for p in data["policies"]]
    require(
        1 <= len(policies) <= 20 and len({p.case_id for p in policies}) == len(policies),
        "primary_plan_budget",
    )
    return contracts, policies


def preflight(contracts: dict[str, PrimaryContract]) -> dict[str, Any]:
    """只核对专用身份、固定列权限和源表元数据；不读取正文或病例行。"""
    settings = _pg_settings(os.environ, "CLINICAL")
    clinical_source_database(settings)
    require(
        settings.user not in {"postgres", "medqc_sync", "medqc_owner"},
        "primary_dedicated_source_identity_required",
    )
    result = {}
    with (
        closing(
            _connect(settings, ErrorKind.CONFIGURATION, "primary_preflight", readonly=True)
        ) as c,
        c.cursor() as q,
    ):
        q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        q.execute("SET LOCAL statement_timeout='15s'")
        q.execute("SET LOCAL lock_timeout='3s'")
        q.execute(
            "SELECT "
            "current_database(),current_user,session_user,current_setting('transaction_read_only')"
        )
        database, current, session, readonly = q.fetchone()
        require(
            database == settings.database
            and current == session == settings.user
            and readonly == "on",
            "primary_source_identity",
        )
        q.execute(
            "SELECT "
            "rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls FROM "
            "pg_roles WHERE rolname=current_user"
        )
        require(
            q.fetchone() == (False, False, False, False, False), "primary_source_excess_capability"
        )
        q.execute(
            "SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles"
            " WHERE rolname=current_user) LIMIT 1"
        )
        require(q.fetchone() is None, "primary_source_membership_unconfirmed")
        for kind, contract in contracts.items():
            metadata_check = getattr(contract, "validate_native_metadata", None)
            if metadata_check is not None:
                metadata_check(c)
            q.execute(
                (
                    "SELECT "
                    "c.relkind,pg_has_role(c.relowner,'USAGE'),has_table_privilege(c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')"
                    " FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE "
                    "n.nspname=%s AND c.relname=%s"
                ),
                (contract.schema, contract.table),
            )
            require(q.fetchone() == ("r", False, False), "primary_source_object_or_write_privilege")
            q.execute(
                (
                    "SELECT column_name,data_type FROM information_schema.columns WHERE "
                    "table_schema=%s AND table_name=%s ORDER BY ordinal_position"
                ),
                (contract.schema, contract.table),
            )
            columns = dict(q.fetchall())
            require(set(contract.columns) <= set(columns), "primary_source_columns_missing")
            # 列级INSERT/UPDATE/REFERENCES也不是只读，表级检查不足以替代它。
            for name in columns:
                q.execute(
                    "SELECT has_column_privilege(%s,%s,'INSERT,UPDATE,REFERENCES')",
                    (contract.schema + "." + contract.table, name),
                )
                require(q.fetchone() == (False,), "primary_source_column_write_privilege")
            q.execute(
                "SELECT "
                + ",".join(map(_ident, contract.columns))
                + " FROM "
                + _ident(contract.schema)
                + "."
                + _ident(contract.table)
                + " WHERE false"
            )
            result[kind] = {
                "status": "ZERO_ROW_PROJECTION_PASS",
                "columns": {n: columns[n] for n in contract.columns},
                "contract_hash": contract.digest,
            }
        c.rollback()
    return {
        "status": "SOURCE_READONLY_PREFLIGHT_PASS",
        "tables": result,
        "clinical_rows_read": 0,
        "scope_semantics_approved": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="仅候选校验和只读预检，无部署/抽取/发布动作")
    parser.add_argument("command", choices=("validate-plan", "preflight"))
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args(argv)
    try:
        contracts, policies = load_plan(args.plan, args.sha256)
        result = (
            preflight(contracts)
            if args.command == "preflight"
            else {
                "status": "PRIMARY_PLAN_VALIDATED",
                "contract": CONTRACT,
                "contract_hashes": {k: c.digest for k, c in contracts.items()},
                "case_count": len(policies),
            }
        )
        print(canonical_json({**result, "enabled": False, "production_profile_registered": False}))
        return 0
    except IngestError as error:
        print(canonical_json({"status": "STOPPED", "code": error.kind, "phase": error.location}))
    except Exception as error:
        print(
            canonical_json(
                {"status": "STOPPED", "code": "candidate_error", "exception": type(error).__name__}
            )
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
