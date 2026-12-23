"""危急值按记录书写时刻核对。旧模型的回复、正文动作日期及其引文不能改变书写时间。"""

import json

import pytest

from app.services.luxian_0609.extended_document.critical_value_disposition_extraction import (
    LEGACY_SCHEMA_VERSION,
    MULTI_EVENT_V2,
    SCHEMA_VERSION,
    extract_critical_value_disposition_facts,
)
from app.services.material_review import material_review
from test_lx0609_evidence_first_060401 import _fake_generate_response, _ScriptedFakeLlmClient
from test_qc_poc_material_to_verdict import BAD, ERR, GAP, HAS, L2, LAB, OK, TIME, at, exercise

pytestmark = pytest.mark.asyncio


def event(quote, stamp, first="unknown", state="performed"):
    return dict(execution_state=state, first_disposition_state=first,
                quote=quote, disposition_time_quote=stamp,
                first_basis_quote="首次" if first == "confirmed" else None)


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
async def test_action_times_do_not_replace_document_time(actions, status, hour):
    client = _ScriptedFakeLlmClient([reply(("cv1", actions))], model=f"events-{hour}-{status}")
    for _ in range(2):
        result = await exercise((TIME, HAS), material(*actions), client)
        assert result[TIME]["status"] == GAP and result[HAS]["status"] == OK
        record, = result[TIME]["customer_display_facts"]["event_results"]
        assert record["record_time"] == at(19) and record["interval_hours"] == 9
        assert "disposition_time" not in record
    assert not client.calls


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
    for row in result.values():
        assert row["status"] == GAP
        assert len(row["customer_display_facts"]["event_results"]) == 2
        assert all("record_time" not in e for e in row["customer_display_facts"]["event_results"])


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
    assert res[TIME]["status"] == GAP and res[HAS]["status"] == OK
    assert res[TIME]["customer_display_facts"]["event_results"][0]["record_time"] == at(19)
    assert not client.calls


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
    ("2026 年 6 月 1 日 ", "12:00"),
    ("2026 / 6 / 1 ", "12:00"),
    ("血钾2.8，2026.6.1 ", "12:00"),
])
@pytest.mark.parametrize("legacy", [False, True])
async def test_earlier_action_does_not_move_later_document_date(prefix, stamp, legacy):
    action = event(f"{prefix}12:00首次有效处置，已予补钾。", stamp, "confirmed")
    rows = material(action)
    rows["crisis_value_record"][0]["record_time"] = at(19, day=2)
    if legacy:
        action.pop("first_basis_quote")
    response = _fake_generate_response(json.dumps({
        "schema_version": LEGACY_SCHEMA_VERSION,
        "documents": [dict(action, document_ref="cv1")],
    }, ensure_ascii=False)) if legacy else reply(("cv1", [action]))
    client = _ScriptedFakeLlmClient([response], model=f"date-{prefix}-{legacy}")
    result = await exercise((TIME, HAS), rows, client)
    assert result[TIME]["status"] == GAP and result[HAS]["status"] == OK
    assert result[TIME]["customer_display_facts"]["event_results"][0]["record_time"] == at(19, day=2)
    assert not client.calls


async def test_unlinked_crisis_document_requires_an_explicit_item_and_unique_value():
    # 生产专表通常没有 test_id/report_id，经 LLM 语义匹配并守硬边界；多份同值报告或不同数值保持待核。
    import json
    action = event("血钾2.8 mmol/L危急值，12:00已予补钾。", "12:00")
    lab = dict(LAB, result="2.8")
    rows = material(action, labs=(lab,))
    doc = rows["crisis_value_record"][0]
    doc.pop("test_id")
    doc["record_datetime"] = doc.pop("record_time")

    class _MatchClient:
        def __init__(self, res):
            self.res = res

        async def generate(self, prompt, **kwargs):
            return {"choices": [{"message": {"content": json.dumps({"results": self.res}, ensure_ascii=False)}}]}

    for labs, status, llm_res in [
        ([lab], OK, [{"event_id": "E1", "status": "matched", "doc_id": "D1", "evidence_quote": "血钾2.8 mmol/L危急值"}]),
        ([dict(lab, result="2.5")], GAP, [{"event_id": "E1", "status": "not_found", "doc_id": "", "evidence_quote": ""}]),
        ([lab, dict(lab, document_id="L3", test_id="T3")], GAP, [
            {"event_id": "E1", "status": "ambiguous", "doc_id": "", "evidence_quote": ""},
            {"event_id": "E2", "status": "ambiguous", "doc_id": "", "evidence_quote": ""},
        ]),
    ]:
        result = await exercise((TIME, HAS), dict(rows, labtest_item_report=labs), _MatchClient(llm_res))
        assert result[TIME]["status"] == GAP and result[HAS]["status"] == status


