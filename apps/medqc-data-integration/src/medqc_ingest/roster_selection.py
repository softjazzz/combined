"""以已完成的住院底册账本和既有投递证据生成单例选材清单。"""

from __future__ import annotations

import json
from contextlib import closing

from medqc_ingest import primary_store
from medqc_ingest.clinical_daily import KEYS, require
from medqc_ingest.clinical_primary import KINDS, digest, select_materials
from medqc_ingest.daily_reconcile import _transaction
from medqc_ingest.domain import canonical_json
from medqc_ingest.frozen_replay import require_isolated_target


def _read_case(db, cases, native, fingerprint):
    from medqc_ingest.clinical_roster import CAPTURE_CASES

    require(
        db.execute("SELECT fingerprint FROM manifest").fetchall() == [(fingerprint,)],
        "roster_run_changed",
    )
    require(native in cases, "roster_selection_case_out_of_scope")
    offset = cases.index(native) // CAPTURE_CASES * CAPTURE_CASES
    chunk = cases[offset : offset + CAPTURE_CASES]
    group = set(chunk)
    results = {}
    member_counts = dict.fromkeys(KINDS, 0)
    observed_cases = {kind: set() for kind in KINDS}
    members = {kind: {} for kind in KINDS}
    for kind in KINDS:
        row = db.execute(
            "SELECT payload,state,result FROM units WHERE phase='capture' AND unit_key=?",
            (f"{offset:04d}:{kind}",),
        ).fetchone()
        require(row is not None and row[1] == "succeeded", "roster_case_capture_not_complete")
        scope = json.loads(row[0])
        require(
            scope == {"kind": kind, "cases": [list(case) for case in chunk]},
            "roster_case_capture_scope",
        )
        results[kind] = json.loads(row[2])
    for unit_key, raw, state, result in db.execute(
        "SELECT unit_key,payload,state,result FROM units WHERE phase='publish'"
    ):
        entry = json.loads(raw)
        kind, keys = entry["kind"], entry["keys"]
        case = tuple(keys[:3])
        if case not in group:
            continue
        require(
            kind in KINDS
            and len(keys) == 4
            and digest(dict(zip(KEYS, keys, strict=True))) == entry["source_key"]
            and unit_key == kind + ":" + entry["source_key"],
            "roster_case_member_identity",
        )
        member_counts[kind] += 1
        observed_cases[kind].add(case)
        if case == native:
            require(
                state in {"succeeded", "held"} and keys[3] not in members[kind],
                "roster_case_delivery_not_complete",
            )
            members[kind][keys[3]] = (entry, state, json.loads(result))
    for kind in KINDS:
        require(
            results[kind]
            == {
                "observed": member_counts[kind],
                "zero_row_visits": len(chunk) - len(observed_cases[kind]),
            },
            "roster_case_capture_counts",
        )
    return members


def _verify_kind(iq, tq, policy, contract, native, members, fingerprint):
    kind = contract.table
    iq.execute(
        "SELECT source_key_hash,payload->>'source_payload' FROM cache_raw.source_record "
        "WHERE interface_name=%s "
        "AND payload->>'institute_id'=%s AND payload->>'patient_id'=%s AND "
        "payload->>'visit_id'=%s LIMIT 20001",
        (contract.spec.name, *native),
    )
    raw_members = dict(iq.fetchall())
    require(
        set(raw_members) == {m[0]["source_key"] for m in members.values()},
        "roster_case_current_membership",
    )
    # batch_id=0只取仍有成功采集membership的当前版本。覆盖来自账本，不来自单文书batch。
    lifecycle = primary_store._record_lifecycle_evidence(iq, policy, contract, 0)
    isolation = lifecycle["isolation_document_evidence"]
    require(set(isolation) == set(members), "roster_case_current_evidence")
    clinical = primary_store._collect(iq, tq, "clinical", kind, native, contract)
    published = {value["native_key"][-1]: value for value in clinical}
    require(set(published) <= set(members), "roster_case_publication_scope")
    held_unpublished = []
    for doc, (entry, state, result) in sorted(members.items()):
        key, pin = entry["source_key"], entry["pin"]
        require(
            json.loads(raw_members[key])
            == {
                "columns": list(contract.columns),
                "values": entry["values"],
            },
            "roster_frozen_payload_mismatch",
        )
        if state == "held":
            action = contract.lifecycle_admission(
                {"columns": contract.columns, "values": entry["values"]}
            )
            require(
                result.get("reason") == "member_lifecycle_hold"
                and action["action"] == "HOLD"
                and doc in lifecycle["held_document_ids"],
                "roster_held_evidence",
            )
            iq.execute(
                "SELECT generation FROM sync_delivery.current_revision "
                "WHERE interface_name=%s AND source_key_hash=%s",
                (contract.spec.name, key),
            )
            (generation,) = iq.fetchone()
            require(
                doc not in published or published[doc]["publication"]["generation"] < generation,
                "roster_held_published",
            )
            held_unpublished.append(key)
        else:
            version = published.get(doc)
            generation = result.get("generation")
            require(
                result.get("readback") is True
                and type(generation) is int
                and generation > 0
                and version is not None
                and version["publication"]["source_key_hash"] == key
                and version["publication"]["row_hash"] == pin
                and version["publication"]["generation"] == generation,
                "roster_delivery_readback",
            )
        require(
            isolation[doc] == digest([key, generation, pin, "HOLD"]),
            "roster_case_version_superseded",
        )
    # 已验证完整名单捕获，明确与单成员发布证据区分。
    lifecycle.pop("batch_id")
    lifecycle["observed_document_ids"] = sorted(members)
    lifecycle["reconstructed_missing_document_ids"] = []
    proof = digest([fingerprint, policy.policy_hash, kind, lifecycle["evidence_hash"]])
    coverage = {
        "state": "OBSERVED",
        "scope": "APPROVED_ROSTER_CAPTURE",
        "roster_proof": proof,
        "publication_health": {
            "state": "READY_FOR_INSPECTION",
            "token": proof,
            "requires_reconfirmation": True,
            "reasons": [],
            "held_unpublished": held_unpublished,
        },
        "record_lifecycle": lifecycle,
    }
    cached = [
        value
        for source, *key in policy.native_cases
        if source == "cache"
        for value in primary_store._collect(iq, tq, source, kind, tuple(key), contract)
    ]
    return clinical + cached, coverage


