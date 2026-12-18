"""受保护住院底册的独立手工入口，复用逐文书发布与回执读回。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path

from medqc_ingest import manual_members
from medqc_ingest.clinical_daily import KEYS, ClinicalPgSource, ClinicalScope, require
from medqc_ingest.clinical_primary import KINDS, PrimaryPolicy
from medqc_ingest.config import PassfilePostgresSettings
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.primary_pilot import load_binding
from medqc_ingest.daily_reconcile import _transaction
from medqc_ingest.delivery import contract_identity
from medqc_ingest.domain import IngestError, build_records, canonical_json, sha256_hex
from medqc_ingest.frozen_replay import FrozenRows

CASE_FIELDS = KEYS[:3]
NATIVE_FIELDS = tuple("clinical_" + key for key in CASE_FIELDS)
CASE_ALIASES = (
    ("institute_id", "机构", "机构号"),
    ("patient_id", "患者号"),
    ("visit_id", "就诊号"),
)
VISIT_LIMIT = 2000
CAPTURE_CASES = 20
CAPTURE_ROWS = 20000


def _csv_rows(content):
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
    headers = reader.fieldnames or []
    require(bool(headers) and len(headers) == len(set(headers)), "roster_csv_headers")
    return headers, reader


def _identity(row, fields):
    keys = tuple(row[k] for k in fields)
    require(
        None not in row
        and all(
            isinstance(v, str)
            and v == v.strip()
            and 0 < len(v) <= 256
            and not any(ord(char) < 32 for char in v)
            for v in keys
        ),
        "roster_identity",
    )
    return keys


def load_roster_bindings(path, binding_path):
    roster, bindings = (p.read_bytes() for p in (path, binding_path))
    require(max(len(roster), len(bindings)) <= 4 * 1024 * 1024, "roster_csv_budget")
    headers, rows = _csv_rows(roster)
    matches = [tuple(name for name in aliases if name in headers) for aliases in CASE_ALIASES]
    require(all(len(match) == 1 for match in matches), "roster_csv_headers")
    fields = tuple(match[0] for match in matches)
    cases = [_identity(row, fields) for row in rows]
    require(0 < len(cases) <= VISIT_LIMIT, "roster_visit_budget")
    require(len(cases) == len(set(cases)), "roster_duplicate")
    headers, rows = _csv_rows(bindings)
    require({*CASE_FIELDS, *NATIVE_FIELDS} <= set(headers), "roster_binding_headers")
    resolved, native = {}, set()
    for row in rows:
        case, key = _identity(row, CASE_FIELDS), _identity(row, NATIVE_FIELDS)
        require(case not in resolved and key not in native, "roster_binding_duplicate")
        require(key[0] != "机构号", "roster_placeholder_native_institute")
        resolved[case] = key
        native.add(key)
    require(set(resolved) == set(cases), "roster_binding_membership")
    return resolved, sha256_hex(
        canonical_json(
            [
                hashlib.sha256(roster).hexdigest(),
                hashlib.sha256(bindings).hexdigest(),
            ]
        )
    )


def load_roster(path, binding_path):
    resolved, fingerprint = load_roster_bindings(path, binding_path)
    return tuple(sorted(resolved.values())), fingerprint


def _private_db(path, *, timeout=5):
    if os.name != "nt":
        require(path.parent.stat().st_mode & 0o077 == 0, "roster_state_directory_permissions")
    require(not path.is_symlink(), "roster_state_symlink")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    if os.name != "nt":
        require(path.stat().st_mode & 0o077 == 0, "roster_state_file_permissions")
    return sqlite3.connect(path, timeout=timeout)


def open_run(path):
    db = _private_db(path)
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS manifest (fingerprint TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS units (
                phase TEXT NOT NULL,
                unit_key TEXT NOT NULL,
                payload TEXT NOT NULL,
                state TEXT NOT NULL,
                result TEXT,
                PRIMARY KEY(phase, unit_key)
            );
        """)
    except BaseException:
        db.close()
        raise
    return db


