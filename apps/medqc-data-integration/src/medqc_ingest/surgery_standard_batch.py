"""按底册逐住院维护手术标准行，独立保存每轮结果及可恢复的进度。"""

import json
import re
from collections import Counter
from contextlib import closing

from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.clinical_primary import digest
from medqc_ingest.clinical_roster import count_states, open_run, run_units
from medqc_ingest.daily_reconcile import _transaction
from medqc_ingest.domain import IngestError
from medqc_ingest.frozen_replay import require_isolated_target


def _phase(db, case_keys, retry):
    db.execute("CREATE TABLE IF NOT EXISTS passes (id INTEGER PRIMARY KEY)")
    number = db.execute("SELECT max(id) FROM passes").fetchone()[0]
    phase = f"standard:{number}"
    if retry:
        require(number is not None, "standard_no_previous_pass")
        return phase
    states = count_states(db, phase)
    if number is None or not any(states.get(s) for s in ("failed", "running", "pending")):
        with db:
            number = db.execute("INSERT INTO passes DEFAULT VALUES").lastrowid
            phase = f"standard:{number}"
            db.executemany(
                "INSERT INTO units(phase,unit_key,payload,state) VALUES(?,?,'{}','pending')",
                ((phase, key) for key in case_keys),
            )
    return phase


def _summary(db, phase, expected, mode, filename):
    dispositions, actions, previous, deliveries, errors, counts = (Counter() for _ in range(6))
    for state, raw in db.execute("SELECT state,result FROM units WHERE phase=?", (phase,)):
        if state not in ("succeeded", "review", "failed") or not raw:
            continue
        result = json.loads(raw)
        if state == "failed":
            errors[result["reason"]] += 1
            continue
        counts.update(result["counts"])
        for item in result["records"].values():
            if item["member"]:
                dispositions[item["disposition"]] += 1
                deliveries[item["delivery"]] += 1
            else:
                previous[item["disposition"]] += 1
            if item["action"]:
                actions[item["action"]] += 1
    states = count_states(db, phase)
    return {
        "mode": mode,
        "pass": int(phase.split(":")[1]),
        "ledger": filename,
        "visits": sum(states.values()),
        "visit_states": states,
        "frozen_members": expected,
        "not_verified": expected - dispositions.total(),
        "dispositions": dispositions,
        "actions": actions,
        "previous_owners": previous,
        "original_delivery": deliveries,
        "errors": errors,
        "counts": counts,
        "expected": None,
    }


def reconcile_batch(
    state,
    source_db,
    fingerprint,
    binding,
    target,
    resolved,
    cases,
    members,
    active_contract,
    retry,
    *,
    serial=False,
):
    mode = "isolated" if target else "preview"
    if serial:
        mode = "isolated-serial"
    destination = target or binding.cdm
    if target is not None:
        require_isolated_target(target, "cdm")
    with closing(_transaction(destination, readonly=True)) as conn, conn.cursor() as q:
        if target is not None:
            require(std._owner_exists(q), "standard_owner_migration_required")
        q.execute("SELECT oid FROM pg_database WHERE datname=current_database()")
        database_oid = q.fetchone()[0]
    scope = digest([fingerprint, mode, *std._endpoint_id(destination), database_oid])
    path = state.with_name(f"surgery-standard-{mode}-{scope}.sqlite3")
    require(not retry or path.is_file(), "standard_no_previous_pass")
    case_keys = {digest(case): (case, native) for case, native in resolved.items()}
    with closing(open_run(path)) as db:
        with db:
            db.execute("INSERT OR IGNORE INTO manifest VALUES(?)", (scope,))
            require(
                db.execute("SELECT fingerprint FROM manifest").fetchall() == [(scope,)],
                "standard_checkpoint_scope",
            )
        phase = _phase(db, case_keys, retry)

        def worker(key, _payload):
            case, native = case_keys[key]
            std._capture_complete(source_db, cases, native, members)
            details = {}
            try:
                counts, _ = std.reconcile_case(
                    binding,
                    target,
                    case,
                    native,
                    members[native],
                    active_contract=active_contract,
                    details=details,
                    serial=serial,
                )
            except IngestError:
                raise
            except Exception as error:
                code = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
                if isinstance(code, str) and re.fullmatch(r"[A-Z0-9]{5}", code):
                    return "failed", {"reason": "standard_sqlstate_" + code}
                raise
            require(
                sum(entry["member"] for entry in details.values()) == len(members[native]),
                "standard_member_balance",
            )
            review = any(
                item["disposition"] in std.REVIEW
                or item["action"] in std.REVIEW
                or item["action"] == "retained"
                for item in details.values()
            )
            return "review" if review else "succeeded", {"counts": counts, "records": details}

        run_units(db, phase, retry=retry, worker=worker)
        report = _summary(db, phase, sum(map(len, members.values())), mode, path.name)
    print(json.dumps(report, sort_keys=True))
    return int(report["visit_states"].get("succeeded", 0) != len(cases))
