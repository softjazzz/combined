"""指定一个新的已出院日，复用已发布 Caché 底册执行四类 Clinical 补缺。"""

import argparse
import json
import re
from collections import Counter
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from medqc_ingest import clinical_roster as roster
from medqc_ingest import daily_dual as dual
from medqc_ingest import periop_cache_guard as periop
from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.clinical_primary import KINDS
from medqc_ingest.config import source_zone
from medqc_ingest.control.daily_followup import DailyFiles, ready_request, validate_request
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.postgres import PostgresJobRepository
from medqc_ingest.control.profiles import FOUR_DOCUMENT_CACHE_INTERFACES
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.daily_dual_runner import followup, freeze_binding_snapshot
from medqc_ingest.domain import IngestError, canonical_json, sha256_hex
from medqc_ingest.surgery_standard_pending import _readonly_sqlite
from medqc_ingest.surgery_standard_single import _endpoint

LAST_HISTORICAL_DAY = date(2026, 11, 18)


def _operation_ids(values):
    operations = {}
    for value in values:
        interface, _, token = value.partition("=")
        require(
            interface in FOUR_DOCUMENT_CACHE_INTERFACES
            and interface not in operations
            and str(UUID(token)) == token,
            "four_trial_cache_operations",
        )
        operations[interface] = token
    require(operations.keys() == FOUR_DOCUMENT_CACHE_INTERFACES, "four_trial_cache_operations")
    return operations


def _pin_plan(directory, day, plan):
    with closing(roster._private_db(directory / "clinical-four-trials.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS plans(day TEXT PRIMARY KEY, plan TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO plans VALUES (?,?)", (day.isoformat(), plan))
        require(
            db.execute("SELECT plan FROM plans WHERE day=?", (day.isoformat(),)).fetchone()
            == (plan,),
            "four_trial_scope_changed",
        )


def _target_ready(binding):
    from medqc_ingest.daily_standard_pending import _target_identity

    _target_identity(binding.cdm, execute=True)
    with std.locked_snapshot(binding.cdm, "cdm", (), readonly=True) as q:
        require(
            dual.reverse_enabled(q)
            and all(periop.enabled(q, name.removeprefix("web.")) for name in periop.INTERFACES),
            "four_trial_reverse_objects",
        )
        for kind in KINDS:
            if kind != dual.KIND:
                std._has_record_datetime(q, kind)
                require(std._owner_exists(q, kind), "four_trial_owner_missing")


def _ledger_report(path):
    with closing(_readonly_sqlite(path)) as db:
        reports = {
            "capture": roster._summary(db, "capture"),
            "publish": roster._summary(db, "publish"),
            "standard": {},
        }
        for kind in KINDS:
            phase = "daily_standard" if kind == dual.KIND else kind + "_standard"
            states = roster.count_states(db, phase)
            actions = Counter()
            for (raw,) in db.execute(
                "SELECT result FROM units WHERE phase=? AND state IN ('succeeded','review')",
                (phase,),
            ):
                data = json.loads(raw)
                if kind == dual.KIND:
                    actions[data["action"]] += 1
                else:
                    actions.update(data)
            reports["standard"][kind] = {"states": states, "actions": dict(actions)}
        return reports


def run(args, *, today=None):
    today = today or datetime.now(source_zone("Asia/Shanghai")).date()
    require(
        LAST_HISTORICAL_DAY < args.day < args.observation_day <= today,
        "four_trial_new_closed_day",
    )
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", args.approval_ref)
        and re.fullmatch("[0-9a-f]{64}", args.case_bindings_sha256),
        "four_trial_approval",
    )
    expected = _operation_ids(args.cache_operation)
    runtime = ControlRuntime.load(args.worker_config, role="worker")
    bindings = runtime.load_bindings()
    require(
        "daily_dual" not in bindings
        and bindings.get("daily_dual_reverse") is True
        and bindings.get("periop_dual_reverse") is True,
        "four_trial_worker_bindings",
    )
    binding = bindings["clinical_primary_pilot"]
    require(binding.enabled and binding.cdm.user == "medqc_sync", "four_trial_formal_role")
    _endpoint(binding.ingest, "ingest")
    _endpoint(binding.cdm, "cdm")
    files = DailyFiles.load(
        {
            "case_bindings": str(args.case_bindings),
            "state_directory": str(args.state_dir),
            "four_documents": True,
        }
    )
    units = PostgresJobRepository(runtime.postgres).latest_daily_cache_units(
        [args.day.isoformat()], tuple(sorted(FOUR_DOCUMENT_CACHE_INTERFACES))
    )
    request = ready_request(units, args.day, args.observation_day, four_documents=True)
    require(request is not None, "four_trial_cache_not_ready")
    evidence = request["daily_dual_evidence"]
    require(
        {name: proof["operation"] for name, proof in evidence["dependencies"].items()} == expected,
        "four_trial_cache_operations_changed",
    )
    evidence["binding_sha256"] = args.case_bindings_sha256
    validate_request(request, single_day_trial=True)
    _target_ready(binding)
    job_id = str(uuid5(NAMESPACE_URL, "medqc:clinical-four-trial:" + args.day.isoformat()))
    plan = canonical_json(
        {
            "approval_ref": args.approval_ref,
            "evidence": evidence,
            "case_day": args.day.isoformat(),
            "id": job_id,
        }
    )
    scope = sha256_hex(plan)
    freeze_binding_snapshot(files, scope, expected_sha=args.case_bindings_sha256)
    counts = followup(
        binding,
        args.day,
        args.observation_day,
        evidence["dependencies"],
        files,
        job_id,
        scope,
        args.case_bindings_sha256,
        four_documents=True,
        confirm_trial=lambda: _pin_plan(files.state_directory, args.day, plan),
    )
    path = files.state_directory / f"daily-{job_id}.sqlite3"
    return {
        "case_day": args.day.isoformat(),
        "trial_id": job_id,
        "scope_sha256": scope,
        "ledger": path.name,
        "counts": counts,
        "ledger_totals": _ledger_report(path),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("worker-config", "case-bindings", "state-dir"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("day", "observation-day"):
        parser.add_argument("--" + name, type=date.fromisoformat, required=True)
    parser.add_argument("--case-bindings-sha256", required=True)
    parser.add_argument("--cache-operation", action="append", required=True)
    parser.add_argument("--approval-ref", required=True)
    parser.add_argument("--execute", action="store_true", required=True)
    try:
        result = run(parser.parse_args(argv))
    except (ControlError, IngestError) as error:
        print(canonical_json({"error": error.location}))
        return 1
    except (OSError, ValueError, TypeError, KeyError):
        print(canonical_json({"error": "four_trial_input_invalid"}))
        return 1
    except Exception as error:
        sqlstate = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
        if not isinstance(sqlstate, str) or not re.fullmatch("[0-9A-Z]{5}", sqlstate):
            raise
        print(canonical_json({"error": "four_trial_sqlstate_" + sqlstate}))
        return 1
    print(canonical_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