def count_states(db, phase):
    return dict(
        db.execute("SELECT state,count(*) FROM units WHERE phase=? GROUP BY state", (phase,))
    )


def _summary(db, phase):
    by_kind = {kind: {} for kind in KINDS}
    reasons = {}
    for key, state, raw in db.execute(
        "SELECT unit_key,state,result FROM units WHERE phase=?", (phase,)
    ):
        kind = key.split(":", 1)[0 if phase == "publish" else 1]
        result = json.loads(raw) if raw else {}
        if phase == "publish" and state == "succeeded":
            state = (
                "recovered"
                if result["recovered"]
                else "published"
                if result["written"]
                else "same_version"
            )
        by_kind[kind][state] = by_kind[kind].get(state, 0) + 1
        for reason in result.get("lifecycle") or ([result["reason"]] if "reason" in result else []):
            reasons[reason] = reasons.get(reason, 0) + 1
    return {"states": count_states(db, phase), "by_kind": by_kind, "reasons": reasons}


def run_units(db, phase, *, retry, worker):
    states = ("failed", "running") if retry else ("pending", "pending")
    units = list(
        db.execute(
            "SELECT unit_key FROM units WHERE phase=? AND state IN (?,?) ORDER BY unit_key",
            (phase, *states),
        )
    )
    for (key,) in units:
        with db:
            db.execute(
                "UPDATE units SET state='running' WHERE phase=? AND unit_key=?", (phase, key)
            )
        try:
            (payload,) = db.execute(
                "SELECT payload FROM units WHERE phase=? AND unit_key=?", (phase, key)
            ).fetchone()
            state, result = worker(key, json.loads(payload))
            with db:
                outcomes = result.pop("_document_outcomes", ())
                if outcomes:
                    db.executemany(
                        "INSERT INTO document_outcome(kind,source_key_hash,pin,generation,"
                        "action,reason,activation) VALUES(?,?,?,?,?,?,?)", outcomes
                    )
                if phase == "capture":
                    members = result.pop("members")
                    db.executemany(
                        "INSERT INTO units(phase,unit_key,payload,state) "
                        "VALUES('publish',?,?,'pending')",
                        ((m["kind"] + ":" + m["source_key"], canonical_json(m)) for m in members),
                    )
                db.execute(
                    "UPDATE units SET state=?,result=? WHERE phase=? AND unit_key=?",
                    (state, canonical_json(result), phase, key),
                )
        except Exception as error:
            reason = (
                error.location
                if isinstance(error, IngestError) and re.fullmatch(r"[a-z0-9_:]+", error.location)
                else "roster_unit_unexpected"
            )
            with db:
                db.execute(
                    "UPDATE units SET state='failed',result=? WHERE phase=? AND unit_key=?",
                    (canonical_json({"reason": reason, "diagnostic": {
                        "class": type(error).__name__ if type(error).__module__=="builtins" else "external",
                        "sqlstate": error.pgcode if
                        re.fullmatch("[A-Z0-9]{5}",str(getattr(error,"pgcode",None))) else None,
                        "phase": phase if re.fullmatch("[a-z_]{1,50}",phase) else "unknown",
                    }}), phase, key),
                )


def _current(q, interface, hashes):
    q.execute(
        "SELECT v.source_key_hash,v.generation,r.row_hash FROM sync_delivery.current_revision v "
        "JOIN sync_delivery.revision r USING(interface_name,source_key_hash,generation) "
        "WHERE v.interface_name=%s AND v.source_key_hash=ANY(%s)",
        (interface, hashes),
    )
    return {key: [generation, pin] for key, generation, pin in q.fetchall()}


