"""仅隔离库。全清单共用目标事务，只恢复冻结完整键，不采集、不重发。"""

import argparse
import json
from collections import Counter
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from medqc_ingest import daily_dual, discharge_roster
from medqc_ingest import surgery_standard as std
from medqc_ingest import surgery_standard_pending as pending
from medqc_ingest.clinical_daily import ErrorKind, _connect, normalize, require
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.delivery import contract_identity
from medqc_ingest.frozen_replay import require_isolated_target

PINS = (
    "source_epoch",
    "source_key_hash",
    "row_hash",
    "generation",
    "mapping_hash",
    "activation",
    "operation_id",
)


def recover(
    binding, path, expected, phase, approval=None, *, index_policy=None, fresh=False, guard=None
):
    for role in ("ingest", "cdm"):
        require_isolated_target(getattr(binding, role), role)
    require(
        phase in ("preview", "execute", "readback")
        and (bool(approval and approval.strip()) if phase == "execute" else approval is None),
        "invalid_phase",
    )
    if guard is not None:
        require(isinstance(path, bytes) and not fresh, "guard_input")
        data = path
    elif fresh:
        require(phase == "preview" and isinstance(path, bytes), "preview_only")
        data = path
    else:
        data = pending._private_input(path, "private_scope").read_bytes()
    require(sha256(data).hexdigest() == expected, "scope_hash")
    rows = json.loads(data)
    require(isinstance(rows, list) and 0 < len(rows) <= 45, "scope_size")
    seen = set()
    sources = set()
    contract = binding.contracts[std.KIND]
    il, cl = std.case_snapshot_locks(contract, [("extract:" + contract.spec.name, False)], True)
    counts = Counter()
    source = binding.source
    require(
        source.host == "127.0.0.1"
        and source.port == 62996
        and source.database.startswith("medqc_sync_control_acceptance_20991101"),
        "isolated_source",
    )
    resolved = {}
    planned = set()
    if index_policy is not None:
        from medqc_ingest.clinical_visit_index import binding_csv
        from medqc_ingest.daily_dual_runner import _parse_bindings

        require(index_policy.target == "isolated", "index_target")
        cases = {tuple(row["keys"][:3]) for row in rows}
        require(
            all(
                len(case) == 3
                and case[0] == index_policy.business_institute
                and all(isinstance(k, str) and k.strip() for k in case)
                for case in cases
            ),
            "index_scope",
        )
        raw = binding_csv(source, cases, index_policy)
        resolved, ambiguous = _parse_bindings(raw, sha256(raw).hexdigest())
        require(not ambiguous and set(resolved) == cases, "index_incomplete")
    with (
        closing(_connect(source, ErrorKind.SOURCE_CONNECT, "serial_verify", readonly=True)) as conn,
        conn.cursor() as sq,
        std.locked_snapshot(binding.ingest, "ingest", il, readonly=True) as iq,
        std.locked_snapshot(binding.cdm, "cdm", cl, readonly=approval is None) as cq,
    ):
        sq.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        sq.execute("SET LOCAL statement_timeout='15s'")
        if guard is not None:
            if approval:
                cq.execute(
                    "LOCK TABLE cdm.surgery_record," + std.OWNER + ",sync_delivery.receipt "
                    "IN SHARE ROW EXCLUSIVE MODE NOWAIT"
                )
            guard(cq, rows, "before")
        with_time = std._has_record_datetime(cq)
        for row in rows:
            require(
                set(row)
                == {"keys", "native", "anchor", "publication", "body_sha256", "visit_digest"}
                and isinstance(row["keys"], list)
                and isinstance(row["native"], list),
                "scope_format",
            )
            keys, native = tuple(row["keys"]), tuple(row["native"])
            require(
                len(keys) == 4
                and len(native) == 3
                and all(isinstance(v, str) and v.strip() for v in keys + native),
                "identity",
            )
            case, doc = keys[:3], keys[3]
            pin = row["publication"]
            require(keys not in seen and pin["source_key_hash"] not in sources, "duplicate_scope")
            seen.add(keys)
            sources.add(pin["source_key_hash"])
            links = daily_dual.binding_rows(cq, case, native)
            if index_policy is not None:
                require(resolved.get(case) == native, "index_identity")
            if fresh:
                require(not links if index_policy is not None else bool(links), "binding_changed")
            if not links:
                require(index_policy is not None and phase != "readback", "missing_binding")
                # 同一临床源快照内复核索引，避免生成绑定后恰好发生漂移。
                sq.execute(
                    "SELECT 1 FROM cache.clinical_patient_visit_cache_data "
                    "WHERE (institute_id,patient_id,visit_id)=(%s,%s,%s) LIMIT 1",
                    native,
                )
                require(sq.fetchone() == (1,), "index_drift")
            else:
                require(links == [(*case, *native)], "binding_conflict")
            discharge_roster.verify_anchor(iq, cq, case, row["anchor"])
            require(
                row["anchor"]["source_epoch"] == pin["source_epoch"]
                and pin["mapping_hash"]
                == contract_identity(contract.spec, contract.spec.evidence_version),
                "scope_contract",
            )
            evidence = std._current_evidence(iq, contract, native, require_complete=True)
            # 防止源端已变但 raw、材料和回执仍相互吻合。仅查本次住院，额外兄弟也算漂移。
            columns = ",".join('"' + name.replace('"', '""') + '"' for name in contract.columns)
            sq.execute(
                f"SELECT {columns} FROM public.surgery_record WHERE "
                "(institute_id,patient_id,visit_id)=(%s,%s,%s) LIMIT 20001",
                native,
            )
            current = sorted(std.digest([normalize(v) for v in record]) for record in sq.fetchall())
            frozen = sorted(std.digest(raw["values"]) for _, raw in evidence.values())
            require(current == frozen, "serial_refreeze_required")
            live, bodies, windows = std.serial_inputs(evidence, contract)
            require(std.digest(sorted(live.items())) == row["visit_digest"], "visit_drift")
            rev = live.get(doc)
            require(
                rev
                and rev.action == "USABLE"
                and not std._revision_blocks(live, serial_bodies=bodies, windows=windows)[0](
                    doc, rev
                ),
                "scope_review",
            )
            versions = std.primary_store._collect(
                iq, cq, "clinical", std.KIND, native, contract, exact_key=rev.source_key
            )
            require(len(versions) == 1, "delivery")
            material = versions[0]
            pub = material["publication"]
            require(
                tuple(material["native_key"]) == (*native, doc)
                and {k: pub[k] for k in PINS} == pin
                and (rev.source_key, rev.pin, rev.generation)
                == (pub["source_key_hash"], pub["row_hash"], pub["generation"]),
                "version",
            )
            values = std._values(material, with_time)
            values.update(
                (k, std.denormalize(material["native_fields"].get(k)))
                for k in std.ENRICH_TEXT_FIELDS
            )
            body = values["surgery_process"]
            require(
                body
                and body.strip()
                and body == bodies[doc]
                and sha256(body.encode()).hexdigest() == row["body_sha256"],
                "body",
            )
            action = pending._write_member(
                cq, keys, pub, values, row["body_sha256"], approval, peers=live
            )
            require(
                action
                in {
                    "preview": {"would_insert", "unchanged"},
                    "execute": {"inserted", "unchanged"},
                    "readback": {"unchanged"},
                }[phase],
                "blocked",
            )
            if not links:
                # 只为本事务新插入的标准记录建绑定。后续任一失败整批回滚。
                require(action in {"inserted", "would_insert"}, "binding_without_insert")
                daily_dual.bind_case(cq, case, native, execute=phase == "execute")
                planned.add(case)
            if fresh:
                require(phase == "preview" and action == "would_insert", "target_changed")
            counts[action] += 1
        if guard is not None:
            guard(cq, rows, "after")
        if planned:
            counts["bound_visits" if phase == "execute" else "would_bind_visits"] = len(planned)
    return dict(counts)