async def test_document_key_cannot_claim_actions_for_another_critical_event():
    actions = [event("12:00首次有效处置低钠，已补钠。", "12:00", "confirmed"),
               event("18:00处理低钾，已补钾。", "18:00")]
    client = _ScriptedFakeLlmClient([reply(("cv1", actions))], model="mixed-actions")
    result = await exercise((TIME, HAS), material(*actions, labs=(LAB, L2)), client)
    assert result[TIME]["status"] == result[HAS]["status"] == GAP
    events = result[TIME]["customer_display_facts"]["event_results"]
    assert [(ev["critical_item_names"], ev.get("record_time")) for ev in events] == [
        (["血钾"], at(19)), (["血钠"], None),
    ]
    assert not client.calls


async def test_truncated_answer_is_not_a_clinical_result():
    response = reply(("cv1", [EARLY]))
    response["choices"][0]["finish_reason"] = "length"
    client = _ScriptedFakeLlmClient([response], model="length")
    result = await exercise((TIME, HAS), material(EARLY), client)
    assert not client.calls
    assert result[TIME]["status"] == GAP and result[HAS]["status"] == OK
    assert result[TIME]["customer_display_facts"]["event_results"][0]["record_time"] == at(19)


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


@pytest.mark.parametrize("basis", [None, "", "。", "18:00", "首次", "18:00已予补钾处置。", "已予补钾处置"])
async def test_unsupported_first_flag_preserves_action_without_accusing_delay(basis):
    action = dict(event("18:00已予补钾处置。", "18:00", "confirmed"), first_basis_quote=basis)
    rows = material(action)
    # 同篇其他事件有“首次”，当前项仍不能借用。
    rows["crisis_value_record"][0]["record_content"] += "首次复查安排在明日。"
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model=f"basis-{basis}")
    result = await exercise((TIME, HAS), rows, client)
    timing = result[TIME]
    assert (timing["status"], timing["reason_code"]) == (GAP, "linkage_unresolved")
    ev, = timing["customer_display_facts"]["event_results"]
    assert (ev["outcome"], ev["record_time"]) == ("late_disposition_unconfirmed", at(19))
    assert result[HAS]["status"] == OK and not client.calls


@pytest.mark.parametrize("version", [LEGACY_SCHEMA_VERSION, MULTI_EVENT_V2, SCHEMA_VERSION])
async def test_missing_order_excerpt_cannot_upgrade_first_in_current_execution(version):
    action = event("18:00已予补钾处置。", "18:00", "confirmed")
    action.pop("first_basis_quote")
    doc = dict(action, document_ref="cv1") if version == LEGACY_SCHEMA_VERSION else dict(
        document_ref="cv1", events=[action],
    )
    response = _fake_generate_response(json.dumps({
        "schema_version": version, "documents": [doc],
    }, ensure_ascii=False))
    client = _ScriptedFakeLlmClient([response], model=version)
    result = await exercise((TIME, HAS), material(action), client)
    assert result[TIME]["status"] == GAP and result[HAS]["status"] == OK
    assert not client.calls


@pytest.mark.parametrize("basis", ["第一次", "此前未做任何处置"])
async def test_model_order_excerpt_cannot_declare_first_record(basis):
    action = dict(event(f"{basis}，18:00已予补钾处置。", "18:00", "confirmed"), first_basis_quote=basis)
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model=basis)
    result = await exercise((TIME, HAS), material(action), client)
    assert (result[TIME]["status"], result[TIME]["reason_code"]) == (GAP, "linkage_unresolved")
    assert result[HAS]["status"] == OK and not client.calls