def capture_worker(binding, day):
    def run(_key, unit):
        kind = unit["kind"]
        contract = binding.contracts[kind]
        cases = tuple(tuple(case) for case in unit["cases"])
        source = binding.source
        scope = ClinicalScope(
            cases,
            day,
            contract.digest,
            "MANUAL_ROSTER_DELIVERY",
            True,
            CAPTURE_ROWS,
            (source.host, source.port, source.database),
        )
        reader = ClinicalPgSource(source, contract, scope, manual_members._OfflineAudit())
        members, seen, observed_cases = [], set(), set()
        with closing(_transaction(binding.ingest, readonly=True)) as conn, conn.cursor() as q:
            # 在源读取前建立 ingest 快照，供发布时检查是否已出现不同的更新版本。
            q.execute("SELECT epoch FROM sync_delivery.identity")
            require(q.fetchone() is not None, "roster_ingest_epoch")
            try:
                reader.open()
                reader.query(contract.spec, [day.isoformat()])
                while rows := reader.fetchmany(200):
                    records = build_records(contract.spec.source_columns, rows, KEYS)
                    current = _current(q, contract.spec.name, [r.source_key_hash for r in records])
                    for record in records:
                        keys = tuple(record.source_key[key] for key in KEYS)
                        require(keys[:3] in cases, "roster_case_out_of_scope")
                        require(record.source_key_hash not in seen, "roster_document_duplicate")
                        observed_cases.add(keys[:3])
                        seen.add(record.source_key_hash)
                        original = json.loads(record.payload["source_payload"])
                        members.append(
                            {
                                "kind": kind,
                                "keys": keys,
                                "source_key": record.source_key_hash,
                                "pin": record.row_hash,
                                "baseline": current.get(record.source_key_hash),
                                "values": original["values"],
                            }
                        )
            finally:
                reader.close()
        return "succeeded", {
            "members": members,
            "observed": len(members),
            "zero_row_visits": len(cases) - len(observed_cases),
        }

    return run


def publish_worker(binding, day, manifest_hash):
    def run(_key, member):
        kind, keys, pin = member["kind"], tuple(member["keys"]), member["pin"]
        contract = binding.contracts[kind]
        frozen = FrozenRows(contract.columns, (tuple(member["values"]),), manifest_hash, "roster")

        def guard():
            with closing(_transaction(binding.ingest, readonly=True)) as conn, conn.cursor() as q:
                current = _current(q, contract.spec.name, [member["source_key"]]).get(
                    member["source_key"]
                )
                require(
                    current == member["baseline"] or (current and current[1] == pin),
                    "roster_frozen_version_superseded",
                )

        guard()
        try:
            result = manual_members.deliver(
                binding,
                (kind, keys, pin),
                manifest_hash,
                day,
                frozen=frozen,
                manifest_hash=manifest_hash,
                before_extract=guard,
            )
        except IngestError as error:
            if error.location != "member_lifecycle_hold":
                raise
            admission = contract.lifecycle_admission(
                {"columns": frozen.columns, "values": list(frozen.rows[0])}
            )
            return "held", {"reason": error.location, "lifecycle": admission["reasons"]}
        return "succeeded", result

    return run


def _manifest(roster_hash, day, binding, active_contracts=None):
    epochs = []
    for target in (binding.ingest, binding.cdm):
        with closing(_transaction(target, readonly=True)) as conn, conn.cursor() as q:
            q.execute("SELECT epoch::text FROM sync_delivery.identity")
            value = q.fetchone()
            require(value is not None, "roster_delivery_epoch")
            epochs.append([target.host, target.port, target.database, value[0]])
    with closing(_transaction(binding.cdm, readonly=True)) as conn, conn.cursor() as q:
        q.execute(
            "SELECT interface_name,source_epoch::text,mapping_hash,activation,bootstrap_required "
            "FROM sync_delivery.contract WHERE interface_name=ANY(%s) ORDER BY interface_name",
            ([c.spec.name for c in binding.contracts.values()],),
        )
        active = q.fetchall()
    expected = {
        c.spec.name: contract_identity(c.spec, c.spec.evidence_version)
        for c in binding.contracts.values()
    }
    require(
        len(active) == len(expected)
        and all(
            epoch == epochs[0][3] and mapping == expected[interface] and not bootstrap
            for interface, epoch, mapping, _, bootstrap in active
        ),
        "roster_delivery_contract_not_active",
    )
    if active_contracts is not None:
        active_contracts.update(
            (interface, (epoch, mapping, activation, bootstrap))
            for interface, epoch, mapping, activation, bootstrap in active
        )
    return sha256_hex(
        canonical_json(
            [
                roster_hash,
                day.isoformat(),
                binding.plan_hash,
                epochs,
                active,
                [binding.source.host, binding.source.port, binding.source.database],
            ]
        )
    )


