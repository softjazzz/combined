"""专篇书写和治疗实施分开核对。走正式取材、归约和保存用结果。"""
import pytest

from app.services.luxian_0609.critical_value_result_mapping import (
    safe_critical_value_customer_display_facts, validate_published_critical_value_facts,
)
from test_qc_poc_material_to_verdict import GAP, HAS, LAB, OK, TIME, at, exercise

pytestmark = pytest.mark.asyncio
K = dict(LAB, result="2.8")
CULTURE = "于16:38接到微生物电话，血培养有阳性结果，已查看并调整方案。"


def note(body, *, hour=12, day=1, identifier="D"):
    stamp = at(hour, day)
    return dict(document_id=identifier, record_datetime=stamp,
                record_content=f"{stamp[:16]}    危急值处理记录\n{body}")


async def check(notes, labs=(), **kwargs):
    rows = {"daily_course_record": notes, "labtest_item_report": list(labs), **kwargs}
    return await exercise((TIME, HAS), rows)


@pytest.mark.parametrize("labs", [[], [dict(K, abnormal_indicator="H")]])
async def test_course_document_survives_without_critical_lab(labs):
    doc = note(CULTURE, hour=16)
    doc["record_datetime"] = "2026-06-01 16:46:00"
    doc["record_content"] = doc["record_content"].replace("16:00", "16:46")
    out = await check([doc], labs)
    for rule, result in out.items():
        assert result["status"] == GAP
        facts = result["customer_display_facts"]
        assert facts["course_records"] == [{"record_time": doc["record_datetime"], "notice_clock": "16:38"}]
        assert not facts.get("event_results")
        assert validate_published_critical_value_facts(rule_id=rule, raw=facts)[0]
        assert "已见" in result["findings"]
        assert "微生物" not in str(facts)


@pytest.mark.parametrize("hour,expected", [(12, OK), (16, OK), (17, GAP)])
async def test_written_record_is_not_an_administration_time(hour, expected):
    doc = note("于10:00接危急值报告，血钾2.8，已查看患者，拟补钾。", hour=hour)
    out = await check([doc], [K])
    assert out[TIME]["status"] == expected
    assert out[HAS]["status"] == OK
    for rule, result in out.items():
        facts = result["customer_display_facts"]
        assert facts["course_records"][0]["report_time"] == at(10)
        event = facts["event_results"][0]
        assert event["record_time"] == at(hour)
        assert "disposition_time" not in event and facts["disposition_times"] == []
        assert validate_published_critical_value_facts(rule_id=rule, raw=facts)[0]
        assert "未找到" not in result["findings"]


async def test_earlier_document_never_attaches_to_later_same_value():
    out = await check([note("于10:00接危急值报告，血钾2.8，已查看患者。")],
                      [dict(K, report_time=at(10, 2))])
    for result in out.values():
        assert result["status"] == GAP
        assert "report_time" not in result["customer_display_facts"]["course_records"][0]


async def test_ambiguous_and_unrelated_do_not_claim_a_match():
    doc = note("接危急值报告，血钾2.8，已查看患者。")
    for labs in ([K, dict(K, document_id="L2", test_id="T2", report_time=at(11))],
                 [dict(K, item_name="血钠")], [dict(K, result="2.7")]):
        out = await check([doc], labs)
        assert all(r["status"] == GAP for r in out.values())
        assert all("report_time" not in r["customer_display_facts"]["course_records"][0] for r in out.values())


async def test_mixed_course_only_does_not_poison_or_duplicate_a_report():
    docs = [note(CULTURE, hour=17), note("危急值报告，血钾2.8，已评估并复查。", identifier="D2")]
    other = dict(K, item_name="血钠", result="127", test_id="Na", document_id="L2", report_time=at(11))
    for result in (await check(docs, [K, other])).values():
        assert result["status"] == GAP
        facts = result["customer_display_facts"]
        assert len(facts["course_records"]) == 2
        assert len(facts["event_results"]) == 2
        assert {ev["report_time"]: ev["event_status"] for ev in facts["event_results"]} == {at(10): OK, at(11): GAP}


async def test_no_free_text_in_course_facts():
    out = await check([note(CULTURE)])
    for rule, result in out.items():
        facts = result["customer_display_facts"]
        for injected in [{"record_time": "PRIVATE"}, {"notice_clock": "19:65"}, {"name": "PRIVATE"}]:
            raw = dict(facts, course_records=[injected])
            assert safe_critical_value_customer_display_facts(rule_id=rule, raw=raw) is None
            assert not validate_published_critical_value_facts(rule_id=rule, raw=raw)[0]


@pytest.mark.parametrize("body", ["", "请输入病历内容", "。"])
async def test_heading_or_template_is_not_evidence(body):
    out = await check([note(body)], [K])
    for result in out.values():
        assert result["status"] == GAP
        assert not (result.get("customer_display_facts") or {}).get("course_records")


