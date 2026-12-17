"""隔离复验用。按匿名分组锁定入选范围，结合本地冻结证据生成私有计划。"""

import argparse
import csv
import io
import json
import os
from collections import defaultdict
from hashlib import sha256
from pathlib import Path

import sf02_readonly as probe

from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.surgery_recovery import PINS, recover
from medqc_ingest.surgery_standard_pending import _private_input

LOCK = "323646f831c9cd3e65978b3551416b2979baaf1c005c33b6ced703cc11e3f467"
GROUPS = {"existing49": (49, 25), "index45": (45, 35), "existing43": (43, 22), "same_body6": (6, 3)}
EXECUTABLE = ("existing43", "same_body6", "index45")


def select(items, matrix, group):
    require(sha256(matrix).hexdigest() == LOCK, "matrix_changed")
    selected = {
        r["record_ref"]: r
        for r in csv.DictReader(io.StringIO(matrix.decode("utf8")))
        if r["batch"] == group
        or (
            r["batch"] == "existing49"
            and (
                group == "existing43"
                and r["group_abc"] != "C"
                or group == "same_body6"
                and r["group_abc"] == "C"
            )
        )
    }
    result = []
    visits = {}
    for item in items:
        ref, keys, *_ = item
        if ref in selected:
            record = selected[ref]
            require(visits.setdefault(record["visit_ref"], keys[:3]) == keys[:3], "visit_drift")
            result.append(item)
    require(
        len(set(visits.values())) == len(visits)
        and (len(result), len(visits)) == GROUPS[group]
        and len({x[0] for x in result}) == len(result),
        "matrix_mismatch",
    )
    return sorted(result)


def validate_plan(rows, original, matrix, group, policy):
    require(group in EXECUTABLE, "group_not_executable")
    locked = select(probe.scope(original), matrix, group)
    require(len(rows) == len(locked), "group_size")
    for row, (_, keys, source_key, epoch, gen) in zip(rows, locked, strict=True):
        case, kind = probe.identity(policy, keys[:3], keys[:3])
        pin = row["publication"]
        require(
            case
            and kind in ("clinical", "same")
            and tuple(row["keys"]) == (*case, keys[3])
            and tuple(row["native"]) == keys[:3]
            and (pin["source_key_hash"], pin["source_epoch"], pin["generation"])
            == (source_key, epoch, gen),
            "group_identity",
        )


def prepare(b, policy, items, *, new_binding):
    require(policy.target == "isolated", "isolated_only")
    for role in ("ingest", "cdm"):
        require_isolated_target(getattr(b, role), role)
    c = b.contracts[std.KIND]
    rows = []
    days = defaultdict(set)
    proof = {}
    with (
        std.locked_snapshot(b.ingest, "ingest", (), readonly=True) as iq,
        std.locked_snapshot(b.cdm, "cdm", (), readonly=True) as cq,
    ):
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        epoch = iq.fetchone()[0]
        for _, keys, key, pinned_epoch, generation in items:
            native = keys[:3]
            case, kind = probe.identity(policy, native, native)
            require(
                case and kind in ("clinical", "same") and pinned_epoch == epoch, "scope_identity"
            )
            cq.execute(
                "SELECT DISTINCT discharge_date FROM cdm.discharge_record "
                "WHERE (institute_id,patient_id,visit_id)=(%s,%s,%s) AND "
                "discharge_date IS NOT NULL",
                case,
            )
            dates = cq.fetchall()
            require(len(dates) == 1, "discharge_day")
            days[dates[0][0]].add(case)
            records = std._current_evidence(iq, c, native, require_complete=True)
            live = {d: r for d, (r, _) in records.items()}
            current = live.get(keys[3])
            require(
                current
                and current.source_key == key
                and current.generation == generation
                and current.action == "USABLE",
                "scope_changed",
            )
            mats = std.primary_store._collect(
                iq, cq, "clinical", std.KIND, native, c, exact_key=key
            )
            require(len(mats) == 1 and mats[0]["body"], "missing_material")
            m = mats[0]
            pub = m["publication"]
            cq.execute(
                "SELECT count(*) FROM sync_delivery.operation o JOIN "
                "sync_delivery.operation_item i USING(operation_id) WHERE o.source_epoch=%s "
                "AND o.interface_name=%s AND o.mapping_hash=%s AND o.queue_hash=%s "
                "AND i.source_key_hash=%s AND i.generation=%s",
                (
                    epoch,
                    c.spec.name,
                    pub["mapping_hash"],
                    std.digest([pub["mapping_hash"], pub["activation"]]),
                    key,
                    generation,
                ),
            )
            require(cq.fetchone() == (1,), "operation_changed")
            rows.append(
                {
                    "keys": [*case, keys[3]],
                    "native": native,
                    "publication": {k: pub[k] for k in PINS},
                    "body_sha256": sha256(m["body"].encode()).hexdigest(),
                    "visit_digest": std.digest(sorted(live.items())),
                }
            )
        for day, cases in days.items():
            found, _ = probe.anchors(iq, cq, epoch, day, cases, proofs=proof)
            require(found == cases, "anchor_unverified")
    for r in rows:
        r["anchor"] = proof[tuple(r["keys"][:3])]
    data = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    checksum = sha256(data).hexdigest()
    checks = recover(
        b, data, checksum, "preview", index_policy=policy if new_binding else None, fresh=True
    )
    return data, checksum, checks


def main():
    parser = argparse.ArgumentParser()
    for k in ("worker-config", "matrix", "scope", "out"):
        parser.add_argument("--" + k, required=True, type=Path)
    parser.add_argument("--group", choices=EXECUTABLE, required=True)
    args = parser.parse_args()
    try:
        require(
            os.geteuid() != 0
            and not args.out.exists()
            and args.out.parent.stat().st_mode & 0o077 == 0,
            "private_output",
        )
        items = select(
            probe.scope(_private_input(args.scope, "scope").read_bytes()),
            args.matrix.read_bytes(),
            args.group,
        )
        bindings = ControlRuntime.load(args.worker_config, role="worker").load_bindings()
        data, checksum, checks = prepare(
            bindings["clinical_primary_pilot"],
            bindings["daily_dual"].visit_index,
            items,
            new_binding=args.group == "index45",
        )
        with os.fdopen(os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(data)
        require(args.out.read_bytes() == data, "plan_readback")
        print(
            json.dumps(
                {"phase": "preview", "group": args.group, "sha256": checksum, "counts": checks}
            )
        )
    except Exception as exc:
        print(json.dumps({"blocked": type(exc).__name__}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