def _pin_run(db, fingerprint, cases, *, initialize):
    existing = db.execute("SELECT fingerprint FROM manifest").fetchall()
    if existing:
        require(existing == [(fingerprint,)], "roster_run_changed")
        return
    require(initialize, "roster_capture_required")
    with db:
        db.execute("INSERT INTO manifest VALUES(?)", (fingerprint,))
        db.executemany(
            "INSERT INTO units(phase,unit_key,payload,state) VALUES('capture',?,?,'pending')",
            (
                (
                    f"{offset:04d}:{kind}",
                    canonical_json(
                        {
                            "kind": kind,
                            "cases": cases[offset : offset + CAPTURE_CASES],
                        }
                    ),
                )
                for offset in range(0, len(cases), CAPTURE_CASES)
                for kind in KINDS
            ),
        )


def _isolated_target(path):
    from medqc_ingest.control.runtime import _file

    settings = json.loads(path.read_bytes())
    return PassfilePostgresSettings(
        settings["host"],
        settings["port"],
        settings["database"],
        settings["user"],
        _file(settings["passfile"], "roster_isolated_cdm_passfile"),
    )


def _select(args, state, resolved, roster_hash):
    from medqc_ingest.roster_selection import reconcile

    require(
        not args.retry
        and args.policy is not None
        and args.policy_sha256
        and args.expect_document
        and args.expect_generation
        and args.expect_generation > 0,
        "roster_selection_inputs",
    )
    require(args.execute == (args.isolated_cdm is not None), "roster_isolated_cdm_required")
    require(
        args.policy.is_file()
        and not args.policy.is_symlink()
        and (os.name == "nt" or args.policy.stat().st_mode & 0o077 == 0),
        "roster_policy_file_permissions",
    )
    body = args.policy.read_bytes()
    require(
        len(body) <= 65536 and hashlib.sha256(body).hexdigest() == args.policy_sha256,
        "roster_policy_hash",
    )
    policy = PrimaryPolicy.from_dict(json.loads(body))
    cache = next((tuple(keys) for source, *keys in policy.native_cases if source == "cache"), ())
    native = next(
        (tuple(keys) for source, *keys in policy.native_cases if source == "clinical"), ()
    )
    require(
        cache == policy.canonical_case and resolved.get(cache) == native,
        "roster_selection_policy_binding",
    )
    config = json.loads(args.bindings.read_bytes())["profiles"]["clinical_primary_pilot"]
    binding = load_binding(config)
    fingerprint = _manifest(roster_hash, args.day, binding)
    with closing(sqlite3.connect(state.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        proof = (db, binding, policy, fingerprint, tuple(sorted(resolved.values())))
        expect = (args.expect_document, args.expect_generation)
        result = reconcile(*proof, expect=expect)
        if args.execute:
            target = _isolated_target(args.isolated_cdm)
            reconcile(
                db,
                replace(binding, cdm=target),
                *proof[2:],
                expect=expect,
                execute=True,
                expected_manifest=result,
            )
    print(
        canonical_json(
            {
                "phase": "select",
                "state": "ISOLATED_MANIFEST_WRITTEN" if args.execute else "READONLY_PREVIEW",
                "selection_id": result["selection_id"],
                "policy_hash": result["policy_hash"],
                "expected_selected": True,
                "selected": sum(item["selected_version"] is not None for item in result["items"]),
                "lifecycle_held": sum(
                    len(scope["record_lifecycle"]["held_document_ids"])
                    for scope in result["coverage"].values()
                ),
            }
        )
    )
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        choices=(
            "validate",
            "capture",
            "publish",
            "status",
            "select",
            "surgery-standard",
            "surgery-standard-pending",
            "daily-standard-pending",
            "daily-dedup-preview",
        ),
    )
    parser.add_argument("--roster", required=True, type=Path)
    parser.add_argument("--case-bindings", required=True, type=Path)
    parser.add_argument("--bindings", type=Path)
    parser.add_argument("--day", type=date.fromisoformat)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--policy-sha256")
    parser.add_argument("--expect-document")
    parser.add_argument("--expect-generation", type=int)
    parser.add_argument("--isolated-cdm", type=Path)
    parser.add_argument("--visit")
    parser.add_argument("--expect-activation", type=int)
    parser.add_argument("--enrich-existing", action="store_true")
    parser.add_argument("--production-action", choices=("insert", "enrich", "rollback"))
    parser.add_argument("--approval-ref")
    parser.add_argument("--baseline-ledger", type=Path)
    parser.add_argument("--pending", type=Path)
    parser.add_argument("--pending-sha256")
    parser.add_argument("--daily-recon", type=Path)
    parser.add_argument("--daily-recon-sha256")
    parser.add_argument("--daily-preview-sha256")
    parser.add_argument("--daily-revision-review", action="store_true")
    parser.add_argument("--daily-full-id-acceptance", action="store_true")
    parser.add_argument("--daily-confirmed-hold-acceptance", type=Path)
    parser.add_argument(
        "--daily-finalize", type=Path, nargs=2, metavar=("FULL_ID_LEDGER", "HOLD_LEDGER")
    )
    parser.add_argument(
        "--daily-finalize-sha256", nargs=2, metavar=("FULL_ID_SHA256", "HOLD_SHA256")
    )
    parser.add_argument("--isolated-surgery-serial", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.isolated_surgery_serial:
            require(
                args.mode == "surgery-standard" and args.execute and args.isolated_cdm
                and not args.production_action and not args.enrich_existing,
                "surgery_serial_isolated_only",
            )
        if args.mode in ("daily-standard-pending", "daily-dedup-preview"):
            from medqc_ingest import daily_standard_pending

            return daily_standard_pending.run(args)
        require(
            not (
                args.daily_recon
                or args.daily_recon_sha256
                or args.daily_preview_sha256
                or args.daily_revision_review
                or args.daily_full_id_acceptance
                or args.daily_confirmed_hold_acceptance
                or args.daily_finalize
                or args.daily_finalize_sha256
            ),
            "daily_pending_mode",
        )
        if args.mode == "surgery-standard-pending":
            from medqc_ingest import surgery_standard_pending

            return surgery_standard_pending.run(args)
        require(
            not (args.baseline_ledger or args.pending or args.pending_sha256),
            "standard_pending_mode",
        )
        require(
            (args.production_action is None and args.approval_ref is None)
            or (
                args.mode == "surgery-standard"
                and args.production_action
                and args.approval_ref
                and args.execute
                and not args.retry
                and args.isolated_cdm is None
            ),
            "standard_single_authorization",
        )
        require(
            not args.enrich_existing
            or (
                args.mode == "surgery-standard"
                and args.isolated_cdm
                and not args.retry
                and args.production_action is None
            ),
            "standard_enrichment_scope",
        )
        require(
            args.mode == "surgery-standard"
            or (args.visit is None and args.expect_activation is None),
            "standard_scope_mode",
        )
        require(
            args.mode in {"select", "surgery-standard"}
            or (args.expect_document is None and args.expect_generation is None),
            "roster_expected_scope_mode",
        )
        resolved, roster_hash = load_roster_bindings(args.roster, args.case_bindings)
        cases = tuple(sorted(resolved.values()))
        if args.mode == "validate":
            print(canonical_json({"visits": len(cases), "input_sha256": roster_hash}))
            return 0
        require(
            args.state_dir is not None
            and args.state_dir.is_dir()
            and not args.state_dir.is_symlink(),
            "roster_state_directory",
        )
        state = args.state_dir / "run.sqlite3"
        if args.mode == "surgery-standard":
            from medqc_ingest.surgery_standard import run

            require(
                state.is_file() and not state.is_symlink() and args.day and args.bindings,
                "roster_runtime_inputs",
            )
            require(
                (not args.retry or args.visit is None)
                and (
                    args.enrich_existing
                    or args.execute == bool(args.isolated_cdm or args.production_action)
                ),
                "standard_isolated_target",
            )
            binding = load_binding(
                json.loads(args.bindings.read_bytes())["profiles"]["clinical_primary_pilot"]
            )
            if args.production_action:
                from medqc_ingest import surgery_standard_single

                return surgery_standard_single.run(args, state, resolved, roster_hash, binding)
            with closing(_private_db(args.state_dir / "run.lock.sqlite3", timeout=0)) as lock:
                lock.execute("BEGIN IMMEDIATE")
                if args.enrich_existing:
                    from medqc_ingest import surgery_standard_single

                    return surgery_standard_single.run(
                        args,
                        state,
                        resolved,
                        roster_hash,
                        binding,
                        target=_isolated_target(args.isolated_cdm),
                    )
                return run(
                    args,
                    state,
                    resolved,
                    roster_hash,
                    binding,
                    _isolated_target(args.isolated_cdm) if args.execute else None,
                )
        if args.mode == "select":
            require(state.is_file() and not state.is_symlink(), "roster_capture_required")
            require(args.bindings is not None and args.day is not None, "roster_runtime_inputs")
            return _select(args, state, resolved, roster_hash)
        if args.mode == "status":
            require(state.is_file() and not state.is_symlink(), "roster_capture_required")
            with closing(sqlite3.connect(state.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                print(
                    canonical_json({phase: _summary(db, phase) for phase in ("capture", "publish")})
                )
            return 0
        require(args.bindings is not None and args.day is not None, "roster_runtime_inputs")
        require(args.mode != "publish" or args.execute, "roster_publish_requires_execute")
        with closing(_private_db(args.state_dir / "run.lock.sqlite3", timeout=0)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            config = json.loads(args.bindings.read_bytes())["profiles"]["clinical_primary_pilot"]
            binding = load_binding(config)
            binding.validate()
            if args.isolated_cdm:
                from medqc_ingest.frozen_replay import require_isolated_target

                require(
                    args.mode == "publish" and args.visit is None and not args.expect_document,
                    "standard_isolated_publish_only",
                )
                require_isolated_target(binding.cdm, "cdm")
                require_isolated_target(binding.ingest, "ingest")
                target = _isolated_target(args.isolated_cdm)
                require_isolated_target(target, "cdm")
                require(
                    (target.host, target.port, target.database)
                    == (binding.cdm.host, binding.cdm.port, binding.cdm.database),
                    "standard_isolated_publish_target",
                )
            fingerprint = _manifest(roster_hash, args.day, binding)
            with closing(open_run(state)) as db:
                _pin_run(
                    db, fingerprint, cases, initialize=args.mode == "capture" and not args.retry
                )
                worker = (
                    capture_worker(binding, args.day)
                    if args.mode == "capture"
                    else publish_worker(binding, args.day, fingerprint)
                )
                run_units(db, args.mode, retry=args.retry, worker=worker)
                summary = _summary(db, args.mode)
            if args.mode == "publish" and args.isolated_cdm:
                from medqc_ingest.surgery_standard import run

                if run(args, state, resolved, roster_hash, binding, target):
                    return 1
        counts = summary["states"]
        print(canonical_json({"phase": args.mode, "visits": len(cases), **summary}))
        return int(any(counts.get(s, 0) for s in ("failed", "running", "pending")))
    except (
        IngestError,
        ControlError,
        OSError,
        ValueError,
        KeyError,
        csv.Error,
        sqlite3.Error,
    ) as error:
        code = (
            error.location
            if isinstance(error, (IngestError, ControlError))
            else "roster_input_or_state_error"
        )
        print(canonical_json({"error": code}), file=sys.stderr)
        return 1
    except Exception as error:
        state = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
        response = {"error": "roster_runtime_error"}
        if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state):
            response["sqlstate"] = state
        print(canonical_json(response), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
