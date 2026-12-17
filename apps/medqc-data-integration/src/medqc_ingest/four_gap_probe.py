"""仅核验历史清单的当前证据与既有处置，不重放、不访问 Clinical 源。"""

import argparse
import csv
import io
import json
import re
import sys
from collections import Counter
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from medqc_ingest import daily_dual as daily
from medqc_ingest import primary_store
from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.clinical_primary import KINDS, digest
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.delivery import contract_identity
from medqc_ingest.domain import IngestError
from medqc_ingest.surgery_standard_pending import _private_input, _readonly_sqlite

FIELDS = ("kind", *std.KEYS, "source_key_hash")


def family_peers(kind, doc, records, standard, ordinals, independent):
    """仅输出同住院同类的比较结果。相同前缀、正文或时间均不证明修订关系。"""
    family = std._family(doc)
    fields = ["record_time", "submit_time", "last_modified_time"]
    if kind == std.KIND:
        fields.extend(["surgery_begin_time", "surgery_end_time"])
    body = "surgery_process" if kind == std.KIND else "record_content"

    def values(key):
        original = records[key][1]
        return dict(zip(original["columns"], original["values"], strict=True))

    current = values(doc)

    def compare(other, field):
        a, b = (std.denormalize(row.get(field)) for row in (current, other))
        if not all(isinstance(x, str) and x.strip() for x in (a, b)):
            return "unknown"
        return "equal" if a == b else "different"

    peers = []
    for key in sorted(set(records) | standard):
        if key == doc or std._family(key) != family:
            continue
        peer = {"ordinal": None, "in_standard": key in standard, "lifecycle": "standard_only"}
        if key in records:
            rev = records[key][0]
            other = values(key)
            peer.update(
                ordinal=ordinals.get((kind, rev.source_key)),
                lifecycle=rev.action if rev.action in {"USABLE", "HOLD"} else "unknown",
                approved_delete_only=rev.reasons == ("IS_DELETED_APPROVED_HOLD",),
                body=compare(other, body),
                **{field: compare(other, field) for field in fields},
            )
        if kind == daily.KIND:
            peer["independent_pinned"] = key in independent
        peers.append(peer)
    return peers


