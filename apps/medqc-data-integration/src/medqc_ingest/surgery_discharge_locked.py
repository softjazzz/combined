"""按已冻结的 12 月 3 日六键清单，从本目标已验证的 Clinical 回执补写手术记录。"""

import argparse
import json
import re
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path

from medqc_ingest import clinical_roster as roster
from medqc_ingest import daily_dual_runner as runner
from medqc_ingest import discharge_roster
from medqc_ingest import surgery_standard as std
from medqc_ingest import surgery_standard_pending as pending
from medqc_ingest import surgery_standard_single as single
from medqc_ingest.clinical_daily import ClinicalPgSource, MemberScope, require
from medqc_ingest.clinical_primary import digest
from medqc_ingest.clinical_visit_index import binding_csv
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.delivery import contract_identity
from medqc_ingest.domain import IngestError, build_records
from medqc_ingest.frozen_replay import ClinicalFrozenSource, FrozenRows, require_isolated_target

SCOPE_SHA = "d181bcd93e37f4aa04f3767425cfb11bb8fc22a3efc528f008ed0eb3b273292d"
DAY = date(2026, 12, 3)
FIELDS = (
    "type",
    "business_institute",
    "patient_id",
    "visit_id",
    "document_id",
    "source_epoch",
    "source_key_hash",
    "generation",
    "activation",
    "surgery_process_len",
    "body_sha256",
    "row_stamp",
    "recalc_stamp",
    "receipts",
    "items",
    "formal_status",
)


@dataclass(frozen=True)
class Item:
    keys: tuple
    epoch: str
    key: str
    generation: int
    activation: int
    length: int
    body_sha: str
    stamp: str


def parse_scope(raw, expected):
    require(sha256(raw).hexdigest() == expected, "surgery_scope_hash")
    fields, records = roster._csv_rows(raw)
    require(tuple(fields) == FIELDS, "surgery_scope_headers")
    items = []
    for row in records:
        keys = roster._identity(row, FIELDS[1:5])
        require(
            all(
                re.fullmatch("[0-9a-f]{64}", row[k] or "")
                for k in ("source_key_hash", "body_sha256", "row_stamp")
            )
            and row["row_stamp"] == row["recalc_stamp"],
            "surgery_scope_stamp",
        )
        numbers = [row[k] for k in ("generation", "activation", "surgery_process_len")]
        require(
            all(v and v.isascii() and v.isdigit() and int(v) > 0 for v in numbers),
            "surgery_scope_numbers",
        )
        items.append(
            Item(
                keys,
                row["source_epoch"],
                row["source_key_hash"],
                *map(int, numbers),
                row["body_sha256"],
                row["row_stamp"],
            )
        )
    require(
        len(items) == len({i.keys for i in items}) == len({i.key for i in items}) == 6,
        "surgery_scope_count",
    )
    return items


def selected_items(raw, *, matched_four):
    items = parse_scope(raw, SCOPE_SHA)
    ordinals = [3, 4, 5, 6] if matched_four else list(range(1, len(items) + 1))
    return ordinals, [items[n - 1] for n in ordinals]


def frozen(db, item, native, day):
    rows = db.execute(
        "SELECT payload,state,result FROM units WHERE phase='publish' AND unit_key=?",
        (std.KIND + ":" + item.key,),
    ).fetchall()
    require(len(rows) == 1, "surgery_scope_frozen_member")
    raw, state, result = rows[0]
    entry, receipt = json.loads(raw), json.loads(result)
    keys = (*native, item.keys[-1])
    require(
        tuple(entry["keys"]) == keys
        and entry["kind"] == std.KIND
        and digest(dict(zip(std.KEYS, keys, strict=True))) == item.key == entry["source_key"]
        and state == "succeeded"
        and receipt["readback"] is True
        and receipt["generation"] == item.generation,
        "surgery_scope_member_identity",
    )
    row = db.execute(
        "SELECT anchor FROM discharge_roster_evidence WHERE case_hash=?", (digest(item.keys[:3]),)
    ).fetchone()
    require(row is not None, "surgery_scope_anchor_missing")
    anchor = json.loads(row[0])
    require(
        anchor["day"] == day.isoformat() and anchor["source_epoch"] == item.epoch,
        "surgery_scope_anchor_day",
    )
    return entry, state, receipt, anchor


