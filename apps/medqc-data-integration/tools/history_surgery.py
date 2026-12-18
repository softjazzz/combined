"""复用 SF02 全清单事务，固定组、绑定权限与既有标准行快照。"""

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import sf02_plan94 as sf
import history_recovery as h
from medqc_ingest import surgery_standard as std
from medqc_ingest.surgery_recovery import recover
from medqc_ingest.surgery_standard_single import AUDIT
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.frozen_replay import require_isolated_target


def freeze(q, rows):
    """既有标准行、owner 与手术回执逐列摘要。只豁免清单内完整业务键。"""
    targets = {tuple(r["keys"]) for r in rows}
    result = {}
    for table in ("cdm.surgery_record", std.OWNER, "sync_delivery.receipt"):
        receipt = table.endswith(".receipt")
        keys = (
            "source_epoch,interface_name,source_key_hash"
            if receipt
            else "institute_id,patient_id,visit_id,document_id"
        )
        condition = " WHERE interface_name='clinical.public.surgery_record'" if receipt else ""
        q.execute(f"SELECT {keys},to_jsonb(t) FROM {table} t" + condition + " ORDER BY " + keys)
        checksum = hashlib.sha256()
        count = 0
        for r in q:
            if not receipt and r[:-1] in targets:
                continue
            checksum.update(bytes.fromhex(h.digest(r[-1])))
            count += 1
        result[table] = [count, checksum.hexdigest()]
    return result


def approve(group, approval, sha):
    h.need(
        group in sf.EXECUTABLE
        and isinstance(approval, dict)
        and approval.get("group") == group
        and approval.get("sha256") == sha,
        "approval_scope",
    )
    refs = ["recovery"]
    if group == "index45":
        refs.append("binding")
    if group == "same_body6":
        refs.append("same_body")
    h.need(set(approval) == set(refs) | {"sha256", "group"}, "independent_approval")
    values = [approval[k] for k in refs]
    h.need(
        all(
            isinstance(v, str) and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{2,63}", v)
            for v in values
        )
        and len(set(values)) == len(values),
        "distinct_approval",
    )
    return "/".join(["HR1", group, sha, *values])


def guard_for(plan, mode, ref):
    def check(q, rows, stage):
        h.need(freeze(q, rows) == plan["protected"], "surgery_protected_drift")
        for r in rows:
            k = r["keys"]
            record = h.one(
                q,
                f"SELECT insert_ref,rollback_ref FROM {AUDIT} WHERE case_doc_hash=%s",
                (std.digest(k),),
            )
            if record:
                prefix = "HR1/" + plan["group"] + "/" + h.digest(plan) + "/"
                h.need(
                    record[0].startswith(prefix)
                    and record[1] is None
                    and (not ref or record[0] == ref),
                    "surgery_prior_action",
                )
            elif stage == "after" and mode not in ("dry-run", "inspect", "plan"):
                raise h.Block("missing_surgery_audit")
            else:
                from medqc_ingest.daily_dual import binding_rows

                if stage == "before":
                    case, native = tuple(k[:3]), tuple(r["native"])
                    links = binding_rows(q, case, native)
                    if plan["group"] == "index45":
                        h.need(links != [(*case, *native)], "binding_drift")
                for table in (std.OWNER, "cdm.surgery_record"):
                    h.need(
                        not h.one(
                            q,
                            "SELECT 1 FROM "
                            + table
                            + " WHERE (institute_id,patient_id,visit_id,document_id)=(%s,%s,%s,%s)",
                            tuple(k),
                        ),
                        "surgery_unowned",
                    )

    return check


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=h.MODES, nargs="?", default="inspect")
    for k in ("worker-config", "original", "matrix", "plan", "approval", "report"):
        p.add_argument("--" + k, type=Path, required=k not in ("approval", "plan"))
    p.add_argument("--group", choices=sf.EXECUTABLE, required=True)
    p.add_argument("--sha256")
    a = p.parse_args()
    h.need(os.geteuid() != 0 and not a.report.exists(), "session")
    bindings = ControlRuntime.load(a.worker_config, role="worker").load_bindings()
    b = bindings["clinical_primary_pilot"]
    policy = bindings["daily_dual"].visit_index
    h.need(policy.target == "isolated", "isolated")
    for role in ("ingest", "cdm"):
        require_isolated_target(getattr(b, role), role)
    h.need(
        b.source.host == "127.0.0.1"
        and b.source.port == 62996
        and b.source.database.startswith("medqc_sync_control_acceptance_20991101"),
        "source",
    )
    original = h.protected(a.original)
    matrix = a.matrix.read_bytes()
    group = a.group
    locked = sf.select(sf.probe.scope(original), matrix, group)
    h.need(not any(r[0] in {"S142", "S161", "S016"} for r in locked), "excluded")
    if a.mode in ("inspect", "plan"):
        data, _, counts = sf.prepare(b, policy, locked, new_binding=group == "index45")
        rows = json.loads(data)
        with std.locked_snapshot(b.cdm, "cdm", (), readonly=True) as q:
            plan = dict(
                format="surgery-history-v1", group=group, rows=rows, protected=freeze(q, rows)
            )
            guard_for(plan, a.mode, None)(q, rows, "before")
        if a.mode == "plan":
            h.need(a.plan, "plan")
            h.save(a.plan, h.canonical_json(plan).encode())
    else:
        data = h.protected(a.plan)
        plan = json.loads(data)
        h.need(
            plan["format"] == "surgery-history-v1"
            and plan["group"] == group
            and hashlib.sha256(data).hexdigest() == h.digest(plan) == a.sha256,
            "plan",
        )
        rows = plan["rows"]
        sf.validate_plan(rows, original, matrix, group, policy)
        phase = {"apply": "execute", "resume": "execute", "dry-run": "preview"}.get(
            a.mode, "readback"
        )
        ref = (
            approve(group, json.loads(h.protected(a.approval)), a.sha256)
            if phase == "execute"
            else None
        )
        payload = h.canonical_json(rows).encode()
        counts = recover(
            b,
            payload,
            hashlib.sha256(payload).hexdigest(),
            phase,
            ref,
            index_policy=policy if group == "index45" else None,
            guard=guard_for(plan, a.mode, ref),
        )
        if a.mode == "rollback-plan":
            counts["manual_dependency_review"] = len(rows)
    report = dict(
        group=group, sha256=h.digest(plan), mode=a.mode, counts=counts, protected=plan["protected"]
    )
    h.save(a.report, h.canonical_json(report).encode())
    print(json.dumps(report))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "reason": str(exc) if isinstance(exc, h.Block) else type(exc).__name__,
                }
            )
        )
        raise SystemExit(1) from None
