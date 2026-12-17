"""合成合同和判定反例，不访问源或业务库。"""

from dataclasses import asdict, replace
from datetime import date

import pytest

from medqc_ingest.clinical_daily import (
    COLUMNS,
    INTERFACE,
    ClinicalContract,
    ClinicalScope,
)
from medqc_ingest.daily_materials import CasePolicy, digest, material, reconcile, time_equal
from medqc_ingest.domain import IngestError, canonical_json, resolve_interface

NATIVE_COLUMNS = (
    "institute_id",
    "patient_id",
    "visit_id",
    "document_id",
    "document_title",
    "record_content",
    "record_time",
    "submit_time",
    "modified_time",
    "source_status",
    "record_status",
    "extra_native",
)
CONTRACT = ClinicalContract(NATIVE_COLUMNS, tuple((k, k) for k in COLUMNS[:-1]))
DAY = date(2026, 1, 29)


def scope(**changes):
    d = {
        "native_cases": (("NATIVE", "00001", "0002"),),
        "observation_date": DAY,
        "contract_hash": CONTRACT.digest,
        "approval_id": "synthetic-approved",
        "enabled": True,
        "source_identity": ("127.0.0.1", 62996, "synthetic_source"),
    }
    d.update(changes)
    return ClinicalScope(**d)


def policy(**changes):
    d = {
        "canonical_case": ("ORG", "CAN-P", "CAN-V"),
        "native_cases": (
            ("cache", "NATIVE", "00001", "0002"),
            ("clinical", "NATIVE", "00001", "0002"),
        ),
        "identity_version": "synthetic-identity-v1",
        "type_version": "synthetic-type-v1",
        "rule_version": "synthetic-rule-v1",
        "approval_id": "synthetic-approved",
        "status_rules": (
            ("cache", "SYNTHETIC_VALID", "valid"),
            ("clinical", "SYNTHETIC_VALID", "valid"),
        ),
        "clinical_type_approvals": tuple(
            (
                canonical_json(["NATIVE", "00001", "0002", doc]),
                "daily_course_record",
                "synthetic-approved-type-evidence",
            )
            for doc in ("D1", "M01", "M03")
        ),
    }
    d.update(changes)
    return CasePolicy(**d)


def raw(source="clinical", document_id="D1", body="合成完整正文", **changes):
    d = dict.fromkeys(COLUMNS)
    d.update(
        institute_id="NATIVE",
        patient_id="00001",
        visit_id="0002",
        document_id=document_id,
        document_title="日常病程记录",
        record_content=body,
        record_time="2026-01-01 10:00:00",
        submit_time=None,
        modified_time=None,
        source_status="SYNTHETIC_VALID",
        source_payload="{}",
    )
    if source == "cache":
        d["record_datetime"] = d.pop("record_time")
        d["document_status"] = d.pop("source_status")
    d.update(changes)
    return d


def version(source="clinical", gen=1, **changes):
    r = raw(source, **changes)
    ref = {
        "source_namespace": source,
        "interface": "web.daily_course_record" if source == "cache" else INTERFACE,
        "source_epoch": "synthetic-epoch",
        "generation": gen,
        "mapping_hash": "synthetic-map",
        "activation": 1,
        "operation_id": "synthetic-operation",
        "row_hash": digest(r),
    }
    return material(source, r, ref, {})


def linked_policy():
    key = canonical_json(["NATIVE", "00001", "0002", "D1"])
    return policy(links=((key, key, "synthetic-original-document-link"),))


def complete_inspection(p, versions):
    """合成范围批准；现场必须由责任人提供上游范围/捕获/发布完成证据。"""
    return {
        source: {
            "state": "COMPLETE",
            "policy_hash": p.policy_hash,
            "scope": {
                "case_id": p.case_id,
                "document_type": "daily_course_record",
                "native_cases": sorted([list(v[1:]) for v in p.native_cases if v[0] == source]),
                "identity_version": p.identity_version,
                "type_version": p.type_version,
            },
            "source_versions": sorted(
                v["version_id"] for v in versions if v["source_namespace"] == source
            ),
            "inspection_id": "synthetic-fixed-inspection",
            "approved_by": "synthetic-owner",
            "evidence_ref": "synthetic-upstream-capture-and-publication-evidence",
            "cutoff": "2026-01-29T11:00:00+08:00",
            "observed_at": "2026-01-29T12:00:00+08:00",
        }
        for source in ("cache", "clinical")
    }


