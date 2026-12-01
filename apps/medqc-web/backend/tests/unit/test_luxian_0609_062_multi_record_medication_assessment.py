"""08-01-02 的多文书逐药判断，仅用离线合成文本和受控响应。"""

import pytest

from app.services.luxian_0609.extended_document.discharge_medication_extraction import SCHEMA_VERSION
from tests.unit.test_luxian_0609_062_document_evidence import (
    _TextKeyedMedicationClient,
    _document_refs,
    _evaluate_062,
)
from tests.unit.test_luxian_0609_062_prescription_consistency import _medication, _prescription_rows
from tests.unit.test_luxian_0609_discharge_medication_targeted_recheck import SequenceClient


def _dose_response(name, dose, judgement, quote):
    return {
        "schema_version": SCHEMA_VERSION,
        "state": "medications_present",
        "items": [{
            "drug_name": {"state": "present", "quote": name},
            "dose": {"judgement": judgement, "quote": dose, "evidence_quote": quote},
            "route": {"state": "present", "quote": "口服"},
            "medication_time": {"state": "present", "quote": "每日一次"},
        }],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("same_item", [True, False])
async def test_parenthesized_name_shares_dose_only_for_formal_alias(same_item):
    generic, brand = "阿托伐他汀钙片", "立普妥"
    phrase = f"{generic}（{brand}）每次20mg"
    order = phrase + "，口服，每日一次。"
    rx = _prescription_rows(generic) if same_item else _prescription_rows(generic, brand)
    if same_item:
        rx["inpat_prescription_item"][0]["brand_name"] = brand
    response = _dose_response(generic, "每次20mg", "complete", phrase)
    client = _TextKeyedMedicationClient({order: response})
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},), **rx,
    }, llm_client=client)
    assert final["status"] == ("compliant" if same_item else "data_gap")
    assert run.llm_call_count == len(client.calls) == (1 if same_item else 2)


@pytest.mark.asyncio
async def test_two_documents_reserve_first_reads_and_keep_confirmed_defect():
    documents, labels = [], {}
    for name in ("甲药", "乙药"):
        order = f"{name}每次1片，口服，每日一次。"
        documents.append({"document_id": name, "discharge_order": order})
        labels[order] = _dose_response(name, None, "missing", name)
    documents.append({"document_id": "结构化", "discharge_medications": [{**_medication("丙药"), "dose": ""}]})
    client = _TextKeyedMedicationClient(labels)
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": documents, **_prescription_rows("甲药", "乙药", "丙药"),
    }, llm_client=client)
    assert run.llm_call_count == len(client.calls) == 2
    facts = final["customer_display_facts"]
    assert final["status"] == "non_compliant"
    assert {item["drug_name"] for item in facts["medication_issues"]} == {"丙药"}
    assert {item["drug_name"] for item in facts["pending_medications"]} == {"甲药", "乙药"}


@pytest.mark.asyncio
async def test_unread_third_document_cannot_be_reported_as_complete():
    documents, labels = [], {}
    for name in ("甲药", "乙药", "丙药"):
        phrase = name + "每次1片"
        order = phrase + "，口服，每日一次。"
        documents.append({"document_id": name, "discharge_order": order})
        labels[order] = _dose_response(name, "每次1片", "complete", phrase)
    client = _TextKeyedMedicationClient(labels)
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": documents, **_prescription_rows("甲药", "乙药", "丙药"),
    }, llm_client=client)
    assert run.llm_call_count == len(client.calls) == 2
    assert final["status"] == "data_gap"
    assert not final["customer_display_facts"].get("missing_drug_names")


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_covers_dose,expected", [(True, "compliant"), (False, "data_gap")])
async def test_short_proportional_quote_requires_targeted_recheck(retry_covers_dose, expected):
    instruction = "甲药按每500ml排出液体口服1g"
    order = f"出院带药：{instruction}，每日一次。"
    client = SequenceClient([
        _dose_response("甲药", None, "missing", "甲药"),
        _dose_response("甲药", None, "missing", instruction if retry_covers_dose else "甲药"),
    ])
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},),
        **_prescription_rows("甲药"),
    }, llm_client=client)
    assert final["status"] == expected
    assert len(client.calls) == run.llm_call_count == 2
    if not retry_covers_dose:
        pending, = final["customer_display_facts"]["pending_medications"]
        assert pending["drug_name"] == "甲药"