def group_approval(group, phase, approval, extra):
    import re

    def valid(value):
        return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", value)

    if phase != "execute":
        require(approval is None and extra is None, "unexpected_approval")
        return None
    require(valid(approval), "approval")
    if group == "same_body6":
        require(valid(extra) and extra != approval, "separate_approval")
        return approval + "/" + extra
    require(extra is None, "unexpected_approval")
    return approval


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--worker-config", required=True, type=Path)
    p.add_argument("--scope", required=True, type=Path)
    p.add_argument("--sha256", required=True)
    p.add_argument("--phase", choices=("preview", "execute", "readback"), default="preview")
    p.add_argument("--approval-ref")
    from sf02_plan94 import EXECUTABLE, validate_plan

    p.add_argument("--group", choices=EXECUTABLE, required=True)
    p.add_argument("--original", type=Path, required=True)
    p.add_argument("--matrix", type=Path, required=True)
    p.add_argument("--same-body-approval")
    a = p.parse_args()
    try:
        b = ControlRuntime.load(a.worker_config, role="worker").load_bindings()
        require(b["daily_dual"].visit_index.target == "isolated", "isolated_only")
        data = pending._private_input(a.scope, "private_scope").read_bytes()
        require(sha256(data).hexdigest() == a.sha256, "scope_hash")
        validate_plan(
            json.loads(data),
            pending._private_input(a.original, "original").read_bytes(),
            a.matrix.read_bytes(),
            a.group,
            b["daily_dual"].visit_index,
        )
        a.approval_ref = group_approval(a.group, a.phase, a.approval_ref, a.same_body_approval)
        print(
            json.dumps(
                recover(
                    b["clinical_primary_pilot"],
                    a.scope,
                    a.sha256,
                    a.phase,
                    a.approval_ref,
                    index_policy=b["daily_dual"].visit_index if a.group == "index45" else None,
                )
            )
        )
    except Exception:
        print('{"error":"recovery_blocked"}')
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