def test_candidate_not_registered_or_automatically_enabled():
    with pytest.raises(IngestError):
        resolve_interface(INTERFACE)
    with pytest.raises(IngestError, match="clinical_daily_not_approved"):
        scope(enabled=False).validate(CONTRACT)
    assert CONTRACT.spec.name != "web.daily_course_record"
    assert CONTRACT.spec.publish.qualified_name == "sync_material.clinical_daily_current"


@pytest.mark.parametrize(
    "changes",
    [
        {"native_cases": ()},
        {"row_cap": 0},
        {"row_cap": 20001},
        {"contract_hash": "not-the-approved-contract"},
        {"approval_id": ""},
        {"native_cases": (("NATIVE", "", "0002"),)},
    ],
)
def test_approval_and_scope_guards(changes):
    with pytest.raises(IngestError):
        scope(**changes).validate(CONTRACT)


def test_native_column_mapping_is_explicit():
    with pytest.raises(IngestError):
        ClinicalContract(NATIVE_COLUMNS, tuple((k, "unknown") for k in COLUMNS[:-1]))
    assert CONTRACT.spec.publish.mappings[-1].target == "source_payload"
    assert CONTRACT.spec.key_fields == ("institute_id", "patient_id", "visit_id", "document_id")


def test_supplement_and_base_have_independent_source_identity():
    a, b = version("cache"), version("clinical")
    assert a["record_identity"] != b["record_identity"]
    assert a["version_id"] != b["version_id"]
    result = reconcile(policy(), [b], complete_inspection(policy(), [b]))
    assert result["items"][0]["state"] == "SUPPLEMENT_CONFIRMED"
    assert result["rule_materials"] == [b["version_id"]]
    assert not result["can_judge_clinical_absence"]


def test_equal_body_without_document_link_is_not_automatic_dedup():
    result = reconcile(policy(), [version("cache"), version("clinical")], {})
    assert len(result["items"]) == 2
    assert any(i["state"] == "PENDING_RECONCILIATION" for i in result["items"])


def test_equivalent_requires_case_document_type_time_status_and_fields():
    a, b = version("cache"), version("clinical")
    result = reconcile(linked_policy(), [a, b], {})
    assert all(i["state"] == "EQUIVALENT_CONFIRMED" for i in result["items"])
    assert result["rule_materials"] == [a["version_id"]]
    unknown = reconcile(replace(linked_policy(), status_rules=()), [a, b], {})
    assert not unknown["rule_materials"]


def test_equivalence_does_not_survive_either_side_revision():
    a, b = version("cache"), version("clinical")
    before = reconcile(linked_policy(), [a, b], {})
    revised = version("clinical", gen=2, body="合成不同的临床数值9")
    after = reconcile(linked_policy(), [a, revised], {})
    assert before["input_hash"] != after["input_hash"]
    assert all(i["state"] == "CONTENT_CONFLICT" for i in after["items"])
    assert not after["rule_materials"]
    assert before["items"][0]["state"] == "EQUIVALENT_CONFIRMED"


def test_conflict_does_not_hide_independent_base_fact():
    other = version("cache", document_id="INDEPENDENT", body="另一可靠事实")
    result = reconcile(
        linked_policy(),
        [version("cache"), version("clinical", body="冲突"), other],
        {"clinical": {"state": "FAILED"}},
    )
    assert result["rule_materials"] == [other["version_id"]]
    assert not result["can_judge_clinical_absence"]