@pytest.mark.parametrize("structured,hour,expected", [(False, 12, OK), (True, 18, BAD), (False, 18, GAP)])
async def test_no_order_excerpt_does_not_override_direct_time_evidence(structured, hour, expected):
    action = dict(event(f"{hour}:00已予补钾处置。", f"{hour}:00", "confirmed"), first_basis_quote=None)
    rows = material(action)
    if structured:
        rows["crisis_value_record"][0]["first_disposition_time"] = at(hour)
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model=f"first-{hour}-{structured}")
    result = await exercise((TIME, HAS), rows, client)
    assert result[TIME]["status"] == (BAD if structured else GAP) and result[HAS]["status"] == OK
    assert not client.calls


@pytest.mark.parametrize("prefix", ["2026 年 2 月 30 日 ", "2026 年 6 月某日 ", "2026/06/xx ", "昨日今日"])
async def test_unresolved_calendar_anchor_cannot_use_document_day(prefix):
    action = event(f"{prefix}12:00首次有效处置，已予补钾。", "12:00", "confirmed")
    rows = material(action)
    rows["crisis_value_record"][0]["record_time"] = at(19, day=2)
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model=f"invalid-{prefix}")
    timing = (await exercise((TIME, HAS), rows, client))[TIME]
    assert timing["status"] == GAP
    assert "disposition_time" not in timing["customer_display_facts"]["event_results"][0]


@pytest.mark.parametrize("separator", ["。", "；", "，", "\n"])
async def test_late_clock_from_another_clause_cannot_borrow_first_action(separator):
    action = event(f"12:00首次有效处置，已予补钾{separator}18:00为补记时间。", "18:00", "confirmed")
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model=f"clock-{separator}")
    timing = (await exercise((TIME, HAS), material(action), client))[TIME]
    assert timing["status"] == GAP
    assert "disposition_time" not in timing["customer_display_facts"]["event_results"][0]


async def test_two_actions_in_the_same_sentence_preserve_separate_grounded_quotes():
    one = event("12:00已予补钾处置", "12:00")
    two = event("18:00复查后再次予补钾治疗", "18:00", "not_first")
    rows = material(one, two)
    rows["crisis_value_record"][0]["record_content"] = one["quote"] + "，" + two["quote"] + "。"
    client = _ScriptedFakeLlmClient([reply(("cv1", [one, two]))], model="one-sentence")
    timing = (await exercise((TIME, HAS), rows, client))[TIME]
    assert timing["status"] == GAP and not client.calls
    assert timing["customer_display_facts"]["event_results"][0]["record_time"] == at(19)


@pytest.mark.parametrize("duplicates", [1, 2])
async def test_full_deidentified_quote_is_only_mapped_when_unique(duplicates):
    quote = "患者姓名：[患者姓名已脱敏]，18:00首次有效处置，已予补钾。"
    action = event(quote, "18:00", "confirmed")
    rows = material(action)
    rows["crisis_value_record"][0]["record_content"] = quote.replace("[患者姓名已脱敏]", "张测试") * duplicates
    response = reply(("cv1", [action]))
    client = _ScriptedFakeLlmClient([response, response], model=f"redacted-{duplicates}")
    result = await exercise((TIME, HAS), rows, client)
    assert "张测试" not in json.dumps(result, ensure_ascii=False)
    assert not client.calls
    assert result[TIME]["status"] == GAP and result[HAS]["status"] == OK