async def test_wrong_key_or_conflicting_record_time_does_not_prove_timeliness():
    doc = note("接危急值报告，血钾2.8，已查看患者。")
    for broken in [dict(doc, test_id="Wrong"), dict(doc, record_time=at(13))]:
        out = await check([broken], [K])
        for result in out.values():
            assert result["status"] == GAP
            assert not result["customer_display_facts"]["course_records"][0].get("report_time")


async def test_ambiguous_round_note_cannot_cancel_a_separate_document():
    from test_critical_value_material_events import event, reply, _ScriptedFakeLlmClient

    text = "血钾危急值，12:00已补钾。"
    response = reply(("cv1", [event(text, "12:00")]))
    client = _ScriptedFakeLlmClient([response], model="ambiguous-round-and-document")
    result = await exercise((TIME, HAS), {
        "labtest_item_report": [K, dict(K, test_id="T2", document_id="L2", result="2.7", report_time=at(11))],
        "daily_course_record": [note("接危急值报告，血钾2.8，已评估并复查。")],
        "senior_course_record": [dict(document_id="S", record_content=text, record_time=at(13))],
    }, client)
    assert not client.calls
    for row in result.values():
        assert row["status"] == GAP
        events = row["customer_display_facts"]["event_results"]
        assert events[0]["record_time"] == at(12)
        assert events[0]["event_status"] == OK
        assert events[1]["outcome"] == ("unhandled" if row["rule_id"] == TIME else "record_unconfirmed")


async def test_independent_written_evidence_survives_malformed_supplement():
    from test_lx0609_evidence_first_060401 import _fake_generate_response, _ScriptedFakeLlmClient
    from test_qc_poc_material_to_verdict import L2

    client = _ScriptedFakeLlmClient([_fake_generate_response("{}")] * 2, model="broken-supplement")
    direct = note("于10:00接危急值报告，血钾2.8，已查看患者，拟补钾。")
    other = dict(document_id="N", record_datetime=at(13), record_content="收到血钠危急值，已复查血钠。")
    rows = {"daily_course_record": [direct, other], "labtest_item_report": [K, L2]}
    out = await exercise((TIME, HAS), rows, client)
    assert not client.calls
    for result in out.values():
        assert result["status"] == GAP and result["reason_code"] == "source_empty"
        facts = result["customer_display_facts"]
        assert len(facts["event_results"]) == 2
        assert facts["course_records"][0]["report_time"] == at(10)
        assert any(e.get("record_time") == at(12) for e in facts["event_results"])


async def test_unrelated_numbers_or_routine_lab_names_do_not_trigger_extraction():
    from test_lx0609_evidence_first_060401 import _ScriptedFakeLlmClient

    client = _ScriptedFakeLlmClient([], model="no-matching-lab")
    unrelated = dict(document_id="N", record_datetime=at(13), record_content="血钾正常。血糖2.8，计划复查。")
    out = await exercise((TIME, HAS), {"daily_course_record": [unrelated], "labtest_item_report": [K]}, client)
    assert not client.calls
    assert all(r["status"] == GAP for r in out.values())


async def test_textual_culture_result_needs_matching_item_and_result():
    doc = note("于16:38接到微生物电话：血培养为：革兰氏阴性杆菌，已查看患者。", hour=17)
    lab = dict(K, item_name="血培养", result="革兰氏阴性杆菌", report_time=at(16))
    for sample, expected in [(lab, OK), (dict(lab, result="革兰氏阳性球菌"), GAP),
                             (dict(lab, item_name="痰培养"), GAP)]:
        for row in (await check([doc], [sample])).values():
            assert row["status"] == expected
            record = row["customer_display_facts"]["course_records"][0]
            assert record["notice_clock"] == "16:38"
            assert record.get("report_time") == (at(16) if expected == OK else None)


async def test_earliest_writing_wins_in_either_order_without_model():
    from test_lx0609_evidence_first_060401 import _ScriptedFakeLlmClient

    docs = [note("血钾2.8，已查看患者。", hour=h, identifier=str(h)) for h in (18, 16)]
    for ordered in (docs, docs[::-1]):
        client = _ScriptedFakeLlmClient([], model="never-required")
        result = await exercise((TIME, HAS), {"daily_course_record": ordered, "labtest_item_report": [K]}, client)
        assert not client.calls
        for row in result.values():
            assert row["status"] == OK
            assert row["customer_display_facts"]["event_results"][0]["record_time"] == at(16)


async def test_unmatched_document_does_not_erase_an_independent_match():
    good = note("血钾2.8，已查看患者。")
    bad = dict(note("血钾2.8，已查看患者。", identifier="X"), test_id="other")
    for ordered in ([good, bad], [bad, good]):
        for row in (await check(ordered, [K])).values():
            assert row["status"] == OK
            assert sum("report_time" in r for r in row["customer_display_facts"]["course_records"]) == 1


async def test_key_conflicts_with_named_result():
    other = dict(K, test_id="T2", item_name="血钠", document_id="L2", result="110")
    bad = dict(note("血钠110，已查看患者。"), test_id="T1")
    for row in (await check([bad], [K, other])).values():
        assert (row["status"], row["reason_code"]) == (GAP, "association_failed")
        assert all("record_time" not in ev for ev in row["customer_display_facts"]["event_results"])
