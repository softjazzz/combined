"""仅用 RX01b 原运行时只读复核，禁止采集、生成执行计划或写入。"""

import argparse
import csv
import io
import json
import os
import re
import sys
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from medqc_ingest import daily_dual, primary_store
from medqc_ingest import discharge_roster as dr
from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.domain import IngestError
from medqc_ingest.surgery_standard_pending import _private_input

ORIGINAL = "f161dee39ba2e90472047e1dfbb6667db1718aa13434b3e17ca45dcfe882e1c5"
HEADER = [
    "record_ref",
    "visit_ref",
    "family_ref",
    "s_code",
    "source_current",
    "group_abc",
    "institute_id",
    "patient_id",
    "visit_id",
    "document_id",
    "source_key_hash",
    "source_epoch",
    "generation",
    "source_batch",
    "receipt_id",
    "operation_id",
    "material_present",
    "owner_present",
    "cdm_present",
    "discharge_present",
    "mr_present",
    "eligibility",
]


def scope(data):
    require(sha256(data).hexdigest() == ORIGINAL, "scope_hash")
    reader = csv.DictReader(io.StringIO(data.decode("utf8")), delimiter="\t")
    require(reader.fieldnames == HEADER, "header")
    rows = list(reader)
    require(
        len(rows) == 164
        and len({r["record_ref"] for r in rows}) == 164
        and len({r["source_key_hash"] for r in rows}) == 164,
        "scope_count",
    )
    keep = []
    for row in rows:
        if row["record_ref"] == "S016":
            continue
        require(
            re.fullmatch("S[0-9]{3}", row["record_ref"]) and row["s_code"] in ("S01", "S02"),
            "anonymous",
        )
        keep.append(
            (
                row["record_ref"],
                tuple(row[k] for k in std.KEYS),
                row["source_key_hash"],
                row["source_epoch"],
                int(row["generation"]),
            )
        )
    require(len(keep) == 163 and len({r[1][:3] for r in keep}) == 123, "scope_size")
    return keep


def anchors(iq, cq, epoch, day, allowed, *, proofs=None):
    # 只认原发布 scope_hash 可定位的单日成功批次，缺证不凭出院日期造锚点。
    iq.execute(
        "SELECT batch_id FROM sync_ops.sync_batch WHERE interface_name=%s "
        "AND status='succeeded' AND window_start AT TIME ZONE 'Asia/Shanghai'=%s::date "
        "AND window_end AT TIME ZONE 'Asia/Shanghai'=(%s::date+1) ORDER BY batch_id",
        (dr.INTERFACE, day, day),
    )
    found = set()
    stage = "no_day_batch"
    for (batch,) in iq.fetchall():
        if stage == "no_day_batch":
            stage = "no_scope_operation"
        h = dr.digest({"source_date": day.isoformat(), "batches": [batch]})
        cq.execute(
            "SELECT operation_id::text,selected,written FROM sync_delivery.operation "
            "WHERE interface_name=%s AND source_epoch=%s AND scope_hash=%s ORDER BY commit_order",
            (dr.INTERFACE, epoch, h),
        )
        for op, selected, written in cq.fetchall():
            if stage == "no_scope_operation":
                stage = "scope_drift"
            proof = {"operation": op, "batch": batch, "selected": selected, "written": written}
            try:
                discovered = dr.discover(iq, cq, day, proof, epoch)
                stage = "no_verified_case"
                for case, a in discovered.items():
                    if case in allowed and case not in found:
                        dr.verify_anchor(iq, cq, case, a)
                        found.add(case)
                        if proofs is not None:
                            proofs[case] = a
            except IngestError as e:
                if e.location != dr.DRIFT:
                    raise
    return found, stage


def identity(policy, listed, native):
    # 与 clinical_visit_index.binding_csv 一致，仅按明确配置转换机构，保留两段原始字符串。
    if native[0] != policy.clinical_institute:
        return None, "native_institute_mismatch"
    if native[1:] != listed[1:]:
        return None, "patient_or_visit_mismatch"
    case = (policy.business_institute, *native[1:])
    if listed == case:
        return case, "business" if case != native else "same"
    if listed == native:
        return case, "clinical"
    return None, "unrecognized_institute"


def binding_status(links, case, native):
    if not links:
        return "missing"
    if len(links) > 1:
        return "multiple"
    if tuple(links[0]) == (*case, *native):
        return "unique"
    return "conflict"


