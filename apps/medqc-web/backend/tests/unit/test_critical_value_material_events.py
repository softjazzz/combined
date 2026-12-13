"""危急值文书按实际处置拆分，保留同一原文及其检验归属。"""

import json

import pytest

from app.services.luxian_0609.extended_document.critical_value_disposition_extraction import (
    LEGACY_SCHEMA_VERSION,
    SCHEMA_VERSION,
    extract_critical_value_disposition_facts,
)
from app.services.material_review_poc import material_review
from test_lx0609_evidence_first_060401 import _fake_generate_response, _ScriptedFakeLlmClient
from test_qc_poc_material_to_verdict import BAD, ERR, GAP, HAS, L2, LAB, OK, TIME, at, exercise

pytestmark = pytest.mark.asyncio


def event(quote, stamp, first="unknown", state="performed"):
    return dict(execution_state=state, first_disposition_state=first,
                quote=quote, disposition_time_quote=stamp)


def reply(*documents):
    return _fake_generate_response(json.dumps({
        "schema_version": SCHEMA_VERSION,
        "documents": [{"document_ref": ref, "events": events} for ref, events in documents],
    }, ensure_ascii=False))


def material(*actions, source="crisis_value_record", labs=(LAB,)):
    doc = dict(document_id="DA", record_time=at(19),
               record_content="".join(action["quote"] or "" for action in actions))
    if source == "crisis_value_record":
        doc["test_id"] = "T1"
    return {"labtest_item_report": list(labs), source: [doc]}


EARLY = event("12:00已予补钾处置。", "12:00")
LATE = event("18:00复查后再次予补钾治疗。", "18:00", "not_first")
FIRST = event("18:00患者返回后首次有效处置，已予补钾。", "18:00", "confirmed")
PLAN = event("12:00拟补钾，因患者外出未实施。", None, state="unperformed")


@pytest.mark.parametrize("actions,status,hour", [
    ([EARLY, LATE], OK, 12),
    ([LATE, EARLY], OK, 12),
    ([PLAN, FIRST], BAD, 18),
    ([PLAN, LATE], GAP, 18),
    ([event("16:00已予补钾处置。", "16:00"), LATE], OK, 16),
    ([event("12:00首次有效处置，已补钾。18:00为补记时间。", "12:00", "confirmed")], OK, 12),
])
async def test_event_time_comes_from_its_own_implementation(actions, status, hour):
    client = _ScriptedFakeLlmClient([reply(("cv1", actions))], model=f"events-{hour}-{status}")
    for _ in range(2):
        result = await exercise((TIME, HAS), material(*actions), client)
        assert result[TIME]["status"] == status
        assert result[HAS]["status"] == OK
        facts = result[TIME]["customer_display_facts"]["event_results"]
        assert len(facts) == 1 and facts[0]["disposition_time"] == at(hour)
        assert facts[0]["interval_hours"] == hour - 10
    assert len(client.calls) == 1


async def test_source_binding_and_all_actions_survive_cache_hits_and_reordering():
    client = _ScriptedFakeLlmClient([reply(("cv2", [FIRST]), ("cv1", [EARLY, LATE]))],
                                    model="events-identity")
    entries = [dict(row=material(*group)["crisis_value_record"][0],
                    reference=ref, event_key=ref) for ref, group in (
                        ("A", [EARLY, LATE]), ("B", [FIRST]))]
    with material_review():
        for prefix in ("", "new"):
            docs = [dict(d, reference=prefix+d["reference"], event_key=prefix+d["event_key"])
                    for d in entries]
            res = await extract_critical_value_disposition_facts(docs, llm_client=client)
            assert [(f.entry_index, f.reference, f.event_key, f.evidence_quote) for f in res.facts] == [
                (0, prefix+"A", prefix+"A", EARLY["quote"]),
                (0, prefix+"A", prefix+"A", LATE["quote"]),
                (1, prefix+"B", prefix+"B", FIRST["quote"]),
            ]
    assert len(client.calls) == 1


