"""对已锁定的 19 份日常病程预检并补写标准表缺行。"""

import argparse
import json
import re
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from medqc_ingest import clinical_roster as roster
from medqc_ingest import daily_dedup_preview as dedup
from medqc_ingest import daily_dual as dual
from medqc_ingest import daily_standard_pending as standard
from medqc_ingest import surgery_standard as std
from medqc_ingest import surgery_standard_single as single
from medqc_ingest.clinical_daily import require
from medqc_ingest.domain import IngestError, canonical_json
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.surgery_standard_pending import _private_input, _readonly_sqlite

LOCKED_SHA256 = "3724181b41780fffd38b53ec72f7a2f927ed5d29d116c18875338aec8a474ed1"
COUNT = 19
AUDIT_REASON = "locked_daily_backfill"


@dataclass(frozen=True)
class Member:
    business: tuple[str, ...]
    clinical: tuple[str, ...]
    source_key_hash: str
    generation: int
    pin: str
    activation: int
    body_sha256: str
    ownership_row_stamp: str


def _load(path):
    _private_input(path, "daily_locked_file")
    require(path.stat().st_size <= 65536, "daily_locked_file")
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == LOCKED_SHA256, "daily_locked_sha256")
    manifest = json.loads(raw)
    require(
        isinstance(manifest, dict)
        and set(manifest) == {"count", "items"}
        and type(manifest["count"]) is int
        and manifest["count"] == COUNT
        and isinstance(manifest["items"], list)
        and len(manifest["items"]) == COUNT,
        "daily_locked_scope",
    )
    hashes = ("source_key_hash", "pin", "body_sha256", "ownership_row_stamp")
    fields = {"business", "clinical", "generation", "activation", "native_keys_match", *hashes}
    members = []
    for row in manifest["items"]:
        require(
            isinstance(row, dict)
            and set(row) == fields
            and all(
                isinstance(row[name], dict) and set(row[name]) == set(std.KEYS)
                for name in ("business", "clinical")
            )
            and all(
                type(row[name]) is int and row[name] > 0 for name in ("generation", "activation")
            )
            and all(
                isinstance(row[name], str) and re.fullmatch(r"[0-9a-f]{64}", row[name])
                for name in hashes
            )
            and row["native_keys_match"] is True,
            "daily_locked_member",
        )
        business = roster._identity(row["business"], std.KEYS)
        clinical = roster._identity(row["clinical"], std.KEYS)
        require(
            business[3] == clinical[3] and std.digest(row["clinical"]) == row["source_key_hash"],
            "daily_locked_member",
        )
        members.append(
            Member(
                business,
                clinical,
                row["source_key_hash"],
                row["generation"],
                row["pin"],
                row["activation"],
                row["body_sha256"],
                row["ownership_row_stamp"],
            )
        )
    require(
        len({row.business[:3] for row in members})
        == len({row.clinical[:3] for row in members})
        == len({row.source_key_hash for row in members})
        == COUNT,
        "daily_locked_duplicate",
    )
    return tuple(sorted(members, key=lambda row: row.business))


def _original(args, read, members):
    resolved, scope = roster.load_roster_bindings(args.roster, args.case_bindings)
    require(len(resolved) == standard.VISIT_COUNT, "daily_locked_roster_count")
    cases = tuple(sorted(resolved.values()))
    fingerprint = roster._manifest(scope, standard.DAY, read)
    path = _private_input(args.state_dir / "run.sqlite3", "daily_locked_source_ledger")
    with closing(_readonly_sqlite(path)) as db:
        db.execute("BEGIN")
        grouped = std._members(db, cases, fingerprint, kind=dual.KIND)
        for row in members:
            case, native, document = row.business[:3], row.clinical[:3], row.business[3]
            require(resolved.get(case) == native, "daily_locked_binding")
            entry, state, receipt = grouped.get(native, {}).get(document, ({}, "", {}))
            require(
                state == "succeeded"
                and entry.get("source_key") == row.source_key_hash
                and entry.get("pin") == row.pin
                and receipt.get("generation") == row.generation
                and receipt.get("readback") is True,
                "daily_locked_original_member",
            )
            std._capture_complete(db, cases, native, grouped, kind=dual.KIND)


def _plan(iq, q, contract, epoch, active, row):
    keys, native = row.business, row.clinical[:3]
    standard._case_ready(q, keys, contract, active)
    dual.bind_case(q, keys[:3], native, execute=False)
    records = std._current_evidence(iq, contract, native, require_complete=True)
    evidence = records.get(keys[3])
    require(evidence is not None, "daily_locked_current_member")
    revision = evidence[0]
    require(
        (revision.source_key, revision.generation, revision.pin, revision.action)
        == (row.source_key_hash, row.generation, row.pin, "USABLE"),
        "daily_locked_current_version",
    )
    action, _, pub, other = dual._current_result(
        iq,
        q,
        keys,
        native,
        contract,
        records,
        revision,
        dedup._clinical_notes(records, {}),
        epoch,
        False,
        historical_format_review=False,
    )
    require(action in {"would_insert", "unchanged"} and other is None, "daily_locked_insert_only")
    require(
        (
            pub["source_epoch"],
            pub["source_key_hash"],
            pub["generation"],
            pub["activation"],
            pub["row_hash"],
        )
        == (epoch, row.source_key_hash, row.generation, row.activation, row.pin),
        "daily_locked_publication",
    )
    material = dual.clinical_publication(iq, q, native, contract, revision)
    require(
        material is not None and tuple(material["native_key"]) == row.clinical,
        "daily_locked_native_key",
    )
    values = standard._values(material)
    require(
        bool(values[0].strip()) and dual.body_sha(values[0]) == row.body_sha256, "daily_locked_body"
    )
    return action, pub, revision, values