def explain_day(iq, cq, case, day):
    # 只解释当日出院证据失败的层级。绝不据此放宽 verify_anchor。
    iq.execute(
        "SELECT r.payload,r.row_hash,m.source_key_hash,m.generation "
        "FROM sync_delivery.membership m JOIN sync_delivery.revision r "
        "USING(interface_name,source_key_hash,generation) "
        "JOIN sync_ops.sync_batch b ON b.batch_id=m.batch_id AND b.interface_name=m.interface_name "
        "WHERE m.interface_name=%s AND m.source_date=%s AND b.status='succeeded' "
        "AND b.window_start AT TIME ZONE 'Asia/Shanghai'=%s::date "
        "AND b.window_end AT TIME ZONE 'Asia/Shanghai'=(%s::date+1) "
        "AND (r.payload->>'institute_id',r.payload->>'patient_id',r.payload->>'visit_id')="
        "(%s,%s,%s)",
        (dr.INTERFACE, day, day, day, *case),
    )
    reasons = set()
    for row in iq.fetchall():
        candidate = dr._candidate(*row, day)
        if isinstance(candidate, str):
            reasons.add(candidate)
            continue
        rec = primary_store._receipt(cq, dr.INTERFACE, row[2])
        if not rec:
            reasons.add("no_active_receipt")
        elif rec[1] != row[3]:
            reasons.add("generation_changed")
        elif rec[4] != candidate[0]["target_key_hash"]:
            reasons.add("target_hash_mismatch")
        else:
            cq.execute(
                "SELECT 1 FROM cdm.discharge_record WHERE "
                "(institute_id,patient_id,visit_id,document_id)=(%s,%s,%s,%s) "
                "AND discharge_date=%s",
                (*case, candidate[0]["document_id"], day),
            )
            reasons.add(
                "operation_or_scope_unverified" if cq.fetchone() else "discharge_document_changed"
            )
    return sorted(reasons or {"no_exact_day_member"})


def inspect(b, items, policy, *, index_source=None):
    c = b.contracts[std.KIND]
    name = c.spec.name
    results = []
    days = defaultdict(set)
    with (
        std.locked_snapshot(b.ingest, "ingest", (), readonly=True) as iq,
        std.locked_snapshot(b.cdm, "cdm", (), readonly=True) as cq,
    ):
        for q in (iq, cq):
            q.execute("SHOW transaction_read_only")
            require(q.fetchone() == ("on",), "readonly")
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        epoch = iq.fetchone()[0]
        for ref, keys, key, pinned_epoch, generation in items:
            item = {
                "ref": ref,
                "binding": "unknown",
                "life": "unknown",
                "operation": "unknown",
                "material": "unverified",
                "version": "unknown",
            }

            iq.execute(
                "SELECT payload FROM cache_raw.source_record WHERE interface_name=%s "
                "AND source_key_hash=%s",
                (name, key),
            )
            raw = iq.fetchall()
            require(len(raw) == 1, "raw_not_unique")
            payload = raw[0][0]
            native = tuple(payload[k] for k in std.KEYS[:3])
            require(payload["document_id"] == keys[3], "document_scope")
            case, item["scope_kind"] = identity(policy, keys[:3], native)
            results.append((case, item))
            item["legacy_binding"] = binding_status(
                daily_dual.binding_rows(cq, keys[:3], native), keys[:3], native
            )
            item["anchor_stage"] = "identity_unverified"
            if case is not None:
                item["binding"] = binding_status(
                    daily_dual.binding_rows(cq, case, native), case, native
                )
                cq.execute(
                    "SELECT DISTINCT discharge_date FROM cdm.discharge_record "
                    "WHERE (institute_id,patient_id,visit_id)=(%s,%s,%s) "
                    "AND discharge_date IS NOT NULL",
                    case,
                )
                dates = cq.fetchall()
                item["anchor_stage"] = "multiple_dates" if dates else "no_discharge_day"
                if len(dates) == 1:
                    days[dates[0][0]].add(case)
                    item["anchor_stage"] = "no_day_batch"
            receipt = primary_store._receipt(cq, name, key)
            if receipt:
                ep, g, mapping, activation, _ = receipt
                cq.execute(
                    "SELECT count(*) FROM sync_delivery.operation o "
                    "JOIN sync_delivery.operation_item i USING(operation_id) "
                    "WHERE o.source_epoch=%s AND o.interface_name=%s AND o.mapping_hash=%s "
                    "AND o.queue_hash=%s AND i.source_key_hash=%s AND i.generation=%s",
                    (ep, name, mapping, primary_store.digest([mapping, activation]), key, g),
                )
                n = cq.fetchone()[0]
                item["operation"] = "one" if n == 1 else ("multiple" if n else "none")
            try:
                rev, _ = std._current_evidence(iq, c, native, require_complete=True)[keys[3]]
                item["life"] = rev.action
                item["reasons"] = list(rev.reasons)
                if not (
                    receipt
                    and pinned_epoch == epoch == receipt[0]
                    and rev.source_key == key
                    and rev.generation == generation == receipt[1]
                ):
                    item["version"] = "drift"
                    continue
                item["version"] = "matched"
                materials = primary_store._collect(
                    iq, cq, "clinical", std.KIND, native, c, exact_key=key
                )
                if (
                    len(materials) == 1
                    and materials[0]["publication"]["row_hash"] == rev.pin
                    and tuple(materials[0]["native_key"]) == (*native, keys[3])
                ):
                    item["material"] = "verified"
            except IngestError as e:
                item["check_failed"] = (
                    e.location
                    if re.fullmatch("[a-z_0-9]{1,80}", e.location or "")
                    else "unverified"
                )
        valid = set()
        for day, cases in days.items():
            found, stage = anchors(iq, cq, epoch, day, cases)
            valid.update(found)
            failure = (
                {case: explain_day(iq, cq, case, day) for case in cases - found}
                if stage == "no_verified_case"
                else {}
            )
            for case, item in results:
                if case in failure:
                    item["anchor_detail"] = failure[case]
                if case in cases:
                    item["anchor_stage"] = "verified" if case in found else stage
        for case, item in results:
            item["anchor"] = "reconstructed" if case in valid else "unverified"
    pending = {
        case
        for case, r in results
        if case in valid
        and r["binding"] == "missing"
        and r["life"] == "USABLE"
        and r["material"] == "verified"
        and r["operation"] == "one"
        and r["version"] == "matched"
    }
    if index_source is not None and pending:
        from medqc_ingest.clinical_visit_index import binding_csv
        from medqc_ingest.daily_dual_runner import _parse_bindings

        raw = binding_csv(index_source, pending, policy)
        resolved, ambiguous = _parse_bindings(raw, sha256(raw).hexdigest())
        for case, r in results:
            if case in pending and r["binding"] == "missing":
                if case in ambiguous:
                    r["index"] = "ambiguous"
                elif resolved.get(case) == (policy.clinical_institute, *case[1:]):
                    r["index"] = "matched"
                else:
                    r["index"] = "missing"
    fields = ("binding", "life", "operation", "material", "version", "anchor")
    return {
        "plan_sha256": b.plan_hash,
        "mode": c.lifecycle_mode,
        "zero_approvals": [
            a for k, v, a, _ in c.lifecycle_approvals if k == "is_deleted" and v == '"0"'
        ],
        "documents": len(items),
        "visits": len({x[1][:3] for x in items}),
        "mapped_visits": len({case for case, _ in results if case is not None}),
        "case_diagnostics": {
            k: dict(Counter(r[k] for _, r in results))
            for k in ("scope_kind", "legacy_binding", "anchor_stage")
        },
        "binding_visits": {
            v: len({case for case, r in results if case and r["binding"] == v})
            for v in ("unique", "missing", "conflict", "multiple")
        },
        "anchored_visits": len(valid),
        "counts": {k: dict(Counter(r[k] for _, r in results)) for k in fields},
        "intersection_documents": sum(
            r["binding"] == "unique"
            and r["life"] == "USABLE"
            and r["operation"] == "one"
            and r["material"] == "verified"
            and r["version"] == "matched"
            and r["anchor"] == "reconstructed"
            for _, r in results
        ),
        "index_requested": index_source is not None,
        "index_visits": len(pending),
        "index_documents": dict(
            Counter(r.get("index", "not_checked") for case, r in results if case in pending)
        ),
        "index_matched_visits": len({case for case, r in results if r.get("index") == "matched"}),
        "checks_only": True,
        "rows": [r for _, r in results],
    }