@pytest.mark.parametrize("source", ["daily_course_record", "senior_course_record"])
async def test_one_course_document_does_not_assign_both_actions_to_both_reports(source):
    actions = [event("血钾危急值，12:00已补钾。", "12:00"),
               event("血钠危急值，18:00首次有效处置，已补钠。", "18:00", "confirmed")]
    client = _ScriptedFakeLlmClient([reply(("cv1", actions))], model="multi-course-"+source)
    result = await exercise((TIME, HAS), material(*actions, source=source, labs=(LAB, L2)), client)
    assert result[TIME]["status"] == BAD
    assert result[HAS]["status"] == OK
    assert [(e["critical_item_names"], e["disposition_time"], e["event_status"])
            for e in result[TIME]["customer_display_facts"]["event_results"]] == [
        (["血钾"], at(12), OK), (["血钠"], at(18), BAD),
    ]


async def test_same_item_two_reports_cannot_guess_by_time_proximity():
    action = event("血钾危急值，12:00已补钾。", "12:00")
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model="multi-same-item")
    rows = material(action, source="daily_course_record", labs=(LAB, dict(L2, item_name="血钾", report_time=at(11))))
    result = await exercise((TIME, HAS), rows, client)
    assert result[TIME]["status"] == result[HAS]["status"] == GAP
    assert not any(e.get("disposition_time") for e in result[TIME]["customer_display_facts"]["event_results"])


async def test_time_from_another_sentence_cannot_be_borrowed():
    wrong = event(FIRST["quote"], "12:00", "confirmed")
    response = reply(("cv1", [wrong]))
    client = _ScriptedFakeLlmClient([response, response], model="mismatched-quote")
    res = await exercise((TIME, HAS), material(PLAN, FIRST), client)
    assert all((r["status"], r["reason_code"]) == (ERR, "model_invalid_output") for r in res.values())
    assert len(client.calls) == 2


@pytest.mark.parametrize("source,field,value", [
    ("crisis_value_record", "document_status", "已作废"),
    ("crisis_value_record", "content_truncated", True),
    ("labtest_item_report", "document_status", "已撤回"),
    ("labtest_item_report", "result_status", "已撤回"),
    ("labtest_item_report", "report_status", "已取消"),
    ("crisis_value_record", "test_id", None),
])
async def test_invalid_material_or_unlinked_timestamp_is_not_a_confirmed_overdue(source, field, value):
    rows = {"labtest_item_report": [dict(LAB)], "crisis_value_record": [
        {"document_id": "CV", "test_id": "T1", "first_disposition_time": at(18)}
    ]}
    rows[source][0][field] = value
    result = await exercise((TIME, HAS), rows)
    assert result[TIME]["status"] == result[HAS]["status"] == GAP


@pytest.mark.parametrize("a,b", [
    (event("17:00已予补钾。", "17:00"), FIRST),
    (event("17:00首次处置，已补钾。", "17:00", "confirmed"), FIRST),
    (LATE, FIRST),
])
async def test_conflicting_first_assertions_do_not_generate_a_defect(a, b):
    client = _ScriptedFakeLlmClient([reply(("cv1", [a, b]))], model="first-conflict")
    result = await exercise((TIME, HAS), material(a, b), client)
    assert result[TIME]["status"] == GAP
    assert result[HAS]["status"] == OK


@pytest.mark.parametrize("prefix,stamp", [
    ("昨日", "昨日12:00"),
    ("昨天", "12:00"),
    ("2026-06-01 ", "12:00"),
    ("6月1日", "12:00"),
])
@pytest.mark.parametrize("legacy", [False, True])
async def test_earlier_action_date_not_replaced_by_later_document_date(prefix, stamp, legacy):
    action = event(f"{prefix}12:00首次有效处置，已予补钾。", stamp, "confirmed")
    rows = material(action)
    rows["crisis_value_record"][0]["record_time"] = at(19, day=2)
    response = _fake_generate_response(json.dumps({
        "schema_version": LEGACY_SCHEMA_VERSION,
        "documents": [dict(action, document_ref="cv1")],
    }, ensure_ascii=False)) if legacy else reply(("cv1", [action]))
    client = _ScriptedFakeLlmClient([response], model=f"date-{prefix}-{legacy}")
    result = await exercise((TIME, HAS), rows, client)
    assert result[TIME]["status"] == OK
    assert result[TIME]["customer_display_facts"]["event_results"][0]["disposition_time"] == at(12)