def reconcile(binding, members, resolved, approval):
    contract = binding.contracts[std.KIND]
    ilocks, clocks = std.case_snapshot_locks(
        contract, [("extract:" + contract.spec.name, False)], True
    )
    counts = Counter()
    mapping = contract_identity(contract.spec, contract.spec.evidence_version)
    # 六份共用目标事务；任一份失配都会回滚本轮此前插入的标准行、归属与审计。
    with (
        std.locked_snapshot(binding.ingest, "ingest", ilocks, readonly=True) as iq,
        std.locked_snapshot(binding.cdm, "cdm", clocks, readonly=approval is None) as cq,
    ):
        require(not runner._binding_conflicts(cq, set(resolved), resolved), "surgery_scope_binding")
        with_time = std._has_record_datetime(cq)
        for item, (entry, state, receipt, anchor) in members:
            case, doc = item.keys[:3], item.keys[3]
            native = resolved[case]
            discharge_roster.verify_anchor(iq, cq, case, anchor)
            cq.execute(
                "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required "
                "FROM sync_delivery.contract WHERE interface_name=%s",
                (contract.spec.name,),
            )
            require(
                cq.fetchone() == (item.epoch, mapping, item.activation, False),
                "surgery_scope_contract",
            )
            live = {
                doc_id: evidence[0]
                for doc_id, evidence in std._current_evidence(
                    iq, contract, native, require_complete=True
                ).items()
            }
            current = live.get(doc)
            require(current is not None, "surgery_scope_target_revision_missing")
            require(
                (current.source_key, current.generation, current.pin)
                == (item.key, item.generation, entry["pin"]),
                "surgery_scope_target_revision",
            )
            blocked, _ = std._revision_blocks(live, kind=std.KIND)
            reason, values, pub = std._member_values(
                iq,
                cq,
                native,
                contract,
                entry,
                state,
                receipt,
                current,
                blocked(doc, current),
                with_time,
                fill_available=True,
            )
            require(
                reason == "usable" and pub and values and pub["mapping_hash"] == mapping,
                "surgery_scope_not_usable",
            )
            body = values["surgery_process"]
            require(
                (pub["source_epoch"], pub["generation"], pub["activation"], pub["source_key_hash"])
                == (item.epoch, item.generation, item.activation, item.key)
                and (len(body), sha256(body.encode()).hexdigest()) == (item.length, item.body_sha),
                "surgery_scope_target_evidence",
            )
            action = pending._write_member(cq, item.keys, pub, values, item.body_sha, approval)
            require(
                action
                in ({"unchanged", "inserted"} if approval else {"unchanged", "would_insert"}),
                "surgery_scope_action_conflict",
            )
            if action != "would_insert":
                require(
                    single._owner(cq, item.keys, lock=False)
                    == (item.key, item.epoch, item.generation, item.stamp),
                    "surgery_scope_owner_stamp",
                )
            counts[action] += 1
    return dict(counts)


def member_scope(binding, entry, day):
    contract = binding.contracts[std.KIND]
    source = binding.source
    keys = tuple(entry["keys"])
    return MemberScope(
        (keys[:3],),
        day,
        contract.digest,
        "MANUAL_MEMBER_DELIVERY",
        True,
        1,
        (source.host, source.port, source.database),
        keys[3],
        entry["pin"],
        SCOPE_SHA,
    )


