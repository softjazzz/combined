"""独立手动候选入口；不挂生产API、worker、scheduler，不自动加载.env。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

from medqc_ingest.clinical_daily import (
    ClinicalContract,
    ClinicalScope,
    clinical_source_database,
    extract_clinical,
    independent_database,
    publish_clinical,
    require,
)
from medqc_ingest.config import _pg_settings
from medqc_ingest.daily_materials import CasePolicy
from medqc_ingest.daily_reconcile import (
    poll_confirmed,
    read_manifest,
    run_reconciliation,
    set_coverage,
    set_policy,
)
from medqc_ingest.domain import ErrorKind, IngestError, canonical_json
from medqc_ingest.repositories.postgres import _connect, _ident


def load_plan(
    path: Path, expected_sha256: str
) -> tuple[ClinicalContract, ClinicalScope, list[CasePolicy]]:
    raw = path.read_bytes()
    require(
        len(raw) <= 262144 and hashlib.sha256(raw).hexdigest() == expected_sha256,
        "clinical_plan_hash",
    )
    plan = json.loads(raw)
    require(plan.get("version") == "clinical-daily-r2-v1", "clinical_plan_version")
    contract_data = plan["contract"]
    contract = ClinicalContract(
        tuple(contract_data["columns"]),
        tuple(tuple(x) for x in contract_data["mappings"]),
        contract_data["schema"],
        contract_data["table"],
    )
    data = dict(plan["scope"])
    data["native_cases"] = tuple(tuple(x) for x in data["native_cases"])
    data["observation_date"] = date.fromisoformat(data["observation_date"])
    data["source_identity"] = (
        tuple(data["source_identity"]) if data.get("source_identity") else None
    )
    scope = ClinicalScope(**data)
    require(scope.contract_hash == contract.digest, "clinical_plan_contract_hash")
    policies = [CasePolicy.from_dict(x) for x in plan["policies"]]
    require(
        1 <= len(policies) <= 20 and len({p.case_id for p in policies}) == len(policies),
        "clinical_plan_case_count",
    )
    native_cases = {v[1:] for p in policies for v in p.native_cases if v[0] == "clinical"}
    require(native_cases == set(scope.native_cases), "clinical_plan_case_scope")
    return contract, scope, policies


def preflight(contract: ClinicalContract, scope: ClinicalScope) -> dict[str, Any]:
    """只读元数据；不调用源临床SELECT、不创建或授权对象。"""
    result: dict[str, Any] = {
        "source": "clinical.public.daily_course_record",
        "enabled": scope.enabled,
        "contract_hash": contract.digest,
    }
    for prefix in ("CLINICAL", "INGEST", "CDM"):
        settings = _pg_settings(os.environ, prefix)
        if prefix == "CLINICAL":
            clinical_source_database(settings)
            require(
                scope.source_identity == (settings.host, settings.port, settings.database),
                "clinical_source_endpoint_mismatch",
            )
        else:
            independent_database(settings, prefix.lower())
        with (
            closing(
                _connect(settings, ErrorKind.CONFIGURATION, "clinical_preflight", readonly=True)
            ) as c,
            c.cursor() as q,
        ):
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            q.execute("SET LOCAL statement_timeout='15s'")
            q.execute("SET LOCAL lock_timeout='3s'")
            q.execute(
                "SELECT current_database(),current_user,current_setting('transaction_read_only'),"
                "current_setting('server_version_num')::int"
            )
            row = q.fetchone()
            require(row[0] == settings.database and row[2] == "on", "clinical_preflight_identity")
            result[prefix.lower()] = {
                "database": row[0],
                "user": row[1],
                "readonly": True,
                "pg_major": row[3] // 10000,
            }
            if prefix == "CLINICAL":
                q.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=%s AND table_name=%s",
                    (contract.schema, contract.table),
                )
                columns = {r[0] for r in q.fetchall()}
                require(set(contract.columns) <= columns, "clinical_preflight_source_columns")
                q.execute(
                    "SELECT c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname=%s AND c.relname=%s",
                    (contract.schema, contract.table),
                )
                require(q.fetchone() == ("r",), "clinical_native_relation_not_approved")
                q.execute(
                    "SELECT "
                    + ",".join(map(_ident, contract.columns))
                    + " FROM "
                    + _ident(contract.schema)
                    + "."
                    + _ident(contract.table)
                    + " WHERE false"
                )
            else:
                require(row[3] // 10000 == 16, "clinical_preflight_target_pg16")
                names = (
                    ("sync_ops.source_interface", "sync_delivery.revision")
                    if prefix == "INGEST"
                    else ("sync_delivery.receipt", "cdm.daily_course_record")
                )
                for name in names:
                    q.execute("SELECT to_regclass(%s)", (name,))
                    require(q.fetchone()[0] is not None, "clinical_preflight_delivery_missing")
                q.execute(
                    "SELECT to_regclass(%s)",
                    (
                        "sync_ops.clinical_capture"
                        if prefix == "INGEST"
                        else "sync_material.decision",
                    ),
                )
                result[prefix.lower()]["candidate_metadata_present"] = q.fetchone()[0] is not None
            c.rollback()
    result.update(
        status="CLINICAL_DAILY_READONLY_PREFLIGHT_PASS",
        database_writes=0,
        clinical_rows_read=0,
        cache_calls=0,
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="R2日常病程手动候选，不是生产调度入口")
    parser.add_argument(
        "command",
        choices=(
            "validate-plan",
            "preflight",
            "extract",
            "publish",
            "register-policy",
            "poll",
            "reconcile",
            "coverage",
            "manifest",
        ),
    )
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--permit-write", action="store_true")
    parser.add_argument("--batch-id", type=int)
    parser.add_argument("--operation-id")
    parser.add_argument("--execution-id")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--coverage-file", type=Path)
    parser.add_argument("--coverage-sha256")
    args = parser.parse_args(argv)
    try:
        contract, scope, policies = load_plan(args.plan, args.plan_sha256)
        if args.command == "validate-plan":
            output = {
                "status": "CLINICAL_DAILY_PLAN_VALIDATED",
                "enabled": scope.enabled,
                "cases": len(policies),
                "contract_hash": contract.digest,
                "production_profile_registered": False,
            }
        elif args.command == "preflight":
            output = preflight(contract, scope)
        else:
            if args.command != "manifest":
                require(args.permit_write, "clinical_write_not_authorized")
                scope.validate(contract)
            cdm = _pg_settings(os.environ, "CDM")
            ingest = _pg_settings(os.environ, "INGEST") if args.command != "manifest" else None
            if ingest is not None:
                require(ingest.database != cdm.database, "clinical_independent_databases")
            if args.command == "extract":
                assert ingest is not None
                require(bool(args.execution_id), "clinical_execution_id_required")
                source = _pg_settings(os.environ, "CLINICAL")
                require(
                    (source.host, source.port, source.database)
                    not in {
                        (ingest.host, ingest.port, ingest.database),
                        (cdm.host, cdm.port, cdm.database),
                    },
                    "clinical_source_is_destination",
                )
                result = extract_clinical(
                    source, ingest, contract, scope, execution_id=args.execution_id
                )
                output = {
                    "status": "EXTRACT_SUCCEEDED",
                    "batch_id": result.batch_id,
                    "counts": result.counts,
                    "checkpoint": result.checkpoint_state,
                }
            elif args.command == "publish":
                assert ingest is not None
                require(
                    bool(args.batch_id and args.operation_id), "clinical_publish_identity_required"
                )
                result = publish_clinical(
                    ingest, cdm, contract, scope, args.batch_id, args.operation_id
                )
                output = {
                    "status": "PUBLISH_SUCCEEDED",
                    "operation_id": args.operation_id,
                    "publish_batch_id": result.publish_batch_id,
                    "selected": result.selected,
                    "written": result.written,
                    "confirmed_after_recovery": result.confirmed_after_recovery,
                }
            elif args.command == "register-policy":
                output = {"changed": sum(set_policy(cdm, p) for p in policies)}
            elif args.command == "coverage":
                require(
                    args.coverage_file is not None and bool(args.coverage_sha256),
                    "clinical_coverage_file_required",
                )
                raw = args.coverage_file.read_bytes()
                require(
                    len(raw) <= 262144 and hashlib.sha256(raw).hexdigest() == args.coverage_sha256,
                    "clinical_coverage_hash",
                )
                evidence = json.loads(raw)
                require(
                    set(evidence) == {p.case_id for p in policies}
                    and all(set(v) == {"cache", "clinical"} for v in evidence.values()),
                    "clinical_coverage_case_scope",
                )
                for p in policies:
                    for source_name in ("cache", "clinical"):
                        set_coverage(
                            cdm,
                            p,
                            source_name,
                            evidence[p.case_id][source_name],
                            clinical_contract=contract,
                        )
                output = {"status": "COVERAGE_REGISTERED", "cases": len(policies)}
            elif args.command == "poll":
                assert ingest is not None
                output = {"cases": [poll_confirmed(ingest, cdm, p, contract) for p in policies]}
            elif args.command == "reconcile":
                output = {
                    "decisions": [
                        run_reconciliation(cdm, p.case_id, contract)["decision_id"]
                        for p in policies
                    ]
                }
            else:
                require(args.output is not None, "clinical_manifest_output_required")
                manifests = [read_manifest(cdm, p.case_id, contract) for p in policies]
                # 含PHI的清单不进入stdout；文件不覆盖，业务实际任务落地由业务Agent负责。
                with args.output.open("x", encoding="utf-8", newline="\n") as f:
                    f.write(canonical_json(manifests) + "\n")
                output = {
                    "status": "MANIFEST_EXPORTED",
                    "cases": len(manifests),
                    "fresh_cases": sum(x["fresh"] for x in manifests),
                    "contains_phi": True,
                }
        print(canonical_json(output))
        return 0
    except IngestError as e:
        print(canonical_json({"status": "STOPPED", "code": e.kind, "phase": e.location}))
    except Exception as e:
        # 不打印驱动原异常、输入、连接参数或正文。
        print(
            canonical_json(
                {"status": "STOPPED", "code": "candidate_error", "exception": type(e).__name__}
            )
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
