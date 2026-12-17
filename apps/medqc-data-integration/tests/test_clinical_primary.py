"""四类clinical优先合同；全部为合成文书，不使用患者样本。"""

from dataclasses import replace

import pytest

from medqc_ingest import clinical_daily

KINDS = ("daily_course_record", "presurg_summary", "surgery_record", "postsurg_firstcourse_record")


def api():
    from medqc_ingest import clinical_primary

    return clinical_primary


def contract(kind):
    m = api()
    fields = (
        (*clinical_daily.COLUMNS[:-1], *m.SURGERY_FIELDS)
        if kind == "surgery_record"
        else clinical_daily.COLUMNS[:-1]
    )
    native = tuple(dict.fromkeys((*fields, "record_status", "extra_original")))
    return m.PrimaryContract(native, tuple((n, n) for n in fields), table=kind)


def policy():
    return api().PrimaryPolicy(
        canonical_case=("H", "00001", "0002"),
        native_cases=(
            ("clinical", "NATIVE", "00001", "0002"),
            ("cache", "NATIVE", "00001", "0002"),
        ),
        approval_id="SYNTHETIC_APPROVAL",
        mapping_version="synthetic-v1",
        approved_types=KINDS,
        shared_document_ids=KINDS,
        status_rules=(("clinical", None, "USABLE"), ("cache", "SYNTHETIC_VALID", "USABLE")),
        lifecycle_null_approved=True,
    )


def material(
    source,
    kind="daily_course_record",
    doc="D1",
    body="合成正文",
    when="2026-01-01 10:00:00",
    **changes,
):
    raw = {
        "institute_id": "NATIVE",
        "patient_id": "00001",
        "visit_id": "0002",
        "document_id": doc,
        "record_content": body,
        "surgery_process": body if kind == "surgery_record" else None,
        "record_time": when,
        "record_datetime": when,
        "submit_time": None,
        "submit_datetime": None,
        "modified_time": None,
        "last_modified_datetime": None,
        "source_status": None,
        "document_status": "SYNTHETIC_VALID",
        "record_status": None,
    }
    raw.update(changes)
    if source == "clinical":
        c = contract(kind)
        import json

        raw["source_payload"] = json.dumps(
            {"columns": c.columns, "values": [raw.get(n) for n in c.columns]}
        )
    else:
        c = None
    ref = {
        "source_namespace": source,
        "interface": ("clinical.public." if source == "clinical" else "web.") + kind,
        "source_epoch": "synthetic-epoch",
        "generation": 1,
        "mapping_hash": "M",
        "activation": 1,
        "operation_id": "OP",
        "source_key_hash": "KEY",
    }
    return api().make_material(source, kind, raw, ref, raw, c)


def select(*values, p=None, health=None):
    return api().select_materials(p or policy(), list(values), health or {})


@pytest.mark.parametrize("kind", KINDS)
def test_four_explicit_contracts_use_distinct_interfaces_and_targets(kind):
    c = contract(kind)
    assert c.spec.name == "clinical.public." + kind
    assert c.spec.publish.schema == "sync_material"
    assert c.body_field == ("surgery_process" if kind == "surgery_record" else "record_content")
    assert c.spec.key_fields == clinical_daily.KEYS


@pytest.mark.parametrize("kind", KINDS)
def test_primary_selection_and_cache_fallback_without_field_merging(kind):
    clinical, cache = material("clinical", kind), material("cache", kind)
    result = select(cache, clinical)
    assert len(result["items"]) == 1
    assert result["items"][0]["selected_version"] == clinical["version_id"]
    assert len(result["materials"]) == 2
    assert select(cache)["items"][0]["selected_version"] == cache["version_id"]
    assert (
        select(cache, material("clinical", kind, body=" "))["items"][0]["selected_version"]
        == cache["version_id"]
    )


def test_surgery_process_is_body_but_record_content_stays_null():
    v = material("clinical", "surgery_record", body="长手术正文\n" * 20000, record_content=None)
    assert v["body"] == "长手术正文\n" * 20000
    assert v["raw_fields"]["record_content"] is None
    assert v["native_fields"]["record_content"] is None