def pinned_source(binding, item, entry, day):
    contract = binding.contracts[std.KIND]
    scope = member_scope(binding, entry, day)
    reader = ClinicalPgSource(
        binding.source, contract, scope, roster.manual_members._OfflineAudit()
    )
    try:
        reader.open()
        reader.query(contract.spec, [day.isoformat()])
        records = build_records(contract.spec.source_columns, reader.fetchmany(1), std.KEYS)
        require(len(records) == 1 and not reader.fetchmany(1), "surgery_scope_source_count")
    finally:
        reader.close()
    record = records[0]
    original = json.loads(record.payload["source_payload"])
    require(
        contract.lifecycle_admission(original)["action"] == "USABLE", "surgery_scope_source_hold"
    )
    body = record.payload["surgery_process"]
    require(
        record.source_key_hash == item.key
        and isinstance(body, str)
        and (len(body), sha256(body.encode()).hexdigest()) == (item.length, item.body_sha),
        "surgery_scope_source_body",
    )
    return dict(entry, values=original["values"], baseline=None)


def same_instant(a, b):
    if not all(isinstance(v, dict) and v.get("$type") == "datetime" for v in (a, b)):
        return False
    left, right = (datetime.fromisoformat(v["iso"]) for v in (a, b))
    return left.utcoffset() is not None and right.utcoffset() is not None and left == right


@dataclass(frozen=True, kw_only=True)
class _DiagnosticScope(MemberScope):
    item: Item
    columns: tuple
    values: tuple
    frozen_payload: dict
    report: dict

    def verify(self, payload, row_hash):
        original = json.loads(payload["source_payload"])
        require(tuple(original["columns"]) == self.columns, "surgery_scope_diagnostic_columns")
        changed = []
        equal_instants = []
        for column, before, now in zip(self.columns, self.values, original["values"], strict=True):
            if digest(before) != digest(now):
                changed.append(column)
                if same_instant(before, now):
                    equal_instants.append(column)
        body = payload["surgery_process"]
        self.report.update(
            keys_match=tuple(payload[k] for k in std.KEYS)
            == (*self.native_cases[0], self.document_id),
            pin_match=row_hash == self.row_hash,
            body_match=isinstance(body, str)
            and len(body) == self.item.length
            and sha256(body.encode()).hexdigest() == self.item.body_sha,
            changed_columns=changed,
            changed_projection_fields=[
                k
                for k in self.frozen_payload
                if k != "source_payload" and digest(self.frozen_payload[k]) != digest(payload[k])
            ],
            same_instant_columns=equal_instants,
        )
        super().verify(payload, row_hash)


def diagnose_source(binding, members, day):
    contract = binding.contracts[std.KIND]
    audit = roster.manual_members._OfflineAudit()
    reports = []
    for ordinal, (item, (entry, _, _, _)) in enumerate(members, 1):
        row = {"ordinal": ordinal}
        reports.append(row)
        try:
            scope = member_scope(binding, entry, day)
            values = tuple(entry["values"])
            snapshot = FrozenRows(contract.columns, (values,), SCOPE_SHA, "roster")
            with closing(ClinicalFrozenSource(snapshot, contract, scope, audit)) as offline:
                offline.open()
                offline.query(contract.spec, [day.isoformat()])
                archived = build_records(
                    contract.spec.source_columns, offline.fetchmany(2), std.KEYS
                )
                require(len(archived) == 1, "surgery_scope_frozen_count")
            row["frozen_pin_verified"] = True
            observed = _DiagnosticScope(
                **vars(scope),
                item=item,
                columns=tuple(contract.columns),
                values=values,
                frozen_payload=archived[0].payload,
                report=row,
            )
            with closing(ClinicalPgSource(binding.source, contract, observed, audit)) as reader:
                reader.open()
                reader.query(contract.spec, [day.isoformat()])
                # Two rows expose non-uniqueness before comparing the first one's hash.
                reader.fetchmany(2)
            row["status"] = "matched" if row["body_match"] else "scope_body_mismatch"
        except IngestError as error:
            row["status"] = error.location
            if not row.get("frozen_pin_verified"):
                row["stage"] = "frozen"
            else:
                row["stage"] = "live"
    return reports