def test_same_body_different_event_times_preserved_m01_m03():
    a = version("clinical", document_id="M01", record_time="2026-06-10 08:18:44")
    b = version("clinical", document_id="M03", record_time="2026-06-18 18:01:22")
    result = reconcile(policy(), [a, b], complete_inspection(policy(), [a, b]))
    assert len(result["rule_materials"]) == 2


def test_no_guessed_timezone_or_missing_event_time_equivalence():
    assert not time_equal("2026-01-01T10:00:00", "2026-01-01T02:00:00+00:00")
    assert not time_equal(None, None)
    assert time_equal("2026-01-01T10:00:00+08:00", "2026-01-01T02:00:00+00:00")


def test_mapping_rule_change_triggers_new_input_even_without_new_body():
    versions = [version("clinical")]
    before = reconcile(policy(), versions, {})
    after = reconcile(policy(rule_version="synthetic-rule-v2"), versions, {})
    assert before["input_hash"] != after["input_hash"]
    assert CasePolicy.from_dict(asdict(policy())).policy_hash == policy().policy_hash


def test_long_body_and_empty_null_preserved():
    text = "合成正文\n" * 40000
    assert version(body=text)["body"] == text
    for body in (None, "", " "):
        v = version(body=body)
        assert v["body"] == body
        assert not reconcile(policy(), [v], {})["rule_materials"]


def test_wrong_case_and_record_hash_rejected():
    with pytest.raises(IngestError):
        reconcile(policy(), [version(patient_id="OTHER")], {})
    r = raw()
    with pytest.raises(IngestError):
        material("clinical", r, {"row_hash": "bad"}, {})


def test_unapproved_type_stays_out_of_formal_fact_set():
    result = reconcile(policy(clinical_type_approvals=()), [version("clinical")], {})
    assert result["items"][0]["state"] == "IDENTITY_TYPE_UNRESOLVED"
    assert result["rule_materials"] == []


def test_necessary_structured_fields_and_status_are_not_ignored():
    p = replace(linked_policy(), equivalence_fields=(("note", "note"),))
    a = version("cache", note="合成重要结构化差异1")
    b = version("clinical", note="合成重要结构化差异2")
    result = reconcile(p, [a, b], {})
    assert not result["rule_materials"]
    assert all(i["state"] == "PENDING_RECONCILIATION" for i in result["items"])


def test_unapproved_shared_keys_and_partial_body_do_not_erase_records():
    a, b = version("cache", body="合成正文和额外内容"), version("clinical", body="合成正文")
    result = reconcile(policy(), [a, b], {})
    assert len(result["items"]) == 2
    assert any(i["state"] == "PENDING_RECONCILIATION" for i in result["items"])


def test_blocked_publication_overrides_retained_confirmation_and_related_equivalence():
    from copy import deepcopy

    from medqc_ingest.daily_materials import guard_publication

    p = policy()
    versions = [version(), version(source="cache", document_id="BASE", body="独立基础")]
    coverage = complete_inspection(p, versions)
    before = reconcile(p, versions, coverage)
    pending = deepcopy(coverage)
    pending["clinical"].update(
        state="PARTIAL",
        publication_health={
            "state": "BLOCKED",
            "requires_reconfirmation": True,
            "token": "synthetic",
        },
    )
    result = reconcile(p, versions, pending, prior=before)
    assert len(result["rule_materials"]) == 1
    assert all(not i["rule_usable"] for i in result["items"] if i["source_namespace"] == "clinical")
    items = [
        {
            "version_id": "C",
            "source_namespace": "clinical",
            "related_versions": ["B"],
            "rule_usable": True,
        },
        {
            "version_id": "B",
            "source_namespace": "cache",
            "related_versions": ["C"],
            "rule_usable": True,
        },
        {
            "version_id": "INDEPENDENT",
            "source_namespace": "cache",
            "related_versions": [],
            "rule_usable": True,
        },
    ]
    guard_publication(items, pending)
    assert [i["rule_usable"] for i in items] == [False, False, True]
    assert before["items"][0]["rule_usable"]