@pytest.mark.asyncio
@pytest.mark.parametrize("slash", ["/", "／"])
async def test_documented_proportional_daily_amount_is_sufficient(slash):
    instruction = f"甲药按每500ml排出液体口服1g{slash}天"
    order = f"出院带药：{instruction}，每日一次。"
    client = SequenceClient([_dose_response("甲药", None, "missing", instruction)])
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},),
        **_prescription_rows("甲药"),
    }, llm_client=client)
    assert final["status"] == "compliant"
    assert len(client.calls) == run.llm_call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("dose,instruction,time", [
    ("1g/天", "甲药1g/天，分三次口服", "分三次"),
    ("1g／天，分三次口服", "甲药1g／天，分三次口服", "分三次"),
    ("1g/d", "甲药1g/d，口服", "/d"),
    ("每次1片，2次/天", "甲药每次1片，2次/天，口服", "2次/天"),
    ("每次1片（规格0.1g/片）", "甲药每次1片（规格0.1g/片），每日一次，口服", "每日一次"),
    ("1g", "甲药1g／天，规格0.1g/片，分三次口服", "分三次"),
    ("1g", "甲药1g／天，规格0.2g/片，分三次口服", "分三次"),
])
async def test_dose_and_time_are_read_as_written(dose, instruction, time):
    order = f"出院带药：{instruction}。"
    response = _dose_response("甲药", dose, "complete", instruction)
    response["items"][0]["medication_time"]["quote"] = time
    client = SequenceClient([response])
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},),
        **_prescription_rows("甲药"),
    }, llm_client=client)
    assert final["status"] == "compliant"
    assert len(client.calls) == run.llm_call_count == 1


@pytest.mark.asyncio
async def test_amount_and_route_without_time_only_report_missing_time():
    response = _dose_response("甲药", "1g", "complete", "甲药 1g")
    response["items"][0]["medication_time"] = {"state": "missing", "quote": None}
    _, _, _, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": "甲药 1g，口服。"},),
        **_prescription_rows("甲药"),
    }, llm_client=SequenceClient([response]))
    assert final["status"] == "non_compliant"
    assert final["customer_display_facts"]["missing_fields"] == ["duration"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pack,claimed", [
    ("规格0.1g/片", "1g"), ("规格0.1g/片", "0.1g"), ("规格0.1g/片", "0.1g/片"),
    ("100片/瓶", "100片"), ("每瓶100片", "100片"), ("规格5000单位/支", "5000单位"),
])
async def test_package_alone_cannot_verify_a_claimed_amount(pack, claimed):
    instruction = f"甲药{pack}，每日一次，口服"
    response = _dose_response("甲药", claimed, "complete", instruction)
    repaired = _dose_response("甲药", None, "missing", instruction)
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": instruction},),
        **_prescription_rows("甲药"),
    }, llm_client=SequenceClient([response, repaired]))
    assert final["status"] == "non_compliant"
    assert final["customer_display_facts"]["missing_fields"] == ["dose"]
    assert run.llm_call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("dose,unit,missing", [
    ("100片/瓶", "", True), ("每瓶100片", "", True), ("100", "片/瓶", True),
    ("每次1片（每瓶100片）", "", False),
])
async def test_structured_dose_distinguishes_pack_from_instructions(dose, unit, missing):
    item = {**_medication("甲药"), "dose": dose, "dose_unit": unit}
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_medications": [item]},),
        **_prescription_rows("甲药"),
    }, llm_client=SequenceClient([]))
    assert run.llm_call_count == 0
    assert final["status"] == ("non_compliant" if missing else "compliant")
    assert final["customer_display_facts"]["missing_fields"] == (["dose"] if missing else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [True, False])