def prepare_delivery(binding, item, frozen_member, resolved, day):
    entry, _, _, anchor = frozen_member
    contract = binding.contracts[std.KIND]
    interface = contract.spec.name
    case = item.keys[:3]
    entry = pinned_source(binding, item, entry, day)
    with (
        closing(roster._transaction(binding.ingest, readonly=True)) as ingest,
        closing(roster._transaction(binding.cdm, readonly=True)) as cdm,
        ingest.cursor() as iq,
        cdm.cursor() as cq,
    ):
        discharge_roster.verify_anchor(iq, cq, case, anchor)
        require(not runner._binding_conflicts(cq, {case}, resolved), "surgery_scope_binding")
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        require(iq.fetchone() == (item.epoch,), "surgery_scope_epoch")
        cq.execute(
            "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required "
            "FROM sync_delivery.contract WHERE interface_name=%s",
            (interface,),
        )
        require(
            cq.fetchone()
            == (
                item.epoch,
                contract_identity(contract.spec, contract.spec.evidence_version),
                item.activation,
                False,
            ),
            "surgery_scope_contract",
        )
        live = {
            doc: pair[0]
            for doc, pair in std._current_evidence(
                iq, contract, resolved[case], require_complete=True
            ).items()
        }
        current = live.get(item.keys[3])
        require(
            current is None or (current.source_key, current.pin) == (item.key, entry["pin"]),
            "surgery_scope_target_revision",
        )
        # Include the proposed member when evaluating sibling/HOLD rules before publication.
        proposed = current or std.CurrentRevision(0, item.key, entry["pin"], "USABLE", ())
        live[item.keys[3]] = proposed
        block, _ = std._revision_blocks(live, kind=std.KIND)
        require(not block(item.keys[3], proposed), "surgery_scope_revision_blocked")
        materials = std.primary_store._collect(
            iq, cq, "clinical", std.KIND, resolved[case], contract, exact_key=item.key
        )
        if materials:
            pub = materials[0]["publication"]
            require(
                current
                and pub["row_hash"] == entry["pin"]
                and pub["generation"] == current.generation,
                "surgery_scope_target_revision",
            )
            receipt = {"generation": current.generation, "readback": True}
            return replace(item, generation=current.generation), (
                entry,
                "succeeded",
                receipt,
                anchor,
            )
        cq.execute(
            "SELECT 1 FROM sync_delivery.receipt WHERE interface_name=%s AND source_key_hash=%s",
            (interface, item.key),
        )
        require(cq.fetchone() is None, "surgery_scope_stale_receipt")
        cq.execute(f"SELECT 1 FROM cdm.surgery_record WHERE {std.WHERE_KEY}", item.keys)
        require(
            cq.fetchone() is None and single._owner(cq, item.keys, lock=False) is None,
            "surgery_scope_existing_target",
        )
    return item, (entry, "pending", {}, anchor)