async def test_unlinked_crisis_document_requires_an_explicit_item_and_unique_value():
    # 生产专表通常没有 test_id/report_id，不能凭住院内只见一次报告直接关联。
    action = event("血钾2.8 mmol/L危急值，12:00已予补钾。", "12:00")
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model="no-keys")
    lab = dict(LAB, result="2.8")
    rows = material(action, labs=(lab,))
    doc = rows["crisis_value_record"][0]
    doc.pop("test_id")
    doc["record_datetime"] = doc.pop("record_time")
    for labs, status in [
        ([lab], OK), ([dict(lab, result="2.5")], GAP),
        ([lab, dict(lab, document_id="L3", test_id="T3")], GAP),
    ]:
        result = await exercise((TIME, HAS), dict(rows, labtest_item_report=labs), client)
        assert result[TIME]["status"] == result[HAS]["status"] == status


async def test_document_key_cannot_claim_actions_for_another_critical_event():
    actions = [event("12:00首次有效处置低钠，已补钠。", "12:00", "confirmed"),
               event("18:00处理低钾，已补钾。", "18:00")]
    client = _ScriptedFakeLlmClient([reply(("cv1", actions))], model="mixed-actions")
    result = await exercise((TIME, HAS), material(*actions, labs=(LAB, L2)), client)
    assert result[TIME]["status"] == result[HAS]["status"] == GAP
    assert result[TIME]["reason_code"] == "association_failed"


async def test_truncated_answer_is_not_a_clinical_result():
    response = reply(("cv1", [EARLY]))
    response["choices"][0]["finish_reason"] = "length"
    client = _ScriptedFakeLlmClient([response], model="length")
    result = await exercise((TIME, HAS), material(EARLY), client)
    assert all((r["status"], r["reason_code"]) == (ERR, "model_output_truncated") for r in result.values())


async def test_independent_overdue_not_erased_by_conflict_of_other_reports():
    labs = [
        dict(LAB, report_id="R1"), dict(L2, report_id="R2"),
        dict(L2, document_id="L3", report_id="R3", test_id="T3", item_name="血钙"),
    ]
    docs = [
        dict(document_id="C1", test_id="T1", first_disposition_time=at(18)),
        dict(document_id="C2", test_id="T2", report_id="R3", first_disposition_time=at(19)),
    ]
    result = await exercise((TIME, HAS), {"labtest_item_report": labs, "crisis_value_record": docs})
    assert result[TIME]["status"] == BAD
    assert result[HAS]["status"] == GAP
    outcomes = {e["critical_item_names"][0]: e["outcome"]
                for e in result[TIME]["customer_display_facts"]["event_results"]}
    assert outcomes == {"血钾": "overdue", "血钠": "association_failed", "血钙": "association_failed"}
    assert "血钾" in result[TIME]["findings"]
    assert "血钠" not in result[TIME]["findings"] and "血钙" not in result[TIME]["findings"]


@pytest.mark.parametrize("clock", ["12:00", "18:00"])
async def test_generic_course_title_cannot_attach_unrelated_treatment_to_only_report(clock):
    action = event(f"血钠危急值，{clock}首次有效处置，已补钠。", clock, "confirmed")
    rows = material(action, source="daily_course_record")
    rows["daily_course_record"][0]["document_title"] = "危急值处理记录"
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model=f"generic-{clock}")
    result = await exercise((TIME, HAS), rows, client)
    assert result[TIME]["status"] == result[HAS]["status"] == GAP