@pytest.mark.parametrize("quote,time_span,expected", [
    ("2026-06-01\n12:00首次有效处置，已予补钾。", "12:00", OK),
    ("2026-06-01 10:00接报；12:00首次有效处置，已予补钾。", "12:00", GAP),
    ("12:00首次有效处置，已予补钾（2026年6月1日）。", "12:00", GAP),
    ("6.1日12:00首次有效处置，已予补钾。", "12:00", OK),
    ("6月1日；12:00首次有效处置，已予补钾。", "12:00", GAP),
    ("12:00首次有效处置，已予补钾。", "12:00", GAP),
    ("昨晚12:00首次有效处置，已予补钾。", "12:00", GAP),
    ("6月2日，12:00首次有效处置，已予补钾（2026年6月1日）。", "12:00", GAP),
    ("12:00首次有效处置，已予补钾（2026年6月2日）。", "12:00", GAP),
    # 相同正文，只有实际时间引文明确把日期和动作一起定位，才支持跨日判断。
    ("12:00首次有效处置，已予补钾（2026年6月1日）。", "12:00首次有效处置，已予补钾（2026年6月1日）", OK),
    ("12:00首次有效处置，已予补钾（2026年6月2日）。", "12:00首次有效处置，已予补钾（2026年6月2日）", BAD),
    ("6月1日12:00首次有效处置，已予补钾。", "6月1日12:00", OK),
    ("6月2日12:00首次有效处置，已予补钾。", "6月2日12:00", BAD),
    ("2026-06-01 10:00接报；6月1日12:00首次有效处置，已予补钾。", "6月1日12:00", OK),
    ("12:00首次补钾，计划复查（6月2日）。", "12:00", GAP),
    ("12:00首次补钾，补记（6月2日）。", "12:00", GAP),
])
async def test_calendar_day_is_resolved_separately_from_action_excerpt(quote, time_span, expected):
    action = event(quote, time_span, "confirmed")
    rows = material(action)
    rows["crisis_value_record"][0]["record_time"] = at(19, day=2)
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model=f"calendar-{quote}")
    timing = (await exercise((TIME, HAS), rows, client))[TIME]
    assert timing["status"] == GAP and not client.calls
    ev, = timing["customer_display_facts"]["event_results"]
    assert ev["record_time"] == at(19, day=2) and ev["interval_hours"] == 33
    assert not ev.get("disposition_time")


@pytest.mark.parametrize("source", ["daily_course_record", "senior_course_record"])
async def test_course_only_clock_does_not_prove_next_day_implementation(source):
    action = event("血钾危急值2.8，12:00首次有效处置，已予补钾。", "12:00", "confirmed")
    rows = material(action, source=source)
    rows[source][0]["record_time"] = at(19, day=2)
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model=f"calendar-{source}")
    timing = (await exercise((TIME, HAS), rows, client))[TIME]
    assert timing["status"] == GAP
    # #05 B（MEDQC-611 确认口径）：覆盖未证时已成熟未处置报 candidate_scope_incomplete（不再错报 source_empty）。
    assert timing["reason_code"] == "candidate_scope_incomplete" and not client.calls


@pytest.mark.parametrize("flag", ["UNK", "HH", "LL", "危急值"])
async def test_unknown_lab_flag_does_not_prove_absent_trigger(flag):
    rows = {"labtest_item_report": [dict(LAB, abnormal_indicator=flag)]}
    result = await exercise((TIME, HAS), rows)
    assert all((r["status"], r["reason_code"]) == (GAP, "required_field_missing") for r in result.values())


@pytest.mark.parametrize("flag", [None, "", "  ", "N", "H", "L", "A", "HI", "LI", "↑", "↓", "0", "1", "2"])
async def test_noncritical_flag_only_excludes_trigger_without_crisis_record(flag):
    rows = {"labtest_item_report": [dict(LAB, abnormal_indicator=flag)]}
    result = await exercise((TIME, HAS), rows)
    assert all(r["status"] == "not_applicable" for r in result.values())
    rows["crisis_value_record"] = [
        {"document_id": "C1", "record_content": "10:00接到血钾危急值，立即处置。", "record_datetime": at(11)}
    ]
    result = await exercise((TIME, HAS), rows)
    assert all((r["status"], r["reason_code"]) == (GAP, "association_failed") for r in result.values())