def collect_and_reconcile(binding, members, resolved, approval, day):
    prepared = [prepare_delivery(binding, item, member, resolved, day) for item, member in members]
    counts = Counter()
    for item, member in prepared:
        if member[1] == "pending":
            counts["would_publish"] += 1
        else:
            counts.update(reconcile(binding, [(item, member)], resolved, None))
    if approval is None:
        return dict(counts)
    target_members = []
    publish = roster.publish_worker(binding, day, SCOPE_SHA)
    for item, (entry, state, receipt, anchor) in prepared:
        if state == "pending":
            state, receipt = publish(item.key, entry)
            require(
                state == "succeeded"
                and receipt["readback"] is True
                and receipt["selected"] == receipt["written"] == 1,
                "surgery_scope_publish_readback",
            )
            item = replace(item, generation=receipt["generation"])
        target_members.append((item, (entry, state, receipt, anchor)))
    return reconcile(binding, target_members, resolved, approval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-config", type=Path, required=True)
    parser.add_argument("--scope", type=Path, required=True)
    parser.add_argument("--isolated-ledger", type=Path, required=True)
    parser.add_argument("--target", choices=["formal", "isolated"], required=True)
    parser.add_argument(
        "--collect-missing",
        action="store_true",
        help="核对六个 Clinical 原生四键；配合 --execute 定向发布并补写",
    )
    parser.add_argument(
        "--diagnose-source", action="store_true", help="只读逐键比较冻结载荷与当前 Clinical 源"
    )
    parser.add_argument(
        "--matched-four",
        action="store_true",
        help="仅处理原 SHA 锁定清单的第 3–6 行，须配合 --collect-missing",
    )
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--approval-ref")
    args = parser.parse_args(argv)
    try:
        require(
            (
                args.execute
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", args.approval_ref or "")
            )
            or (not args.execute and args.approval_ref is None),
            "surgery_scope_approval",
        )
        require(
            not args.diagnose_source
            or not (args.execute or args.collect_missing or args.approval_ref),
            "surgery_scope_diagnose_readonly",
        )
        scope = pending._private_input(args.scope, "surgery_scope_file")
        require(scope.stat().st_size <= 65536, "surgery_scope_size")
        require(not args.matched_four or args.collect_missing, "surgery_scope_subset_mode")
        ordinals, items = selected_items(scope.read_bytes(), matched_four=args.matched_four)
        ledger = pending._private_input(args.isolated_ledger, "surgery_scope_ledger")
        runtime = ControlRuntime.load(args.worker_config, role="worker")
        bindings = runtime.load_bindings()
        binding = bindings["clinical_primary_pilot"]
        policy = bindings["daily_dual"].visit_index
        require(policy and policy.target == args.target, "surgery_scope_binding_target")
        for role in ("ingest", "cdm"):
            settings = getattr(binding, role)
            if args.target == "formal":
                single._endpoint(settings, role)
            else:
                require_isolated_target(settings, role)
            require(settings.user == "medqc_sync", "surgery_scope_role")
        cases = {item.keys[:3] for item in items}
        raw = binding_csv(binding.source, cases, policy)
        resolved, ambiguous = runner._parse_bindings(raw, sha256(raw).hexdigest())
        require(set(resolved) == cases and not ambiguous, "surgery_scope_visit_binding")
        with closing(pending._readonly_sqlite(ledger)) as db:
            db.execute("BEGIN")
            members = [(i, frozen(db, i, resolved[i.keys[:3]], DAY)) for i in items]
        if args.diagnose_source:
            reports = diagnose_source(binding, members, DAY)
            print(json.dumps({"target": args.target, "scope_sha256": SCOPE_SHA, "rows": reports}))
            return 0 if all(r["status"] == "matched" for r in reports) else 1
        if args.collect_missing:
            actions = collect_and_reconcile(binding, members, resolved, args.approval_ref, DAY)
            print(
                json.dumps(
                    {
                        "target": args.target,
                        "scope_sha256": SCOPE_SHA,
                        "count": len(items),
                        "ordinals": ordinals,
                        "actions": actions,
                    }
                )
            )
            return 0
        preview = Counter()
        blocked = []
        for ordinal, member in enumerate(members, start=1):
            try:
                preview.update(reconcile(binding, [member], resolved, None))
            except IngestError as error:
                blocked.append({"ordinal": ordinal, "reason": error.location})
        if blocked:
            print(json.dumps({"scope_sha256": SCOPE_SHA, "preview": preview, "blocked": blocked}))
            return 1
        actions = (
            reconcile(binding, members, resolved, args.approval_ref) if args.execute else preview
        )
        print(
            json.dumps(
                {"target": args.target, "scope_sha256": SCOPE_SHA, "count": 6, "actions": actions}
            )
        )
        return 0
    except (ControlError, IngestError) as error:
        print(json.dumps({"error": error.location}))
        return 1
    except Exception as error:
        code = getattr(error, "sqlstate", None) or getattr(error, "pgcode", None)
        print(
            json.dumps(
                {
                    "error": "surgery_scope_failure",
                    "type": type(error).__name__,
                    "sqlstate": code
                    if isinstance(code, str) and re.fullmatch("[0-9A-Z]{5}", code)
                    else None,
                }
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