def _verify_written(q, row, publication, approval):
    require(
        dual.read_owner(q, row.business)
        == (
            publication["source_epoch"],
            row.source_key_hash,
            row.generation,
            row.activation,
            row.body_sha256,
            row.ownership_row_stamp,
        ),
        "daily_locked_ownership_fingerprint",
    )
    q.execute(
        f"SELECT publication FROM {dual.AUDIT} WHERE source_epoch=%s AND source_key_hash=%s "
        f"AND generation=%s AND action='inserted' AND reason=%s AND {std.WHERE_KEY} AND pin=%s",
        (
            publication["source_epoch"],
            row.source_key_hash,
            row.generation,
            AUDIT_REASON,
            *row.business,
            row.pin,
        ),
    )
    audit = q.fetchone()
    require(audit is not None, "daily_locked_audit_missing")
    saved = audit[0]
    require(
        all(saved.get(field) == value for field, value in publication.items())
        and saved.get("locked_sha256") == LOCKED_SHA256
        and isinstance(saved.get("approval_ref"), str)
        and (approval is None or saved["approval_ref"] == approval),
        "daily_locked_audit_mismatch",
    )


def _reconcile(binding, members, *, execute, approval):
    # 所有成员先在同一快照完成预检。任一写后读回失败则整批回滚。
    with dual.current_snapshot(binding, execute=execute) as (iq, q, contract, epoch, active):
        require(dual.reverse_enabled(q), "daily_locked_reverse_protection_missing")
        plan = [_plan(iq, q, contract, epoch, active, row) for row in members]
        actions = Counter(action for action, *_ in plan)
        require(len(actions) == 1, "daily_locked_partial_batch")
        if "unchanged" in actions:
            for row, (_, pub, _, _) in zip(members, plan, strict=True):
                _verify_written(q, row, pub, approval)
        elif execute:
            for row, (_, pub, revision, values) in zip(members, plan, strict=True):
                dual.bind_case(q, row.business[:3], row.clinical[:3], execute=True)
                dual.write_row(q, row.business, values, pub, execute=True, expected_stamp=None)
                dual.record(
                    q,
                    row.business,
                    revision,
                    epoch,
                    "inserted",
                    AUDIT_REASON,
                    publication={**pub, "locked_sha256": LOCKED_SHA256, "approval_ref": approval},
                )
                _verify_written(q, row, pub, approval)
            actions = Counter(inserted=len(members))
    return dict(actions)


def run(args):
    formal = args.execute and args.isolated_cdm is None
    require(
        (
            bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", args.approval_ref or ""))
            if formal
            else args.approval_ref is None
        ),
        "daily_locked_approval",
    )
    members = _load(args.locked)
    read = roster.load_binding(
        json.loads(args.bindings.read_bytes())["profiles"]["clinical_primary_pilot"]
    )
    single._endpoint(read.ingest, "ingest")
    single._endpoint(read.cdm, "cdm")
    binding = read
    approval = args.approval_ref
    if args.isolated_cdm:
        target = roster._isolated_target(args.isolated_cdm)
        require_isolated_target(target, "cdm")
        binding = replace(read, cdm=target)
        if args.execute:
            approval = "isolated-locked-daily"
    if formal:
        require(binding.cdm.user == "medqc_sync", "daily_locked_execution_role")
    _original(args, read, members)
    standard._target_identity(binding.cdm, execute=args.execute)
    actions = _reconcile(binding, members, execute=args.execute, approval=approval)
    return {
        "count": len(members),
        "actions": actions,
        "locked_sha256": LOCKED_SHA256,
        "target": "isolated" if args.isolated_cdm else "formal",
        "execute": args.execute,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("roster", "case-bindings", "bindings", "state-dir", "locked"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--isolated-cdm", type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--approval-ref")
    try:
        print(canonical_json(run(parser.parse_args(argv))))
    except (IngestError, OSError, TypeError, ValueError, KeyError) as error:
        print(canonical_json({"error": getattr(error, "location", "daily_locked_input_invalid")}))
        return 1
    except Exception as error:
        sqlstate = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
        if not isinstance(sqlstate, str) or not re.fullmatch(r"[A-Z0-9]{5}", sqlstate):
            raise
        print(canonical_json({"error": "daily_locked_sqlstate_" + sqlstate}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