@pytest.mark.parametrize("short_quote", ["甲药", "甲药口服"])
async def test_short_missing_dose_needs_instruction(verified, short_quote):
    instruction = "甲药口服，每次1片，每日一次"
    short = _dose_response("甲药", None, "missing", short_quote)
    full = _dose_response("甲药", "每次1片", "complete", instruction)
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": instruction},),
        **_prescription_rows("甲药"),
    }, llm_client=SequenceClient([short, full if verified else short]))
    assert final["status"] == ("compliant" if verified else "data_gap")
    assert run.llm_call_count == 2


@pytest.mark.asyncio
async def test_daily_rate_and_explicit_single_dose_in_same_instruction():
    instruction = "甲药1g／天，每次1g"
    order = f"出院带药：{instruction}，口服，每日一次。"
    client = SequenceClient([_dose_response("甲药", "1g", "complete", instruction)])
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},),
        **_prescription_rows("甲药"),
    }, llm_client=client)
    assert final["status"] == "compliant"
    assert len(client.calls) == run.llm_call_count == 1


@pytest.mark.asyncio
async def test_proportional_dose_of_unextracted_neighbor_with_second_complete_document():
    order = "出院带药：甲药口服，每日一次，乙药按每500ml排出液体口服1g，每日一次。"
    response = _dose_response("甲药", None, "missing", "甲药口服，每日一次")
    _, _, _, _, final = await _evaluate_062({
        "discharge_record": (
            {"document_id": "d1", "discharge_order": order},
            {"document_id": "d2", "discharge_medications": [_medication("乙药")]},
        ),
        **_prescription_rows("甲药", "乙药"),
    }, llm_client=_TextKeyedMedicationClient({order: response}))
    assert final["status"] == "non_compliant"
    issue, = final["customer_display_facts"]["medication_issues"]
    assert (issue["drug_name"], issue["field"], issue["reason"]) == ("甲药", "dose", "missing")
    assert "1g" not in issue["quote"]


@pytest.mark.asyncio
@pytest.mark.parametrize("instruction,expected", [
    ("甲药按每500ml排出液体，口服1g", "compliant"),
    ("甲药，口服，按每500ml排出液体补充1g", "compliant"),
    ("甲药按每500ml排出液体暂不口服1g", "non_compliant"),
])
async def test_only_affirmative_proportional_dose_in_this_drugs_quote_can_correct_missing(instruction, expected):
    order = f"出院带药：{instruction}，每日一次。"
    response = _dose_response("甲药", None, "missing", instruction)
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},),
        **_prescription_rows("甲药"),
    }, llm_client=_TextKeyedMedicationClient({order: response}))
    assert final["status"] == expected
    assert run.llm_call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("instruction,dose", [
    ("甲药、乙药各服半片", "半片"),
    ("甲药、乙药，两药各服半片", "半片"),
    ("甲药、乙药，两药各服半片", "两药各服半片"),
])
async def test_group_dose_with_or_without_explicit_reference_to_the_pair(instruction, dose):
    order = f"出院带药：{instruction}，口服，每日一次。"
    response = _dose_response("甲药", dose, "complete", instruction)
    response["items"] += _dose_response("乙药", dose, "complete", instruction)["items"]
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},),
        **_prescription_rows("甲药", "乙药"),
    }, llm_client=_TextKeyedMedicationClient({order: response}))
    assert final["status"] == "compliant"
    assert run.llm_call_count == 1


@pytest.mark.asyncio
async def test_cropping_one_name_from_a_three_drug_list_cannot_identify_an_unspecified_pair():
    instruction = "甲药、乙药、丙药，两药各服半片"
    order = f"出院带药：{instruction}，口服，每日一次。"
    response = _dose_response("甲药", "半片", "ambiguous", instruction)
    for name in ("乙药", "丙药"):
        response["items"] += _dose_response(name, "半片", "complete", "乙药、丙药，两药各服半片")["items"]
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},),
        **_prescription_rows("甲药", "乙药", "丙药"),
    }, llm_client=_TextKeyedMedicationClient({order: response}))
    assert final["status"] == "data_gap"
    assert {item["drug_name"] for item in final["customer_display_facts"]["pending_medications"]} == {
        "甲药", "乙药", "丙药",
    }
    assert run.llm_call_count == 2