def test_different_ids_and_same_body_different_time_are_not_deduplicated():
    a = material("cache", doc="M01")
    b = material("cache", doc="M03", when="2026-01-02 10:00:00")
    assert len(select(a, b)["items"]) == 2


def test_same_id_different_body_retains_both_and_marks_affected_fields():
    a, b = material("clinical", body="数值46"), material("cache", body="数值64")
    result = select(a, b)
    assert result == select(b, a)
    item = result["items"][0]
    assert item["selected_version"] == a["version_id"]
    assert "body" in item["uncertain_fields"]
    assert item["relation"] == "VERSION_DIFFERENCE"


def test_body_same_but_record_time_different_is_not_confirmed_equivalent():
    result = select(material("clinical"), material("cache", when="2026-01-03 10:00:00"))
    assert result["items"][0]["relation"] == "VERSION_DIFFERENCE"
    assert "record_time" in result["items"][0]["uncertain_fields"]


def test_unapproved_identity_never_cross_associates():
    from medqc_ingest.domain import IngestError

    v = material("clinical")
    v["native_key"][0] = "OTHER_HOSPITAL"
    with pytest.raises(IngestError, match="primary_native_case_not_bound"):
        select(v)


def test_same_id_across_types_not_collapsed():
    result = select(material("clinical"), material("clinical", "presurg_summary"))
    assert len(result["items"]) == 2


def test_unknown_status_and_type_are_not_formal_facts():
    a = material("clinical", source_status="UNKNOWN")
    assert select(a)["items"][0]["selected_version"] is None
    p = replace(policy(), approved_types=("presurg_summary",))
    assert select(material("clinical"), p=p)["items"][0]["selected_version"] is None


def test_failed_clinical_attempt_invalidates_new_selection_not_cache_or_old_snapshot():
    a, b = material("clinical"), material("cache")
    old = select(a, b)
    new = select(a, b, health={"daily_course_record": {"state": "BLOCKED", "token": "NEW"}})
    assert new["items"][0]["selected_version"] == b["version_id"]
    assert old["items"][0]["selected_version"] == a["version_id"]
    assert new["selection_id"] != old["selection_id"]


def test_null_lifecycle_needs_explicit_bounded_approval():
    result = select(material("clinical"), p=replace(policy(), lifecycle_null_approved=False))
    assert result["items"][0]["selected_version"] is None


def test_no_cross_source_link_without_explicit_key_contract():
    p = replace(policy(), shared_document_ids=())
    result = select(material("clinical"), material("cache"), p=p)
    assert len(result["items"]) == 2
    assert all(i["relation"] == "UNLINKED" for i in result["items"])
    assert sum(i["selected_version"] is not None for i in result["items"]) == 2
    assert {i["selection_reason"] for i in result["items"]} == {
        "CLINICAL_PRIMARY",
        "CACHE_FALLBACK",
    }


def test_unconfirmed_clinical_type_does_not_block_or_taint_independent_cache_body():
    cache = material("cache", body="可靠基础正文")
    clinical = material("clinical", body="未确认类型的不同正文")
    result = select(clinical, cache, p=replace(policy(), approved_types=()))
    assert result["items"][0]["selected_version"] == cache["version_id"]
    assert "body" not in result["items"][0]["uncertain_fields"]


def test_time_roles_and_missing_offset_are_explicit_not_rewritten():
    v = material(
        "clinical",
        "surgery_record",
        record_time=None,
        surgery_begin_time="2026-01-01 10:00:00",
        surgery_end_time="2026-01-01",
    )
    assert v["times"]["record_time"] is None
    assert v["time_availability"]["record_time"] == "MISSING"
    assert v["time_availability"]["surgery_begin_time"] == "OFFSET_UNCONFIRMED"
    assert v["time_availability"]["surgery_end_time"] == "DATE_ONLY"
    assert v["times"]["surgery_end_time"] == "2026-01-01"
    result = select(v)
    assert "surgery_begin_time" in result["items"][0]["uncertain_fields"]