def _expect_selected(result, expect):
    doc, generation = expect
    selected = {
        item["selected_version"]
        for item in result["items"]
        if item["document_type"] == "surgery_record" and item["selected_version"] is not None
    }
    require(
        sum(
            value["version_id"] in selected
            and value["source_namespace"] == "clinical"
            and value["native_key"][-1] == doc
            and value["publication"]["generation"] == generation
            for value in result["materials"]
        )
        == 1,
        "roster_expected_selection",
    )


def reconcile(
    db, binding, policy, fingerprint, cases, *, expect, execute=False, expected_manifest=None
):
    """默认只读预演。仅隔离CDM可原子登记策略、覆盖和清单。"""
    if execute:
        require_isolated_target(binding.cdm, "cdm")
    policy.validate()
    require(set(binding.contracts) == set(KINDS), "roster_selection_contracts")
    native = next((tuple(key) for source, *key in policy.native_cases if source == "clinical"), ())
    members = _read_case(db, cases, native, fingerprint)
    with (
        closing(_transaction(binding.ingest, readonly=True)) as src,
        closing(_transaction(binding.cdm, readonly=not execute)) as dst,
        src.cursor() as iq,
        dst.cursor() as tq,
    ):
        tq.execute(
            "SELECT policy_hash FROM sync_material.primary_policy WHERE case_id=%s",
            (policy.case_id,),
        )
        registered = tq.fetchone()
        require(
            registered is None or registered == (policy.policy_hash,),
            "roster_selection_policy_conflict",
        )
        values, health = [], {}
        for kind in KINDS:
            contract = binding.contracts[kind]
            found, coverage = _verify_kind(
                iq, tq, policy, contract, native, members[kind], fingerprint
            )
            values.extend(found)
            prior = primary_store._health(tq, policy, kind)["evidence"]
            require(
                not prior or prior == coverage,
                "roster_selection_existing_coverage",
            )
            managed = coverage["publication_health"]
            health[kind] = {
                "state": "READY",
                "token": managed["token"],
                "evidence": coverage,
                "coverage": "OBSERVED_WITH_HELD_UNPUBLISHED"
                if managed["held_unpublished"]
                else "OBSERVED_PUBLISHED",
                "clinical_absence_confirmed": False,
                "record_lifecycle": coverage["record_lifecycle"],
            }
        if any(source == "cache" for source, *_ in policy.native_cases):
            health["surgery_record"]["cache_target_structure"] = (
                primary_store._cache_surgery_structure(tq)
            )
        primary_store._mark_capture_refresh(tq, policy, binding.contracts, values, health)
        result = select_materials(policy, values, health)
        _expect_selected(result, expect)
        require(
            expected_manifest is None or result == expected_manifest,
            "roster_isolated_evidence_mismatch",
        )
        tq.execute(
            "SELECT selection_id FROM sync_material.primary_head WHERE case_id=%s",
            (policy.case_id,),
        )
        head = tq.fetchone()
        require(head is None or head == (result["selection_id"],), "roster_selection_existing_head")
        if execute:
            if registered is None:
                primary_store._write_policy(tq, policy)
            for kind, state in health.items():
                tq.execute(
                    "INSERT INTO sync_material.primary_coverage VALUES(%s,'clinical',%s::jsonb) "
                    "ON CONFLICT(case_id,source_namespace) DO NOTHING",
                    (policy.health_case_id(kind), canonical_json(state["evidence"])),
                )
            primary_store._write_selection(tq, policy, result)
            dst.commit()
        return result