def main():
    p = argparse.ArgumentParser()
    inputs = p.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--scope", type=Path)
    inputs.add_argument("--scope-stdin", action="store_true")
    p.add_argument("--worker-config", required=True, type=Path)
    p.add_argument("--visit-index-readonly", action="store_true")
    args = p.parse_args()
    stage = "scope"
    try:
        if args.scope_stdin:
            # 由已获准读取原件的运维会话重定向，只接收固定字节数并复用原始摘要校验。
            require(os.geteuid() != 0 and not sys.stdin.isatty(), "scope_identity")
            data = sys.stdin.buffer.read(46310)
            require(len(data) == 46309, "scope_size")
        else:
            data = _private_input(args.scope, "scope").read_bytes()
        rows = scope(data)
        stage = "binding"
        bindings = ControlRuntime.load(args.worker_config, role="worker").load_bindings()
        b = bindings["clinical_primary_pilot"]
        policy = bindings["daily_dual"].visit_index
        require(policy and policy.target == "formal", "policy")
        stage = "readonly"
        if args.visit_index_readonly:
            from dataclasses import replace

            files = bindings["daily_dual"]
            require(
                files.rx_source_user == "medqc_rx_reader"
                and files.rx_password_file
                and b.source.database == "clinical_data",
                "reader_required",
            )
            source = replace(
                b.source, user=files.rx_source_user, password_file=files.rx_password_file
            )
            print(json.dumps(inspect(b, rows, policy, index_source=source)))
        else:
            print(json.dumps(inspect(b, rows, policy)))
    except Exception as e:
        print(json.dumps({"blocked": stage, "error": type(e).__name__}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
