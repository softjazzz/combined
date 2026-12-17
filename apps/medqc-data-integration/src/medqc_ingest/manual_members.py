"""限定清单手动投递。只读校验为默认模式，不注册调度任务。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from medqc_ingest import primary_store
from medqc_ingest.clinical_daily import KEYS, ClinicalScope, MemberScope, publish_clinical, require
from medqc_ingest.clinical_primary import KINDS
from medqc_ingest.control.primary_pilot import load_binding
from medqc_ingest.daily_reconcile import _transaction
from medqc_ingest.domain import IngestError, build_records, canonical_json, sha256_hex
from medqc_ingest.frozen_replay import ClinicalFrozenSource, FrozenRows

ROSTER = "8bbdd7512153efbede4017b0bb59c10b732e7a165d4ed9baf5696639c1e48fe4"
PLAN = "e7b757141dfb3bb0d6683add73f5e091fdbce1bdd6fe2fdc05dc931edd0cc2ba"
ALIASES = dict(zip(("日常病程", "术前小结", "手术记录", "术后首次病程"), KINDS, strict=True))
COUNTS = dict(zip(KINDS, (183, 131, 129, 1), strict=True))


def load_members(roster, evidence, evidence_sha, *, frozen_mode=False):
    require(hashlib.sha256(roster).hexdigest() == ROSTER, "member_roster_hash")
    require(hashlib.sha256(evidence).hexdigest() == evidence_sha, "member_evidence_hash")
    proof = json.loads(evidence)
    fields = proof["csv_fields"]
    required = ("kind", *KEYS, "source_version")
    require(set(fields) == set(required), "member_csv_mapping")
    reader = csv.DictReader(io.StringIO(roster.decode("utf-8-sig"), newline=""))
    headers = reader.fieldnames or []
    require(
        len(headers) == len(set(headers)) and set(fields.values()) <= set(headers),
        "member_csv_headers",
    )
    hash_column = proof.get("row_hash_column")
    require(
        frozen_mode
        or (
            (hash_column in headers and "row_hashes" not in proof)
            if hash_column
            else isinstance(proof.get("row_hashes"), dict)
        ),
        "member_pin_format",
    )
    members = []
    seen = set()
    for row in reader:
        kind, *keys, version = [row[fields[k]] for k in required]
        kind = kind.removeprefix("clinical.public.")
        kind = ALIASES.get(kind, kind)
        if frozen_mode and keys[0] == "机构号":
            original = sha256_hex(canonical_json([kind, *keys, version]))
            keys[0] = proof.get("institute_by_member", {}).get(original)
        require(
            kind in KINDS and all(isinstance(v, str) and v.strip() for v in (*keys, version)),
            "member_identity",
        )
        identity = (kind, *keys)
        require(identity not in seen, "member_duplicate")
        seen.add(identity)
        fingerprint = sha256_hex(canonical_json([*identity, version]))
        if frozen_mode:
            members.append((kind, tuple(keys), version))
            continue
        pin = row[hash_column] if hash_column else proof["row_hashes"].get(fingerprint)
        require(isinstance(pin, str) and re.fullmatch("[0-9a-f]{64}", pin), "member_pin_missing")
        members.append((kind, tuple(keys), pin))
    require(
        (frozen_mode or hash_column or len(proof["row_hashes"]) == len(members))
        and Counter(m[0] for m in members) == COUNTS
        and len({m[1][:3] for m in members}) == 176,
        "member_roster_totals",
    )
    return members


class _OfflineAudit:
    def capture_metadata(self, *_):
        pass

    def observe(self, _):
        pass

    def complete(self):
        pass


def bind_frozen(members, data, checksum, contracts, source, day):
    require(hashlib.sha256(data).hexdigest() == checksum, "member_frozen_hash")
    wanted = {(kind, keys, version) for kind, keys, version in members}
    found = {}
    for line in data.decode("utf-8-sig").splitlines():
        item = json.loads(line)
        kind = item["kind"]
        require(kind in contracts, "member_frozen_kind")
        contract = contracts[kind]
        require(tuple(item["columns"]) == contract.columns, "member_frozen_columns")
        values = item["values"]
        require(
            isinstance(values, list) and len(values) == len(contract.columns), "member_frozen_width"
        )
        native = dict(zip(contract.columns, values, strict=True))
        fields = dict(contract.mappings)
        keys = tuple(native[fields[key]] for key in KEYS)
        identity = (kind, keys, item["source_version"])
        require(identity in wanted and identity not in found, "member_frozen_membership")
        frozen = FrozenRows(contract.columns, (tuple(values),), checksum, "manual-members")
        scope = ClinicalScope(
            (keys[:3],),
            day,
            contract.digest,
            "MANUAL_MEMBER_DELIVERY",
            True,
            1,
            (source.host, source.port, source.database),
        )
        offline = ClinicalFrozenSource(frozen, contract, scope, _OfflineAudit())
        offline.query(contract.spec, [day.isoformat()])
        (record,) = build_records(contract.spec.source_columns, offline.fetchmany(1), KEYS)
        require(tuple(record.source_key[key] for key in KEYS) == keys, "member_frozen_key")
        found[identity] = (kind, keys, record.row_hash, frozen)
    require(set(found) == wanted, "member_frozen_missing")
    return [found[member] for member in members]


def deliver(
    binding, member, evidence_sha, day, *, frozen=None, manifest_hash=None, before_extract=None
):
    kind, keys, pin = member
    contract = binding.contracts[kind]
    src = binding.source
    scope = MemberScope(
        (keys[:3],),
        day,
        contract.digest,
        "MANUAL_MEMBER_DELIVERY",
        True,
        1,
        (src.host, src.port, src.database),
        keys[3],
        pin,
        manifest_hash or sha256_hex(canonical_json([ROSTER, evidence_sha])),
    )
    execution = str(uuid5(NAMESPACE_URL, "member/extract/" + scope.digest))
    operation = str(uuid5(NAMESPACE_URL, "member/publish/" + scope.digest))

    def frozen_source(audit):
        # 此时 ExtractService 已持有原生接口抽取锁。
        if before_extract is not None:
            before_extract()
        return ClinicalFrozenSource(frozen, contract, scope, audit)

    batch = primary_store.extract(
        src,
        binding.ingest,
        binding.cdm,
        contract,
        scope,
        execution_id=execution,
        source_factory=frozen_source if frozen is not None else None,
    )
    result = publish_clinical(
        binding.ingest, binding.cdm, contract, scope, batch.batch_id, operation
    )
    key_hash = sha256_hex(canonical_json(dict(zip(KEYS, keys, strict=True))))
    with (
        closing(_transaction(binding.ingest, readonly=True)) as src_conn,
        closing(_transaction(binding.cdm, readonly=True)) as dst_conn,
        src_conn.cursor() as iq,
        dst_conn.cursor() as tq,
    ):
        verified = primary_store._collect(
            iq, tq, "clinical", kind, keys[:3], contract, exact_key=key_hash
        )
        require(
            len(verified) == 1 and verified[0]["publication"]["row_hash"] == pin,
            "member_receipt_readback",
        )
        generation = verified[0]["publication"]["generation"]
    return {
        "generation": generation,
        "readback": True,
        "batch": batch.batch_id,
        "operation": operation,
        "selected": result.selected,
        "written": result.written,
        "recovered": result.confirmed_after_recovery,
    }


def summarize_frozen(members, contracts):
    by_kind = {kind: {"USABLE": 0, "HOLD": 0} for kind in KINDS}
    cases = {"USABLE": set(), "HOLD": set()}
    for kind, keys, _, frozen in members:
        contract = contracts[kind]
        original = {"columns": frozen.columns, "values": list(frozen.rows[0])}
        admission = contract.lifecycle_admission(original)["action"]
        by_kind[kind][admission] += 1
        cases[admission].add(keys[:3])
    return {
        "by_kind": by_kind,
        "visits": len(cases["USABLE"] | cases["HOLD"]),
        "visits_with_usable": len(cases["USABLE"]),
        "visits_with_hold": len(cases["HOLD"]),
        "visits_with_both": len(cases["USABLE"] & cases["HOLD"]),
    }


def main():
    parser = argparse.ArgumentParser()
    for name in ("roster", "evidence", "bindings"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--frozen", required=True, type=Path)
    parser.add_argument("--frozen-sha256", required=True)
    parser.add_argument("--evidence-sha256", required=True)
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    members = load_members(
        args.roster.read_bytes(), args.evidence.read_bytes(), args.evidence_sha256, frozen_mode=True
    )
    config = json.loads(args.bindings.read_bytes())["profiles"]["clinical_primary_pilot"]
    require(config["plan_sha256"] == PLAN, "member_contract_plan")
    binding = load_binding(config)
    binding.validate()
    members = bind_frozen(
        members,
        args.frozen.read_bytes(),
        args.frozen_sha256,
        binding.contracts,
        binding.source,
        args.day,
    )
    input_hash = sha256_hex(canonical_json([args.evidence_sha256, args.frozen_sha256]))
    print(
        canonical_json(
            {
                "count": len(members),
                "execute": args.execute,
                **summarize_frozen(members, binding.contracts),
            }
        ),
        flush=True,
    )
    if not args.execute:
        return 0
    failures = 0
    for n, member in enumerate(members, 1):
        try:
            result = deliver(binding, member[:3], input_hash, args.day, frozen=member[3])
        except IngestError as error:
            result = {"status": error.location}
            failures += error.location != "member_lifecycle_hold"
        print(canonical_json({"ordinal": n, **result}), flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