@pytest.mark.asyncio
async def test_empty_dose_quote_with_grounded_context_only_leaves_one_drug_pending():
    order = "出院带药：甲药口服，每日一次；乙药每次1片，口服，每日一次。"
    response = _dose_response("甲药", "", "complete", "甲药口服，每日一次")
    response["items"] += _dose_response("乙药", "每次1片", "complete", "乙药每次1片")["items"]
    _, _, run, _, final = await _evaluate_062({
        "discharge_record": ({"document_id": "d1", "discharge_order": order},),
        **_prescription_rows("甲药", "乙药"),
    }, llm_client=_TextKeyedMedicationClient({order: response}))
    assert final["status"] == "data_gap"
    pending, = final["customer_display_facts"]["pending_medications"]
    assert (pending["drug_name"], pending["field"], pending["reason"]) == ("甲药", "dose", "unverified")
    assert run.llm_call_count == 2


@pytest.mark.asyncio
async def test_pending_items_from_two_documents_survive_customer_projection():
    rows = []
    responses = {}
    for prefix, count in (("甲", 11), ("乙", 10)):
        names = [f"合成{prefix}{index:02d}药" for index in range(count)]
        order = "出院带药：" + "；".join(names) + "。"
        rows.append({"document_id": prefix, "discharge_order": order})
        responses[order] = {
            "schema_version": SCHEMA_VERSION,
            "state": "medications_present",
            "items": [{
                "drug_name": {"state": "present", "quote": name},
                "dose": {"judgement": "ambiguous", "quote": None, "evidence_quote": name},
                "route": {"state": "uncertain", "quote": None},
                "medication_time": {"state": "uncertain", "quote": None},
            } for name in names],
        }
    _, _, _, _, final = await _evaluate_062(
        {"discharge_record": tuple(rows)}, llm_client=_TextKeyedMedicationClient(responses),
    )
    assert final["status"] == "data_gap"
    facts = final["customer_display_facts"]
    assert facts["medication_count"] == 21
    assert len({(item["drug_name"], item["field"]) for item in facts["pending_medications"]}) == 63


TEXT = "出院带药：合成乙药每次1/2，口服，每日一次。"
DEFECT = _dose_response("合成乙药", "每次1/2", "unit_missing", "合成乙药每次1/2")
TEXT_ROW = {"document_id": "dose-defect", "discharge_order": TEXT}
REST_ROW = {"document_id": "rest", "discharge_order": "注意休息。"}
STRUCTURED_ROW = {
    "document_id": "structured",
    "discharge_medications": [_medication("合成丁药")],
    "discharge_order": "出院带药：合成丁药，每次1片，口服，每日一次。",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [(REST_ROW,), (STRUCTURED_ROW, REST_ROW)])
async def test_selected_text_keeps_its_dose_judgement_and_verbatim_quote(extra):
    client = _TextKeyedMedicationClient({TEXT: DEFECT})
    snapshot, materials, run, _, final = await _evaluate_062(
        {"discharge_record": (TEXT_ROW, *extra)}, llm_client=client
    )

    assert final["status"] == "non_compliant"
    facts = final["customer_display_facts"]
    assert facts["missing_fields"] == ["dose"]
    assert facts["medication_count"] == 1 + (STRUCTURED_ROW in extra)
    assert facts["medication_issues"] == [{
        "drug_name": "合成乙药", "field": "dose", "reason": "unit_missing",
        "quote": "合成乙药每次1/2", "dose_quote": "每次1/2",
    }]
    assert {item["source_document_id"] for item in final["customer_evidence"]} == {
        row["document_id"] for row in (TEXT_ROW, *extra) if row != REST_ROW
    }
    assert run.llm_call_count == len(client.calls) == 1
    assert run.decisions[0].positive_document_refs == (
        _document_refs(snapshot, materials)["dose-defect"],
    )


