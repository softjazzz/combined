"""显式候选元数据迁移工具；不运行业务Alembic，不授予权限，不自动启用接口。"""

from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import closing
from pathlib import Path
from typing import Any

from medqc_ingest.clinical_daily import COLUMNS, independent_database, require
from medqc_ingest.config import PostgresSettings, _pg_settings
from medqc_ingest.domain import ErrorKind, IngestError, canonical_json
from medqc_ingest.repositories.postgres import _connect

PACKAGE = "clinical-daily-r2-v1"
TABLES = {
    "ingest": {
        "sync_ops.clinical_capture": (
            "batch_id",
            "scope_hash",
            "scope_json",
            "column_names",
            "observed",
            "fully_read",
        ),
        "sync_ops.clinical_observation": ("batch_id", "ordinal", "values_json"),
        "sync_ops.clinical_execution": ("execution_id", "scope_hash", "active_batch_id"),
        "sync_ops.clinical_origin": ("interface_name", "endpoint_json"),
    },
    "cdm": {
        "sync_material.clinical_daily_current": COLUMNS,
        "sync_material.document_version": (
            "version_id",
            "record_identity",
            "source_namespace",
            "native_case_hash",
            "material_json",
        ),
        "sync_material.document_head": (
            "record_identity",
            "version_id",
            "source_namespace",
            "native_case_hash",
        ),
        "sync_material.policy_version": ("policy_hash", "case_id", "policy_json"),
        "sync_material.case_policy": ("case_id", "policy_hash"),
        "sync_material.case_binding": ("case_id", "source_namespace", "native_case_hash"),
        "sync_material.pending": ("case_id", "reason", "requested_at"),
        "sync_material.coverage": ("case_id", "source_namespace", "coverage_json"),
        "sync_material.decision": (
            "decision_id",
            "case_id",
            "input_hash",
            "policy_hash",
            "result_json",
        ),
        "sync_material.selection_head": ("case_id", "decision_id"),
    },
}


def _verify(q: Any, role: str) -> None:
    types = {
        "batch_id": "bigint",
        "active_batch_id": "bigint",
        "ordinal": "bigint",
        "observed": "bigint",
        "fully_read": "boolean",
        "execution_id": "uuid",
        "requested_at": "timestamp with time zone",
    }
    for name, expected in TABLES[role].items():
        schema, table = name.split(".")
        q.execute(
            "SELECT column_name,data_type FROM information_schema.columns WHERE table_schema=%s "
            "AND table_name=%s ORDER BY ordinal_position",
            (schema, table),
        )
        actual = q.fetchall()
        require(tuple(r[0] for r in actual) == expected, "clinical_schema_structure_mismatch")
        require(
            all(
                kind
                == (
                    "jsonb"
                    if col.endswith("_json") or col == "column_names"
                    else types.get(col, "text")
                )
                for col, kind in actual
            ),
            "clinical_schema_column_type_mismatch",
        )
        q.execute(
            "SELECT c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=%s AND c.relname=%s",
            (schema, table),
        )
        require(q.fetchone() == ("r",), "clinical_schema_relation_kind_mismatch")
    if role == "ingest":
        q.execute(
            "SELECT is_enabled,publish_target,procedure_name,argument_count,key_fields "
            "FROM sync_ops.source_interface "
            "WHERE interface_name='clinical.public.daily_course_record'"
        )
        require(
            q.fetchone()
            == (
                False,
                "sync_material.clinical_daily_current",
                "clinical.public.daily_course_record",
                1,
                ["institute_id", "patient_id", "visit_id", "document_id"],
            ),
            "clinical_schema_registration_unexpected",
        )
    else:
        q.execute(
            "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='sync_material' "
            "AND t.tgname IN ('material_version_immutable','material_policy_immutable',"
            "'material_decision_immutable') AND t.tgenabled='O'"
        )
        require(q.fetchone() == (3,), "clinical_schema_immutable_guards_missing")


def apply_candidate_schema(settings: PostgresSettings, role: str, root: Path) -> dict[str, Any]:
    require(role in TABLES, "clinical_schema_role")
    independent_database(settings, role)
    file = (
        root
        / "candidate_setup"
        / ("clinical-daily-ingest.sql" if role == "ingest" else "clinical-daily-target.sql")
    )
    content = file.read_bytes()
    checksum = hashlib.sha256(content).hexdigest()
    manifest = json.loads((root / "contracts/clinical-daily-migrations-v1.json").read_text("utf-8"))
    require(manifest.get(file.name) == checksum, "clinical_schema_file_hash")
    marker = (
        "sync_ops.clinical_candidate_schema" if role == "ingest" else "sync_material.schema_version"
    )
    with (
        closing(_connect(settings, ErrorKind.CONFIGURATION, "clinical_schema")) as c,
        c.cursor() as q,
    ):
        q.execute("SELECT current_setting('server_version_num')::int/10000")
        require(q.fetchone() == (16,), "clinical_schema_pg16_required")
        q.execute("SELECT to_regclass(%s)", (marker,))
        if q.fetchone()[0] is not None:
            q.execute("SELECT script_hash FROM " + marker + " WHERE package_id=%s", (PACKAGE,))
            require(q.fetchone() == (checksum,), "clinical_schema_existing_version_mismatch")
            _verify(q, role)
            c.rollback()
            return {"status": "ALREADY_APPLIED_VERIFIED", "role": role, "database_writes": 0}
        for table in TABLES[role]:
            q.execute("SELECT to_regclass(%s)", (table,))
            require(q.fetchone()[0] is None, "clinical_schema_untracked_existing_objects")
        text = content.decode("utf-8").strip()
        require(text.endswith("COMMIT;"), "clinical_schema_transaction_format")
        # 脚本、版本标记和校验同事务提交；中断不会留下“有表但没版本”半步状态。
        q.execute(text[: -len("COMMIT;")])
        q.execute(
            "CREATE TABLE " + marker + " (package_id text PRIMARY KEY,script_hash text NOT NULL)"
        )
        q.execute("INSERT INTO " + marker + " VALUES(%s,%s)", (PACKAGE, checksum))
        _verify(q, role)
        c.commit()
    return {
        "status": "CANDIDATE_SCHEMA_APPLIED_VERIFIED",
        "role": role,
        "destructive_rollback": False,
        "clinical_alembic_changed": False,
    }


def main(argv: list[str] | None = None) -> int:
    import os

    p = argparse.ArgumentParser(description="候选服务元数据显式迁移，不是现场部署入口")
    p.add_argument("role", choices=("ingest", "cdm"))
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--permit-write", action="store_true")
    args = p.parse_args(argv)
    try:
        require(args.permit_write, "clinical_schema_write_not_authorized")
        settings = _pg_settings(os.environ, args.role.upper())
        print(canonical_json(apply_candidate_schema(settings, args.role, args.root)))
        return 0
    except IngestError as e:
        print(canonical_json({"status": "STOPPED", "code": e.kind, "phase": e.location}))
    except Exception as e:
        print(
            canonical_json(
                {
                    "status": "STOPPED",
                    "code": "candidate_schema_error",
                    "exception": type(e).__name__,
                }
            )
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