def inspect_one(binding, kind, keys, key, *, versions=None, ordinals=None):
    require(kind in KINDS and len(keys) == 4, "probe_scope")
    contract = binding.contracts[kind]
    name = contract.spec.name
    result = {"kind": kind, "decision": "review", "reason": "unknown"}
    # 两个只读 RR 快照。任何证据漂移均停止推断，不以回执代替标准行。
    with (
        std.locked_snapshot(binding.ingest, "ingest", (), readonly=True) as iq,
        std.locked_snapshot(binding.cdm, "cdm", (), readonly=True) as q,
    ):
        for cursor in (iq, q):
            cursor.execute("SHOW transaction_read_only")
            require(cursor.fetchone() == ("on",), "probe_readonly")
        q.execute(f"SELECT count(*) FROM cdm.{kind} WHERE {std.WHERE_KEY}", keys)
        result["standard_rows"] = q.fetchone()[0]
        q.execute(
            "SELECT EXISTS (SELECT 1 FROM cdm.mr WHERE institute_id=%s "
            "AND patient_id=%s AND visit_id=%s)",
            keys[:3],
        )
        result["mr_present"] = q.fetchone()[0]
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        epoch = iq.fetchone()[0]
        iq.execute(
            "SELECT payload FROM cache_raw.source_record WHERE interface_name=%s "
            "AND source_key_hash=%s",
            (name, key),
        )
        rows = iq.fetchall()
        require(len(rows) == 1, "raw_not_unique")
        original = {k: rows[0][0][k] for k in std.KEYS}
        require(digest(original) == key and original["document_id"] == keys[3], "key_mismatch")
        native = tuple(original[k] for k in std.KEYS[:3])
        binding_rows = daily.binding_rows(q, keys[:3], native)
        if binding_rows != [(*keys[:3], *native)]:
            result["reason"] = "binding_conflict" if binding_rows else "binding_not_recorded"
            return result
        records = std._current_evidence(iq, contract, native, require_complete=True)
        require(keys[3] in records, "current_missing")
        revision = records[keys[3]][0]
        require(revision.source_key == key, "revision_key")
        if versions is not None:
            versions[(kind, key)] = (revision.generation, revision.pin)
        ref = primary_store._receipt(q, name, key)
        q.execute(
            "SELECT bootstrap_required FROM sync_delivery.contract WHERE interface_name=%s", (name,)
        )
        result.update(
            lifecycle=revision.action,
            receipt_current=bool(
                ref
                and ref[:3]
                == (
                    epoch,
                    revision.generation,
                    contract_identity(contract.spec, contract.spec.evidence_version),
                )
                and q.fetchone() == (False,)
            ),
        )
        if not result["receipt_current"]:
            result["reason"] = "receipt_inactive_or_generation_changed"
            return result
        owner = daily.OWNER if kind == daily.KIND else std._owner_table(kind)
        q.execute(f"SELECT row_stamp IS NOT NULL FROM {owner} WHERE {std.WHERE_KEY}", keys)
        owned = q.fetchone()
        result["owner"] = "missing" if not owned else ("active" if owned[0] else "tombstone")
        if kind == daily.KIND:
            q.execute(
                f"SELECT action,reason FROM {daily.AUDIT} WHERE {std.WHERE_KEY} "
                "AND source_epoch=%s AND source_key_hash=%s AND generation=%s AND pin=%s "
                "ORDER BY observed_at DESC LIMIT 1",
                (*keys, epoch, key, revision.generation, revision.pin),
            )
            audit = q.fetchone()
            if audit:
                result["recorded_daily"] = [safe_code(v) for v in audit]
        material = primary_store._collect(iq, q, "clinical", kind, native, contract, exact_key=key)
        require(
            len(material) == 1
            and material[0]["publication"]["row_hash"] == revision.pin
            and tuple(material[0]["native_key"]) == (*native, keys[3]),
            "material_unconfirmed",
        )
        result["material_verified"] = True
        # 此工具不重建当时的出院锚点、绑定快照或完整住院撤回次序。
        # 逐份判据用于定位标准化分支，不能转换成授权清单。
        result["body_present"] = bool((material[0]["body"] or "").strip())
        q.execute(
            f"SELECT document_id FROM cdm.{kind} WHERE institute_id=%s "
            "AND patient_id=%s AND visit_id=%s",
            keys[:3],
        )
        standard = {row[0] for row in q.fetchall() if row[0]}
        independent = (
            daily.read_identity(q, keys[:3], records)[0][keys[3]] if kind == daily.KIND else set()
        )
        result["family_peers"] = family_peers(
            kind, keys[3], records, standard, ordinals or {}, independent
        )
        if kind == daily.KIND:
            action, reason, _, _ = daily._current_result(
                iq,
                q,
                keys,
                native,
                contract,
                records,
                revision,
                daily.dedup._clinical_notes(records, {}),
                epoch,
                False,
                historical_format_review=False,
            )
        else:
            live = {doc: v[0] for doc, v in records.items()}
            blocked = std._revision_blocks(live, kind=kind)[0](keys[3], revision)
            if blocked:
                action, reason = "review", blocked
            elif not result["body_present"]:
                action, reason = "review", "empty"
            # 只读复核被前缀拦截遮住的归属、撤回和其他来源冲突。绝不放行。
            if not blocked or blocked == "ambiguous_revision":
                if not result["body_present"]:
                    result["additional_check"] = "empty"
                else:
                    values = std._values(material[0], std._has_record_datetime(q, kind), kind)
                    if kind == std.KIND:
                        values.update(
                            (field, std.denormalize(material[0]["native_fields"].get(field)))
                            for field in std.ENRICH_TEXT_FIELDS
                        )
                    diagnostic = {}
                    checked = std._sync_row(
                        q,
                        keys,
                        epoch,
                        key,
                        revision.generation,
                        values,
                        write=False,
                        kind=kind,
                        diagnostic=diagnostic,
                    )
                    check = diagnostic.get("reason", checked)
                    if blocked:
                        result["additional_check"] = (
                            "no_other_row_block" if checked == "would_insert" else safe_code(check)
                        )
                    else:
                        action, reason = checked, check
        result.update(decision=safe_code(action), reason=safe_code(reason))
        return result


def safe_code(value):
    return (
        value
        if isinstance(value, str) and re.fullmatch("[a-z_][a-z0-9_]{0,79}", value)
        else "unknown"
    )