@pytest.mark.parametrize("before,after,expected", [
    ("", "，6月2日补记。", GAP),
    ("", "，计划6月2日复查。", GAP),
    ("6月2日补记：", "。", GAP),
    ("补记日期为6月2日，", "。", GAP),
    ("计划复查日期6月2日，", "。", GAP),
    ("6月2日补记：", "，已予补钾。", GAP),
    ("", "，复查（6月2日）。", GAP),
    ("6月1日", "。", OK),
    # 时刻引文只有 12:00，不能由其外部的任何日期单独证成跨日超时。
    ("6月2日", "。", GAP),
    ("补记日期为6月2日\n", "。", GAP),
    ("补记日期为6月2日 ", "。", GAP),
    ("计划复查日期6月2日\n", "。", GAP),
    ("计划复查日期6月2日", "。", GAP),
    ("6月2日\n", "。", GAP),
])
@pytest.mark.parametrize("whole", [False, True])
async def test_disposition_date_must_belong_to_action_timestamp(before, after, expected, whole):
    action_text = "12:00首次有效处置，已予补钾"
    body = before + action_text + after
    action = event(body if whole else action_text, "12:00", "confirmed")
    rows = material(action)
    rows["crisis_value_record"][0].update(record_time=at(19, day=2), record_content=body)
    client = _ScriptedFakeLlmClient([reply(("cv1", [action]))], model=f"attribution-{body}-{whole}")
    result = (await exercise((TIME, HAS), rows, client))[TIME]
    assert result["status"] == GAP and not client.calls
    ev, = result["customer_display_facts"]["event_results"]
    assert ev["record_time"] == at(19, day=2) and ev["interval_hours"] == 33
    assert not ev.get("disposition_time")

@pytest.mark.parametrize("separate", [False, True])
@pytest.mark.parametrize("sequence,expected", [
    ("not_first", BAD), ("unknown", GAP), ("confirmed", GAP),
])
async def test_undated_action_does_not_override_proven_first_when_explicitly_subsequent(separate, sequence, expected):
    from test_qc_poc_material_to_verdict import treatment

    first = event("6月1日18:00首次有效处置，已补钾。", "6月1日18:00", "confirmed")
    other = event({
        "not_first": "6月2日16:00再次补钾。",
        "unknown": "6月2日16:00已补钾。",
        "confirmed": "6月2日16:00首次有效处置，已补钾。",
    }[sequence], "16:00", sequence)
    rows = material(other) if separate else material(first, other)
    rows["crisis_value_record"][0]["record_time"] = at(19, day=2)
    if separate:
        rows["crisis_value_record"].insert(0, treatment(18, first=True))
    for reverse in [False, True]:
        actions = [other] if separate else [first, other]
        if reverse:
            actions.reverse()
        response = reply(("cv2" if separate else "cv1", actions))
        client = _ScriptedFakeLlmClient([response], model=f"sibling-{sequence}-{reverse}-{separate}")
        result = await exercise((TIME, HAS), rows, client)
        assert result[TIME]["status"] == (BAD if separate else GAP)
        assert result[HAS]["status"] == OK and not client.calls
        item, = result[TIME]["customer_display_facts"]["event_results"]
        if separate:
            assert (item["outcome"], item["interval_hours"]) == ("overdue", 8)
        else:
            assert item["record_time"] == at(19, day=2) and item["interval_hours"] == 33


@pytest.mark.parametrize("protocol", [True, False])
@pytest.mark.parametrize("marker", [None, "PH", "PL", "正文PH", "正文PL"])
async def test_hospital_critical_markers_in_mixed_lab_items(protocol, marker):
    # 同批大量未标记、普通异常，不能掩盖一项真正的 PH / PL。
    items = [dict(LAB, document_id=f"n{i}", abnormal_indicator=flag)
             for i, flag in enumerate([None, "", "A", "H", "L"])]
    if marker:
        item = dict(LAB, abnormal_indicator=None)
        if marker.startswith("正文"):
            item["record_content"] = f"血钾（{marker[-2:]}）"
        else:
            item["abnormal_indicator"] = marker
        items.append(item)
    for order in (items, items[::-1]):
        results = await exercise((TIME, HAS), {"labtest_item_report": order}, protocol=protocol)
        for result in results.values():
            if marker:
                assert result["status"] == GAP
                assert result["reason_code"] != "trigger_absent_complete"
            else:
                assert (result["status"], result["reason_code"]) == ("not_applicable", "trigger_absent_complete")


@pytest.mark.parametrize("row", [
    {"document_id": "L1", "test_id": "T1", "item_name": "血钾", "report_time": at(10)},
    {"document_id": "L1", "test_id": "T1", "abnormal_indicator": None},
])
async def test_missing_marker_column_or_unidentified_detail_is_not_an_unmarked_item(row):
    results = await exercise((TIME, HAS), {"labtest_item_report": [row]})
    assert all(r["status"] == GAP for r in results.values())