@pytest.mark.asyncio
async def test_distinct_texts_preserve_pending_and_defect_alongside_prescription_omission():
    pending_text = "出院带药：合成甲药口服，每日一次，剂量待定。"
    pending = _dose_response("合成甲药", None, "ambiguous", "合成甲药口服，每日一次，剂量待定")
    client = _TextKeyedMedicationClient({TEXT: DEFECT, pending_text: pending})
    _, _, _, _, final = await _evaluate_062({
        "discharge_record": (
            TEXT_ROW, {"document_id": "pending", "discharge_order": pending_text}, REST_ROW,
        ),
        **_prescription_rows("合成乙药", "合成甲药", "合成丙药"),
    }, llm_client=client)

    assert final["status"] == "non_compliant"
    facts = final["customer_display_facts"]
    assert facts["missing_drug_names"] == ["合成丙药"]
    assert facts["medication_issues"][0]["quote"] == "合成乙药每次1/2"
    assert facts["pending_medications"] == [{
        "drug_name": "合成甲药", "field": "dose", "reason": "ambiguous",
        "quote": "合成甲药口服，每日一次，剂量待定",
    }]
    assert "rest" not in {item.get("source_document_id") for item in final["customer_evidence"]}


@pytest.mark.asyncio
async def test_unassessed_named_document_and_proven_defect_remain_visible_together():
    other_text = "出院带药：合成甲药，医嘱未写明细。"
    client = _TextKeyedMedicationClient({
        TEXT: DEFECT,
        other_text: {"schema_version": SCHEMA_VERSION, "state": "uncertain", "items": []},
    })
    _, _, _, _, final = await _evaluate_062({
        "discharge_record": (TEXT_ROW, {"document_id": "unassessed", "discharge_order": other_text}),
        **_prescription_rows("合成乙药", "合成甲药"),
    }, llm_client=client)

    assert final["status"] == "non_compliant"
    facts = final["customer_display_facts"]
    assert facts["unassessed_drug_names"] == ["合成甲药"]
    assert facts["prescription_medication_count"] == 2
    assert facts["missing_drug_names"] == []
    assert facts["medication_issues"][0]["quote"] == "合成乙药每次1/2"


@pytest.mark.asyncio
async def test_explicit_no_drugs_cannot_exempt_another_document_with_prescribed_drug():
    refusal = "明确无出院带药。"
    written = "出院带药：合成甲药每次1片。"
    absent = {"schema_version": SCHEMA_VERSION, "state": "no_medications", "items": []}
    client = _TextKeyedMedicationClient({refusal: absent, written: absent})
    _, _, _, _, final = await _evaluate_062({
        "discharge_record": (
            {"document_id": "refusal", "discharge_order": refusal},
            {"document_id": "written", "discharge_order": written},
        ),
        **_prescription_rows("合成甲药", "合成丙药"),
    }, llm_client=client)

    assert final["status"] == "non_compliant"
    facts = final["customer_display_facts"]
    assert facts["missing_drug_names"] == ["合成丙药"]
    assert facts["unassessed_drug_names"] == ["合成甲药"]
    assert facts["missing_fields"] == ["drug_name"]


@pytest.mark.asyncio
async def test_repeated_generic_advice_does_not_hide_independent_structured_evidence():
    generic = "出院后继续服药。"
    client = _TextKeyedMedicationClient({
        generic: {"schema_version": SCHEMA_VERSION, "state": "uncertain", "items": []},
    })
    _, _, run, _, final = await _evaluate_062({"discharge_record": (
        STRUCTURED_ROW,
        {"document_id": "generic-first", "discharge_order": generic},
        {"document_id": "generic-second", "discharge_order": generic},
    )}, llm_client=client)

    assert final["status"] == "compliant"
    assert run.llm_call_count == len(client.calls) == 1
    assert final["customer_evidence"] == [{
        "source_type": "discharge_record", "source_document_id": "structured",
    }]


@pytest.mark.asyncio
async def test_equal_medication_text_is_checked_once_and_bound_to_each_document():
    client = _TextKeyedMedicationClient({TEXT: DEFECT})
    snapshot, materials, run, _, final = await _evaluate_062({"discharge_record": (
        STRUCTURED_ROW, TEXT_ROW, {**TEXT_ROW, "document_id": "another-dose-defect"},
    )}, llm_client=client)

    assert final["status"] == "non_compliant"
    assert run.llm_call_count == len(client.calls) == 1
    refs = _document_refs(snapshot, materials)
    assert set(run.decisions[0].positive_document_refs) == {
        refs["dose-defect"], refs["another-dose-defect"],
    }
