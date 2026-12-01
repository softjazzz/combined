"""出院带药字段不确定的定向补核；全部输入均为合成文本。"""

import json

import pytest

from app.services.luxian_0609.extended_document.discharge_medication_extraction import (
    SCHEMA_VERSION,
    extract_discharge_medications,
)


TEXT = "出院带药：合成药甲，每次一片，口服。"


def _assertion(state: str, quote: str | None = None) -> dict[str, str | None]:
    return {"state": state, "quote": quote}


def _dose(
    judgement: str,
    quote: str | None = None,
    evidence_quote: str | None = "合成药甲，每次一片",
) -> dict[str, str | None]:
    return {"judgement": judgement, "quote": quote, "evidence_quote": evidence_quote}


def _payload(*, medication_time: str, medication_time_quote: str | None = None) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "state": "medications_present",
        "items": [{
            "drug_name": _assertion("present", "合成药甲"),
            "dose": _dose("complete", "每次一片", "合成药甲，每次一片"),
            "route": _assertion("present", "口服"),
            "medication_time": _assertion(medication_time, medication_time_quote),
        }],
    }


class SequenceClient:
    def __init__(self, payloads: list[dict]) -> None:
        self.payloads = payloads
        self.calls: list[tuple[str, dict]] = []

    async def generate(self, prompt: str, **kwargs) -> dict:
        index = len(self.calls)
        self.calls.append((prompt, kwargs))
        if index >= len(self.payloads):
            raise AssertionError("unexpected third protocol call")
        return {
            "choices": [{"message": {"content": json.dumps(self.payloads[index], ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 10 + index, "completion_tokens": 5 + index, "total_tokens": 15 + index * 2},
            "_api_time": 0.1 + index / 10,
        }


@pytest.mark.asyncio
async def test_targeted_recheck_can_resolve_unknown_time_to_explicit_missing():
    client = SequenceClient([
        _payload(medication_time="uncertain"),
        _payload(medication_time="missing"),
    ])

    result = await extract_discharge_medications(TEXT, client)

    assert result.state == "ready"
    assert result.medications[0]["duration"] is None
    assert result.field_assertions[0]["duration"] == "missing"
    assert result.llm_call_count == len(client.calls) == 2
    assert (result.prompt_tokens, result.completion_tokens, result.total_tokens) == (21, 11, 32)
    assert result.api_time == pytest.approx(0.3)
    retry_prompt, _ = client.calls[1]
    assert "items第1项medication_time" in retry_prompt
    assert "不能把uncertain或ambiguous默认改成missing" in retry_prompt
    assert "下一分号、句号或下一药名" in retry_prompt
    assert "后一药物的时间表达不得向前传播" in retry_prompt
    assert "合成药物甲，每次一片；合成药物乙，每次两片，每日一次" in retry_prompt
    assert retry_prompt.endswith(TEXT)


@pytest.mark.asyncio
async def test_targeted_recheck_accepts_source_evidence_for_time_and_optional_dose():
    text = "出院带药：合成药甲，每次一片，口服，每日一次。"
    first = _payload(medication_time="uncertain")
    first["items"][0]["dose"] = _dose("ambiguous", None, "合成药甲，每次一片")
    second = _payload(medication_time="present", medication_time_quote="每日一次")
    client = SequenceClient([first, second])

    result = await extract_discharge_medications(text, client)

    assert result.state == "ready"
    assert result.medications[0]["dose"] == "每次一片"
    assert result.medications[0]["duration"] == "每日一次"
    assert result.field_assertions[0]["dose"] == "present"
    assert result.field_assertions[0]["duration"] == "present"
    retry_prompt, _ = client.calls[1]
    assert "items第1项dose" in retry_prompt
    assert "items第1项medication_time" in retry_prompt
    assert "不得从药名、规格、邻药、处方或常识补写" in retry_prompt


@pytest.mark.asyncio
async def test_targeted_recheck_keeps_persistent_uncertainty_unknown():
    client = SequenceClient([
        _payload(medication_time="uncertain"),
        _payload(medication_time="uncertain"),
    ])

    result = await extract_discharge_medications(TEXT, client)

    assert result.state == "unknown"
    assert result.medications[0]["duration"] is None
    assert result.field_assertions[0]["duration"] == "uncertain"
    assert result.llm_call_count == len(client.calls) == 2


@pytest.mark.asyncio
async def test_explicit_proportional_dose_resolves_without_another_model_call():
    text = "出院带药：合成药甲，按每500ml排出液体口服1g，每日一次。"
    first = _payload(medication_time="present", medication_time_quote="每日一次")
    first["items"][0]["dose"] = _dose("ambiguous", None, "合成药甲，按每500ml排出液体口服1g")
    client = SequenceClient([first])

    result = await extract_discharge_medications(text, client)

    assert result.state == "ready"
    assert result.medications[0]["dose"] == "1g"
    assert result.field_assertions[0]["dose"] == "present"
    assert result.llm_call_count == len(client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "出院带药：合成药甲，500ml排出液体，1g包装，每日一次。",
    "出院带药：合成药甲，按每500ml排出液体；口服1g，每日一次。",
    "出院带药：合成药甲；合成药乙按每500ml排出液体口服1g。",
    "出院带药：合成药甲，按每500ml排出液体口服1g，按每1000ml排出液体口服2g。",
    "出院带药：合成药甲，按每500ml排出液体口服1g/天，每日一次。",
])
async def test_proportional_dose_does_not_cross_item_or_guess_ambiguous_amount(text):
    first = _payload(medication_time="present", medication_time_quote="每日一次" if "每日一次" in text else None)
    if "每日一次" not in text:
        first["items"][0]["medication_time"] = _assertion("missing")
    if "口服" not in text:
        first["items"][0]["route"] = _assertion("missing")
    first["items"][0]["dose"] = _dose("ambiguous", None, "合成药甲")
    client = SequenceClient([first, first])

    result = await extract_discharge_medications(text, client)

    assert result.state == "unknown"
    assert result.medications[0]["dose"] is None
    assert result.field_assertions[0]["dose"] == "uncertain"
    assert result.llm_call_count == len(client.calls) == 2


@pytest.mark.asyncio
async def test_explicit_proportional_dose_does_not_overwrite_verified_dose():
    text = "出院带药：合成药甲，每次2g；按每500ml排出液体口服1g，每日一次。"
    first = _payload(medication_time="present", medication_time_quote="每日一次")
    first["items"][0]["dose"] = _dose("complete", "每次2g", "合成药甲，每次2g")
    client = SequenceClient([first])

    result = await extract_discharge_medications(text, client)

    assert result.medications[0]["dose"] == "每次2g"
    assert result.field_assertions[0]["dose"] == "present"
    assert result.llm_call_count == 1


@pytest.mark.asyncio
async def test_targeted_recheck_accepts_explicit_course_after_the_whole_medication_list():
    text = "出院带药：合成药甲，每次一片，口服；以上药物使用7天。"
    second = _payload(medication_time="present")
    second["items"][0]["medication_time"] = _assertion("present", "7天")
    client = SequenceClient([_payload(medication_time="uncertain"), second])

    result = await extract_discharge_medications(text, client)

    assert result.state == "ready"
    assert result.medications[0]["duration"] == "7天"
    assert result.llm_call_count == len(client.calls) == 1


@pytest.mark.asyncio
async def test_explicit_group_course_does_not_skip_remaining_dose_recheck():
    text = "出院带药：合成药甲，每次一片，口服；以上药物使用7天。"
    first = _payload(medication_time="uncertain")
    first["items"][0]["dose"] = _dose("ambiguous", None, "合成药甲，每次一片")
    second = _payload(medication_time="uncertain")
    client = SequenceClient([first, second])
    result = await extract_discharge_medications(text, client)
    assert result.state == "ready"
    assert result.medications[0]["duration"] == "7天"
    assert result.medications[0]["dose"] == "每次一片"
    assert result.llm_call_count == len(client.calls) == 2
    assert "items第1项dose" in client.calls[1][0]


@pytest.mark.parametrize("text", [
    "合成药甲，每次一片，口服；以上药物使用7天。",  # 无显式带药列表
    "出院带药：其他药物；以上药物使用7天。合成药甲，每次一片，口服。",  # 目标在回指范围外
    "出院带药：合成药甲，每次一片，口服；若症状持续以上药物使用7天。",  # 附条件
    "出院带药：合成药甲，每次一片，口服；另一药物每日一次。",  # 另一项专属时间
])
@pytest.mark.asyncio
async def test_explicit_list_course_does_not_cross_scope_or_infer_from_adjacent_drug(text):
    client = SequenceClient([_payload(medication_time="uncertain"), _payload(medication_time="uncertain")])
    result = await extract_discharge_medications(text, client)
    assert result.state == "unknown"
    assert result.field_assertions[0]["duration"] == "uncertain"
    assert result.llm_call_count == 2


@pytest.mark.asyncio
async def test_targeted_recheck_does_not_overwrite_initially_verified_fields():
    second = _payload(medication_time="missing")
    second["items"][0]["dose"] = _dose("missing", None, "合成药甲，每次一片")
    second["items"][0]["route"] = _assertion("missing")
    client = SequenceClient([_payload(medication_time="uncertain"), second])

    result = await extract_discharge_medications(TEXT, client)

    assert result.state == "ready"
    assert result.medications[0] == {
        "drug_name": "合成药甲",
        "dose": "每次一片",
        "route": "口服",
        "duration": None,
    }
    assert result.field_assertions[0] == {
        "drug_name": "present",
        "dose": "present",
        "route": "present",
        "duration": "missing",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["drug_name", "count"])
async def test_targeted_recheck_rejects_medication_identity_drift(drift: str):
    second = _payload(medication_time="missing")
    if drift == "drug_name":
        second["items"][0]["drug_name"] = _assertion("present", "合成药")
        second["items"][0]["dose"] = _dose("complete", "每次一片", "合成药甲，每次一片")
    else:
        second["items"].append(dict(second["items"][0]))
    client = SequenceClient([_payload(medication_time="uncertain"), second])

    result = await extract_discharge_medications(TEXT, client)

    assert result.state == "unknown"
    assert result.medications[0]["drug_name"] == "合成药甲"
    assert result.field_assertions[0]["duration"] == "uncertain"
    assert result.llm_call_count == len(client.calls) == 2


@pytest.mark.asyncio
async def test_targeted_recheck_rejects_invalid_quote_and_preserves_initial_facts():
    invalid = _payload(medication_time="present", medication_time_quote="并不存在的时机")
    client = SequenceClient([_payload(medication_time="uncertain"), invalid])

    result = await extract_discharge_medications(TEXT, client)

    assert result.state == "unknown"
    assert result.medications[0]["dose"] == "每次一片"
    assert result.field_assertions[0]["duration"] == "uncertain"
    assert result.llm_call_count == len(client.calls) == 2


@pytest.mark.asyncio
async def test_targeted_recheck_transport_failure_preserves_initial_facts():
    class FailSecondClient(SequenceClient):
        async def generate(self, prompt: str, **kwargs) -> dict:
            if self.calls:
                self.calls.append((prompt, kwargs))
                raise TimeoutError("synthetic timeout")
            return await super().generate(prompt, **kwargs)

    client = FailSecondClient([_payload(medication_time="uncertain")])

    result = await extract_discharge_medications(TEXT, client)

    assert result.state == "unknown"
    assert result.medications[0]["dose"] == "每次一片"
    assert result.field_assertions[0]["duration"] == "uncertain"
    assert result.llm_call_count == len(client.calls) == 2


@pytest.mark.asyncio
async def test_quote_repair_and_uncertain_recheck_share_two_call_budget():
    invalid_quote = _payload(medication_time="uncertain")
    invalid_quote["items"][0]["dose"] = _dose("complete", "每次两片", "合成药甲，每次两片")
    client = SequenceClient([
        invalid_quote,
        _payload(medication_time="uncertain"),
    ])

    result = await extract_discharge_medications(TEXT, client)

    assert result.state == "unknown"
    assert result.llm_call_count == len(client.calls) == 2
    second_prompt, _ = client.calls[1]
    assert "上次校验失败" in second_prompt
    assert "仅定向复核这些不确定字段" not in second_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["top_level", "drug_name", "route_only", "time_and_route"])
async def test_noneligible_uncertainty_does_not_trigger_an_extra_call(case: str):
    if case == "top_level":
        payload = {"schema_version": SCHEMA_VERSION, "state": "uncertain", "items": []}
    else:
        payload = _payload(medication_time="missing")
        if case == "drug_name":
            payload["items"][0]["drug_name"] = _assertion("uncertain")
            payload["items"][0]["medication_time"] = _assertion("uncertain")
        else:
            payload["items"][0]["route"] = _assertion("uncertain")
            if case == "time_and_route":
                payload["items"][0]["medication_time"] = _assertion("uncertain")
    client = SequenceClient([payload])

    result = await extract_discharge_medications(TEXT, client)

    assert result.state == "unknown"
    assert result.llm_call_count == len(client.calls) == 1


def _two_drugs(first_dose):
    return {
        "schema_version": SCHEMA_VERSION,
        "state": "medications_present",
        "items": [
            {
                "drug_name": _assertion("present", name),
                "dose": dose,
                "route": _assertion("missing"),
                "medication_time": _assertion("missing"),
            }
            for name, dose in (
                ("甲药", first_dose),
                ("乙药", _dose("complete", "每次0.1g", "乙药每次0.1g")),
            )
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["甲药0.1 乙药每次0.1g", "乙药每次0.1g；甲药0.1"])
async def test_verbatim_paragraph_cannot_bind_another_drugs_dose(order):
    bad = _two_drugs(_dose("complete", "0.1g", order))
    client = SequenceClient([bad, bad])
    result = await extract_discharge_medications(order, client)
    assert result.llm_call_count == len(client.calls) == 2
    assert result.state == "unknown"
    assert [item.judgement for item in result.dose_details] == ["unverified", "complete"]
    assert result.dose_details[0].evidence_quote == "甲药"
    assert result.pending_reasons == ({"dose": "unverified"}, {})


@pytest.mark.asyncio
async def test_paragraph_repair_only_changes_dose_for_the_target_drug():
    order = "甲药0.1 乙药每次0.1g"
    bad = _two_drugs(_dose("complete", "0.1g", order))
    repaired = _two_drugs(_dose("unit_missing", "0.1", "甲药0.1"))
    repaired["items"][1]["dose"] = _dose("missing", None, "乙药")
    result = await extract_discharge_medications(order, SequenceClient([bad, repaired]))
    assert result.state == "ready"
    assert result.llm_call_count == 2
    assert [item.judgement for item in result.dose_details] == ["unit_missing", "complete"]
    assert result.dose_details[0].evidence_quote == "甲药0.1"


@pytest.mark.asyncio
@pytest.mark.parametrize("route,amount", [("口服", "半片"), ("外用", "一滴")])
async def test_shared_dose_can_quote_only_the_amount(route, amount):
    order = f"甲药和乙药均{route}，每种每次{amount}"
    shared = _dose("complete", amount, order)
    payload = _two_drugs(shared)
    payload["items"][1]["dose"] = shared
    for item in payload["items"]:
        item["route"] = _assertion("present", route)
    result = await extract_discharge_medications(order, SequenceClient([payload]))
    assert result.llm_call_count == 1
    assert [item.quote for item in result.dose_details] == [amount, amount]


@pytest.mark.asyncio
@pytest.mark.parametrize("empty,drop_item", [(None, False), (" ", True)])
async def test_empty_evidence_keeps_both_identities_and_other_verified_dose(empty, drop_item):
    order = "甲药0.1 乙药每次0.1g"
    bad = _two_drugs(_dose("unit_missing", "0.1", empty))
    second = _two_drugs(_dose("unit_missing", "0.1", empty))
    if drop_item:
        second["items"].pop()
    result = await extract_discharge_medications(order, SequenceClient([bad, second]))
    assert result.llm_call_count == 2
    assert result.state == "unknown"
    assert [item["drug_name"] for item in result.medications] == ["甲药", "乙药"]
    assert result.pending_reasons == ({"dose": "unverified"}, {})
    assert result.dose_details[1].judgement == "complete"


@pytest.mark.asyncio
async def test_only_returned_drug_cannot_take_dose_from_next_clause():
    order = "甲药0.1；乙药每次0.1g"
    bad = _two_drugs(_dose("complete", "0.1g", order))
    bad["items"].pop()
    result = await extract_discharge_medications(order, SequenceClient([bad, bad]))
    assert result.llm_call_count == 2
    assert result.dose_details[0].judgement == "unverified"


@pytest.mark.asyncio
async def test_substring_inside_longer_drug_name_does_not_bind_short_name():
    order = "甲药0.1；长效甲药每次0.1g"
    bad = _two_drugs(_dose("complete", "0.1g", "甲药每次0.1g"))
    bad["items"][1]["drug_name"] = _assertion("present", "长效甲药")
    bad["items"][1]["dose"] = _dose("complete", "每次0.1g", "长效甲药每次0.1g")
    result = await extract_discharge_medications(order, SequenceClient([bad, bad]))
    assert result.llm_call_count == 2
    assert [detail.judgement for detail in result.dose_details] == ["unverified", "complete"]


@pytest.mark.asyncio
async def test_next_drug_cannot_use_tail_of_previous_dose_before_its_own_name():
    order = "甲药每次一片，乙药每次两片"
    bad = _two_drugs(_dose("complete", "每次一片", "甲药每次一片"))
    bad["items"][1]["dose"] = _dose("complete", "每次一片", "每次一片，乙药")
    result = await extract_discharge_medications(order, SequenceClient([bad, bad]))
    assert [detail.judgement for detail in result.dose_details] == ["complete", "unverified"]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["甲药、乙药各服一片", "甲药、乙药均每次口服一片"])
async def test_coordinated_drugs_with_shared_administration_verb(order):
    shared = _dose("complete", "一片", order)
    payload = _two_drugs(shared)
    payload["items"][1]["dose"] = shared
    result = await extract_discharge_medications(order, SequenceClient([payload]))
    assert result.llm_call_count == 1
    assert [detail.judgement for detail in result.dose_details] == ["complete", "complete"]


@pytest.mark.asyncio
async def test_locally_known_prescription_name_blocks_omitted_neighbor_in_same_sentence():
    order = "甲药每次1片，乙药每次1/2，均口服，每日一次。"
    bad = _two_drugs(_dose("complete", "每次1/2", order))
    bad["items"].pop()
    client = SequenceClient([bad, bad])
    result = await extract_discharge_medications(order, client, prescription_names=("甲药", "乙药", "处方独有丙药"))
    assert result.llm_call_count == 2
    assert result.dose_details[0].judgement == "unverified"
    assert all("处方独有丙药" not in prompt for prompt, _ in client.calls)


@pytest.mark.asyncio
async def test_prescription_dosage_form_suffix_does_not_hide_abbreviated_documented_name():
    order = "合成甲药片每次一片"
    good = _two_drugs(_dose("complete", "每次一片", order))
    good["items"].pop()
    good["items"][0]["drug_name"] = _assertion("present", "合成甲药")
    result = await extract_discharge_medications(order, SequenceClient([good]), prescription_names=("合成甲药片",))
    assert result.llm_call_count == 1
    assert result.dose_details[0].judgement == "complete"


@pytest.mark.asyncio
async def test_ambiguous_dose_cannot_display_clue_proven_to_belong_to_a_neighbor():
    order = "甲药；乙药每次两片"
    bad = _two_drugs(_dose("ambiguous", "两片", order))
    bad["items"][1]["dose"] = _dose("complete", "每次两片", "乙药每次两片")
    result = await extract_discharge_medications(order, SequenceClient([bad, bad]))
    assert result.pending_reasons == ({"dose": "unverified"}, {})
    assert result.dose_details[0].evidence_quote == "甲药"
    assert result.dose_details[0].quote is None