def parse(raw):
    reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    require(tuple(next(reader)) == FIELDS, "scope_header")
    rows = []
    keys, hashes = set(), set()
    for row in reader:
        require(
            len(row) == 6
            and row[0] in KINDS
            and all(s.strip() for s in row)
            and re.fullmatch("[a-f0-9]{64}", row[-1]),
            "scope_row",
        )
        business, source = tuple(row[:-1]), (row[0], row[-1])
        require(business not in keys and source not in hashes, "scope_duplicate")
        keys.add(business)
        hashes.add(source)
        rows.append((row[0], tuple(row[1:5]), row[-1]))
    require(len(rows) == 50 and sum(r[0] == std.KIND for r in rows) >= 11, "scope_count")
    return rows


def ledger(path, rows, results, versions, number):
    # 旧版围术期按住院聚合，禁止把一组计数归给某一份。
    with closing(_readonly_sqlite(path)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        modern = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='document_outcome'"
        ).fetchone()
        for (kind, keys, key), out in zip(rows, results, strict=True):
            rec = db.execute(
                "SELECT state,payload,result FROM units WHERE phase='publish' AND unit_key=?",
                (kind + ":" + key,),
            ).fetchone()
            if not rec:
                continue
            state, payload, raw = rec
            entry = json.loads(payload)
            require(
                entry["kind"] == kind
                and entry["source_key"] == key
                and entry["keys"][3] == keys[3]
                and digest(dict(zip(std.KEYS, entry["keys"], strict=True))) == key,
                "ledger_identity",
            )
            pub = json.loads(raw or "{}")
            evidence = {"publish": safe_code(state), "readback": pub.get("readback") is True}
            evidence["ledger_ordinal"] = number
            current = versions.get((kind, key))
            evidence["same_version"] = (
                current == (pub.get("generation"), entry["pin"])
                if current and pub.get("generation") is not None
                else None
            )
            if modern:
                item = db.execute(
                    "SELECT action,reason FROM document_outcome WHERE kind=? "
                    "AND source_key_hash=? AND pin=?",
                    (kind, key, entry["pin"]),
                ).fetchone()
                if item:
                    evidence["document"] = [safe_code(v) for v in item]
            if kind == daily.KIND:
                unit = db.execute(
                    "SELECT state,result FROM units WHERE phase='daily_standard' AND unit_key=?",
                    (key,),
                ).fetchone()
            else:
                unit = db.execute(
                    "SELECT state,result FROM units WHERE phase=? AND unit_key=?",
                    (kind + "_standard", digest(keys[:3])),
                ).fetchone()
            evidence["standard"] = safe_code(unit[0]) if unit else "not_found"
            if unit:
                counts = json.loads(unit[1] or "{}")
                if kind == daily.KIND:
                    evidence["document"] = [safe_code(counts.get(k)) for k in ("action", "reason")]
                else:
                    evidence["case_counts_only"] = {
                        k: v
                        for k, v in counts.items()
                        if k
                        in {
                            "inserted",
                            "updated",
                            "unchanged",
                            "conflict",
                            "empty",
                            "held",
                            "revoked",
                            "unconfirmed",
                            "ambiguous_revision",
                            "possible_duplicate",
                            "review",
                            "fetched",
                        }
                        and type(v) is int
                    }
            out.setdefault("job_history", []).append(evidence)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-config", required=True, type=Path)
    parser.add_argument("--scope", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--ledger", type=Path, action="append", default=[])
    args = parser.parse_args()
    path = _private_input(args.scope, "scope_private")
    require(path.stat().st_size < 131072, "scope_size")
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == args.sha256, "scope_digest")
    rows = parse(raw)
    binding = ControlRuntime.load(args.worker_config, role="worker").load_bindings()[
        "clinical_primary_pilot"
    ]
    results = []
    versions = {}
    ordinals = {(kind, key): i for i, (kind, _, key) in enumerate(rows, 1)}
    for i, (kind, keys, key) in enumerate(rows, 1):
        try:
            out = inspect_one(binding, kind, keys, key, versions=versions, ordinals=ordinals)
        except IngestError as exc:
            out = {"kind": kind, "decision": "unconfirmed", "reason": safe_code(exc.location)}
        results.append(dict(ordinal=i, **out))
    for number, path in enumerate(args.ledger, 1):
        ledger(_private_input(path, "ledger_private"), rows, results, versions, number)
    print(
        json.dumps(
            {
                "count": len(results),
                "ledgers": len(args.ledger),
                "reasons": Counter(r["reason"] for r in results),
                "documents": results,
            }
        )
    )
    return int(any(r["decision"] == "unconfirmed" for r in results))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(
            json.dumps(
                {
                    "error": type(error).__name__,
                    "location": safe_code(getattr(error, "location", "")),
                }
            ),
            file=sys.stderr,
        )
        sys.exit(2)
