"""Clinical 三类共享标准表逐键预演。只读，手术另走 SF02。"""

from datetime import date
from pathlib import Path
import argparse
import json
import history_recovery as h
import sf02_readonly as proof
from medqc_ingest import surgery_standard as std, daily_dual as dual
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.domain import IngestError
from medqc_ingest.frozen_replay import require_isolated_target

KINDS = (dual.KIND, "presurg_summary", "postsurg_firstcourse_record")


def target_identity(kind, case, doc):
    # 使用正式机构映射后的完整目标主键。不同标准表允许相同键。
    h.need(kind in KINDS and case and len(case) == 3, "identity")
    identity = ("cdm", kind, *case, doc)
    h.need(all(type(k) is str and k.strip() for k in identity), "identity")
    return identity


def preview(i, q, b, kind, case, native, doc, day):
    h.need(kind in KINDS, "dedicated_adapter")
    keys = target_identity(kind, case, doc)[2:]
    h.need(case[1:] == native[1:], "identity")
    h.need(
        proof.binding_status(dual.binding_rows(q, case, native), case, native) == "unique",
        "binding",
    )
    contract = b.contracts[kind]
    epoch = h.one(i, "SELECT epoch::text FROM sync_delivery.identity")[0]
    active = h.one(
        q,
        "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required FROM sync_delivery.contract WHERE interface_name=%s",
        (contract.spec.name,),
    )
    h.need(
        active
        and active[0] == epoch
        and active[1] == h.contract_identity(contract.spec, contract.spec.evidence_version)
        and not active[3],
        "contract",
    )
    proofs = {}
    proof.anchors(i, q, epoch, day, {case}, proofs=proofs)
    h.need(case in proofs, "discharge_anchor")
    proof.dr.verify_anchor(i, q, case, proofs[case])
    th = h.digest(dict(zip(std.KEYS, keys, strict=True)))
    h.need(
        not h.one(
            q,
            "SELECT 1 FROM sync_delivery.receipt WHERE interface_name=%s AND target_key_hash=%s LIMIT 1",
            ("web." + kind, th),
        ),
        "web_receipt",
    )
    owner = dual.OWNER if kind == dual.KIND else std._owner_table(kind)
    present = h.one(q, f"SELECT 1 FROM cdm.{kind} WHERE {std.WHERE_KEY}", keys)
    owned = h.one(q, f"SELECT 1 FROM {owner} WHERE {std.WHERE_KEY}", keys)
    h.need(not present and not owned, "target_or_owner")
    records = std._current_evidence(i, contract, native, require_complete=True)
    h.need(doc in records, "missing_revision")
    rev = records[doc][0]
    h.need(rev.action == "USABLE", "lifecycle")
    if kind == dual.KIND:
        action, reason, pub, other = dual._current_result(
            i,
            q,
            keys,
            native,
            contract,
            records,
            rev,
            dual.dedup._clinical_notes(records, {}),
            epoch,
            False,
            historical_format_review=False,
        )
        h.need(action == "would_insert" and pub and not other, "daily_conflict")
    else:
        blocked, _ = std._revision_blocks({d: v[0] for d, v in records.items()}, kind=kind)
        h.need(not blocked(doc, rev), "family")
        materials = std.primary_store._collect(
            i, q, "clinical", kind, native, contract, exact_key=rev.source_key
        )
        h.need(len(materials) == 1, "material")
        m = materials[0]
        pub = m["publication"]
        h.need(
            tuple(m["native_key"]) == (*native, doc)
            and pub["generation"] == rev.generation
            and pub["row_hash"] == rev.pin
            and m["body"]
            and m["body"].strip(),
            "version_or_empty",
        )
        values = std._values(m, std._has_record_datetime(q, kind), kind)
        action = std._sync_row(
            q,
            keys,
            epoch,
            rev.source_key,
            rev.generation,
            values,
            write=False,
            insert_only=True,
            kind=kind,
        )
        h.need(action == "would_insert", "standard_conflict")
    return "candidate_only"


def inspect(b, policy, entries):
    h.need(
        policy.target == "isolated" and isinstance(entries, list) and 0 < len(entries) <= 500,
        "isolated_scope",
    )
    for role in ("ingest", "cdm"):
        require_isolated_target(getattr(b, role), role)
    result = []
    seen = set()
    for e in entries:
        h.need(
            set(e) == {"kind", "native", "document_id", "day"}
            and e["kind"] in KINDS
            and len(e["native"]) == 3,
            "format",
        )
        native = tuple(e["native"])
        case, _ = proof.identity(policy, native, native)
        doc = e["document_id"]
        ident = target_identity(e["kind"], case, doc)
        h.need(
            case and all(type(k) == str and k.strip() for k in ident) and ident not in seen,
            "identity",
        )
        seen.add(ident)
        try:
            with (
                std.locked_snapshot(b.ingest, "ingest", (), readonly=True) as i,
                std.locked_snapshot(b.cdm, "cdm", (), readonly=True) as q,
            ):
                result.append(
                    preview(i, q, b, e["kind"], case, native, doc, date.fromisoformat(e["day"]))
                )
        except (h.Block, IngestError) as err:
            result.append(str(err) if isinstance(err, h.Block) else "contract_evidence")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("worker-config", "scope", "report"):
        parser.add_argument("--" + arg, type=Path, required=True)
    a = parser.parse_args()
    try:
        bindings = ControlRuntime.load(a.worker_config, role="worker").load_bindings()
        rows = inspect(
            bindings["clinical_primary_pilot"],
            bindings["daily_dual"].visit_index,
            json.loads(h.protected(a.scope)),
        )
        h.save(a.report, h.canonical_json(dict(checks_only=True, results=rows)).encode())
        raise SystemExit(2 if set(rows) != {"candidate_only"} else 0)
    except Exception as err:
        print(type(err).__name__)
        raise SystemExit(1) from None
