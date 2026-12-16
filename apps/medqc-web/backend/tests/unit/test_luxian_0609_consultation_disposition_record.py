import json

import pytest

from app.services.luxian_0609 import native_consultation_episode_execution as episode
from app.services.luxian_0609 import consultation_disposition_record as record


def response(*items, medications=(), examinations=()):
    return {
        "content": json.dumps(
            {
                "schema_version": record.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": list(medications),
                        "examinations": list(examinations),
                        "therapies": list(items),
                        "other_actions": [],
                    }
                ],
            },
            ensure_ascii=False,
        )
    }


def item(action, feedback, kind, referent=""):
    return dict(
        action_quote=action,
        feedback_quote=feedback,
        feedback_kind=kind,
        referent_quote=referent,
    )


def opinions(opinion="", feedback="", scope="ordinary", state="present"):
    return {
        "content": json.dumps(
            {
                "schema_version": record.SCHEMA_VERSION + "-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": scope,
                        "suggestion_state": state,
                        "opinion_quotes": [opinion] if opinion else [],
                        "feedback_quotes": [feedback] if feedback else [],
                    }
                ],
            },
            ensure_ascii=False,
        )
    }


def documents(text):
    return [
        {
            "ref": "consultation_record-1",
            "time": "2026-07-20 15:59:00",
            "text": text,
            "document_id": "PRIVATE-ID-MUST-NOT-ENTER-PROMPT",
            "material_ref": "PRIVATE-MATERIAL",
        }
    ]


class Client:
    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    async def generate(self, prompt):
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.mark.asyncio
async def test_opinion_retry_logs_only_safe_validation_categories(caplog):
    docs = documents("合成原文，仅用于离线测试。")
    docs.append({"ref": "PRIVATE-MISSING-REF", "text": "PRIVATE-SOURCE-TEXT"})
    answer = opinions("PRIVATE-UNSUPPORTED-QUOTE")
    client = Client(answer, answer)

    outcome = await record.check_disposition_record(documents=docs, llm_client=client)

    assert (outcome.status, outcome.reason, len(client.prompts)) == (
        "technical_error", "model_invalid_output", 2,
    )
    messages = [r.getMessage() for r in caplog.records if r.name == record.__name__]
    assert len(messages) == 2
    for attempt, message in enumerate(messages, 1):
        assert f"stage=opinion call={attempt}" in message
        assert "review_codes=missing_document_ref,ungrounded_role_quote" in message
        assert "PRIVATE-" not in message and "合成原文" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("token_count", [7, "987654321012", 987654321012])
async def test_untrusted_response_metadata_never_reaches_failure_logs(caplog, token_count):
    answer = {
        "choices": [{"finish_reason": "PRIVATE-ID\n合成病历原文",
                     "message": {"content": "PRIVATE-MODEL-OUTPUT"}}],
        "usage": {"completion_tokens": token_count},
    }
    client = Client(answer, answer)
    outcome = await record.check_disposition_record(
        documents=documents("合成病历原文"), llm_client=client,
    )
    assert (outcome.status, outcome.reason, len(client.prompts)) == (
        "technical_error", "model_invalid_output", 2,
    )
    messages = [r.getMessage() for r in caplog.records if r.name == record.__name__]
    assert len(messages) == 2
    for attempt, message in enumerate(messages, 1):
        assert f"stage=opinion call={attempt}" in message
        assert "finish_reason=unknown" in message
        assert ("completion_tokens=7" if token_count == 7 else "completion_tokens=-") in message
        assert "987654321012" not in message
        assert "PRIVATE-" not in message and "合成病历原文" not in message


@pytest.fixture
def no_response_freeze(monkeypatch):
    def wrap(client, *, visit_id):
        client.commit = lambda: None
        client.reused_calls = 0
        return client

    monkeypatch.setattr(episode, "FrozenResponseClient", wrap)


@pytest.mark.asyncio
async def test_verified_generic_disposition_survives_action_extraction_failure():
    docs = documents("建议给予合成治疗。以上已遵嘱执行。")
    client = Client(opinions("建议给予合成治疗", "以上已遵嘱执行"), RuntimeError("模拟抽取失败"))
    outcome = await record.check_disposition_record(documents=docs, llm_client=client)
    assert outcome.status == "non_compliant"
    assert outcome.fact_refs == ("consultation_record-1",)


@pytest.mark.asyncio
async def test_transport_failure_does_not_claim_patient_material_is_missing():
    outcome = await record.check_disposition_record(
        documents=documents("建议给予合成治疗。"), llm_client=Client(ConnectionError("模拟网络失败")),
    )
    assert (outcome.status, outcome.reason) == ("technical_error", "model_transport_error")


def test_valid_document_defect_survives_other_document_invalid_action_schema():
    docs = documents("建议给予合成治疗。遵照执行。")
    docs.append({"ref": "consultation_record-2", "text": "建议复查合成检查。"})
    roles = record.parse_opinions(opinions("建议给予合成治疗", "遵照执行"), docs[:1])
    roles["consultation_record-2"] = {
        "ref": "consultation_record-2", "scope": "ordinary", "suggestion_state": "present",
        "opinion_quotes": ["建议复查合成检查"], "feedback_quotes": [],
    }
    payload = json.loads(response(item("给予合成治疗", "遵照执行", "generic"))["content"])
    payload["documents"].append({"ref": "consultation_record-2", "medications": [],
                                 "examinations": [{}], "therapies": [], "other_actions": []})
    assert record.parse_facts({"content": json.dumps(payload)}, docs, roles) == (
        "non_compliant", "requirement_violated", ("consultation_record-1",),
    )


def parse(docs, opinion, feedback, *items, scope="ordinary", state="present", **kwargs):
    frozen = record.parse_opinions(opinions(opinion, feedback, scope, state), docs)
    return record.parse_facts(response(*items), docs, frozen, **kwargs)


@pytest.mark.parametrize(
    "feedback", ["遵照执行", "以上已遵嘱执行", "其余遵会诊意见处理"]
)
def test_bare_following_advice_does_not_count(feedback):
    docs = documents("会诊建议：给予气压治疗。" + feedback)
    assert (
        parse(
            docs, "给予气压治疗", feedback, item("给予气压治疗", feedback, "generic")
        )[0]
        == "non_compliant"
    )


def test_short_generic_acknowledgement_cannot_be_upgraded_by_referent():
    docs = documents("建议继续合成药物。遵执。")
    assert parse(docs, "建议继续合成药物", "遵执", item(
        "建议继续合成药物", "遵执", "generic", "建议继续合成药物",
    ))[0] == "non_compliant"


def test_each_action_requires_its_own_disposition():
    docs = documents("建议完善痰培养、调整药物。已完善痰培养，其余遵嘱。")
    assert (
        parse(
            docs,
            "建议完善痰培养、调整药物",
            "已完善痰培养，其余遵嘱",
            item("完善痰培养", "已完善痰培养", "performed"),
            item("调整药物", "其余遵嘱", "generic"),
        )[0]
        == "non_compliant"
    )


@pytest.mark.parametrize(
    "kind,feedback",
    [
        ("performed", "已停用原药并加用新药"),
        ("planned", "拟明日完善胸部CT"),
        ("declined", "患者拒绝检查，暂缓胸部CT"),
    ],
)
def test_specific_handling_arrangement_and_reasoned_refusal_count(kind, feedback):
    docs = documents("建议调整治疗并评估胸部CT。" + feedback)
    assert (
        parse(
            docs,
            "建议调整治疗并评估胸部CT",
            feedback,
            item("调整治疗并评估胸部CT", feedback, kind),
        )[0]
        == "compliant"
    )


def test_unique_above_medication_reference_counts():
    docs = documents("建议继续药物甲、药物乙治疗。遵会诊意见继续上述药物治疗。")
    assert (
        parse(
            docs,
            "建议继续药物甲、药物乙治疗",
            "遵会诊意见继续上述药物治疗",
            item(
                "继续药物甲、药物乙治疗",
                "遵会诊意见继续上述药物治疗",
                "performed",
                "药物甲、药物乙",
            ),
        )[0]
        == "compliant"
    )


def test_opinion_cannot_prove_its_own_disposition():
    docs = documents("建议给予气压治疗。遵照执行。")
    assert (
        parse(
            docs,
            "建议给予气压治疗",
            "给予气压治疗",
            item("给予气压治疗", "给予气压治疗", "performed"),
        )[0]
        == "data_gap"
    )


def test_a_consultants_generic_instruction_is_not_requesting_department_feedback():
    docs = documents("会诊医师要求遵照执行。")
    assert (
        parse(
            docs,
            "会诊医师要求遵照执行",
            "遵照执行",
            item("遵照执行", "遵照执行", "generic"),
        )[0]
        == "data_gap"
    )


@pytest.mark.parametrize(
    "feedback",
    ["遵照执行", "已予具体用药，其余遵嘱执行", "处理:予以康复理疗。", "对症康复治疗。"],
)
def test_generic_wording_labelled_specific_is_rechecked_then_follows_model(feedback):
    """笼统回应词表只触发补核，不推翻模型结论；补核后模型仍判具体处置则以模型为准。"""
    docs = documents("建议给予电针。" + feedback)
    fact = item("给予电针", feedback, "performed")
    issues = []
    assert parse(docs, "建议给予电针", feedback, fact, review_issues=issues)[0] == "data_gap"
    assert [issue.reason for issue in issues] == ["generic feedback hint"]
    assert parse(docs, "建议给予电针", feedback, fact, rechecked=True)[0] == "compliant"
    # 补核后模型改判为笼统回应时照常判缺陷。
    assert parse(
        docs, "建议给予电针", feedback, item("给予电针", feedback, "generic"), rechecked=True
    )[0] == "non_compliant"


@pytest.mark.parametrize("field", ["feedback_quote", "referent_quote"])
def test_feedback_and_referents_must_be_source_grounded(field):
    docs = documents("建议完善痰培养。已完善痰培养。")
    fact = item("完善痰培养", "已完善痰培养", "performed")
    fact[field] = "原文没有的内容"
    assert parse(docs, "建议完善痰培养", "已完善痰培养", fact)[0] == "data_gap"


def test_feedback_cannot_become_a_consultant_recommendation():
    docs = documents("会诊建议完善痰培养。我科处理：拟加用药物甲。")
    assert (
        parse(
            docs,
            "会诊建议完善痰培养",
            "拟加用药物甲",
            item("拟加用药物甲", "", "missing"),
        )[0]
        == "data_gap"
    )


def test_concrete_medication_plan_and_reasoned_refusal_are_dispositions():
    advice = "建议药物甲纠正贫血、药物乙补铁"
    feedback = "患者使用药物乙后腹泻，暂不使用，拟加用药物甲纠正贫血治疗"
    docs = documents(advice + "，" + feedback + "，续观。")
    assert (
        parse(
            docs,
            advice,
            feedback,
            item("药物甲纠正贫血", "拟加用药物甲纠正贫血治疗", "planned"),
            item("药物乙补铁", "患者使用药物乙后腹泻，暂不使用", "declined"),
        )[0]
        == "compliant"
    )


def test_consultants_medication_plan_without_department_response_is_not_disposed():
    advice = "会诊意见：建议拟加用药物甲纠正贫血治疗"
    assert (
        parse(
            documents(advice),
            advice,
            "",
            item("拟加用药物甲纠正贫血治疗", "", "missing"),
        )[0]
        == "non_compliant"
    )


@pytest.mark.parametrize(
    "bad",
    [
        item("完善痰培养", "", "generic"),
        item("完善痰培养", "不存在的反馈", "performed"),
    ],
)
def test_unverified_item_does_not_erase_an_independent_defect(bad):
    docs = documents("建议完善痰培养、调整药物。已处理。")
    assert (
        parse(
            docs,
            "建议完善痰培养、调整药物",
            "已处理",
            bad,
            item("调整药物", "", "missing"),
        )[0]
        == "non_compliant"
    )


def test_only_unverified_feedback_is_data_gap():
    assert (
        parse(
            documents("建议完善痰培养。"),
            "建议完善痰培养",
            "",
            item("完善痰培养", "", "generic"),
        )[0]
        == "data_gap"
    )


def test_a_new_plan_only_in_department_feedback_is_outside_the_consultant_checklist():
    docs = documents("会诊建议完善动态心电图。处理：已完善动态心电图，建议动态随访。")
    assert (
        parse(
            docs,
            "会诊建议完善动态心电图",
            "已完善动态心电图，建议动态随访",
            item("完善动态心电图", "已完善动态心电图", "performed"),
            item("建议动态随访", "建议动态随访", "planned"),
        )[0]
        == "compliant"
    )


def test_overlapping_role_quotes_cannot_turn_a_requester_plan_into_a_defect():
    docs = documents("会诊建议完善痰培养。我科拟加用药物甲。")
    assert (
        parse(
            docs,
            "会诊建议完善痰培养。我科拟加用药物甲。",
            "我科拟加用药物甲。",
            item("拟加用药物甲", "", "missing"),
        )[0]
        == "data_gap"
    )


def test_role_quotes_must_be_grounded():
    with pytest.raises(ValueError):
        record.parse_opinions(opinions("不存在的原话"), documents("建议完善痰培养。"))


def test_source_gap_or_unknown_role_is_not_a_clinical_defect():
    docs = documents("遵照执行。")
    assert parse(docs, "", "", state="unavailable")[0] == "data_gap"
    assert parse(docs, "", "", scope="unknown", state="unavailable")[0] == "data_gap"
    assert (
        parse(docs, "", "", scope="non_target", state="no_action")[0]
        == "not_applicable"
    )


def test_missing_extracted_actions_is_unresolved_not_compliant():
    assert parse(documents("建议完善痰培养。"), "建议完善痰培养", "")[0] == "data_gap"


def test_treatment_purpose_punctuation_is_not_rejected():
    quote = "超声波治疗以舒经通络、促进恢复"
    docs = documents("建议" + quote + "。遵照执行。")
    assert (
        parse(docs, quote, "遵照执行", item(quote, "遵照执行", "generic"))[0]
        == "non_compliant"
    )


@pytest.mark.asyncio
async def test_two_stages_remain_bounded_and_do_not_send_internal_identity():
    docs = documents("建议完善痰培养。已完善痰培养。")
    client = Client(
        opinions("建议完善痰培养", "已完善痰培养"),
        response(item("完善痰培养", "已完善痰培养", "performed")),
    )
    result = await record.check_disposition_record(documents=docs, llm_client=client)
    assert result.status == "compliant" and result.llm_call_count == 2
    assert all(
        "PRIVATE-ID" not in p and "PRIVATE-MATERIAL" not in p for p in client.prompts
    )
    broken = await record.check_disposition_record(
        documents=docs,
        llm_client=Client(opinions("建议完善痰培养"), {"content": "bad"}),
    )
    assert broken.status == "technical_error" and broken.llm_call_count == 2
    assert broken.reason == "model_invalid_output"


@pytest.mark.asyncio
async def test_first_stage_invalid_output_is_technical_error_after_one_retry():
    client = Client({"content": "bad"}, {"content": "bad"})
    result = await record.check_disposition_record(
        documents=documents("建议完善痰培养。"), llm_client=client
    )
    assert result.status == "technical_error" and result.llm_call_count == 2
    assert result.reason == "model_invalid_output"
    assert len(client.prompts) == 2 and client.prompts[0] != client.prompts[1]
    assert "上次校验失败" in client.prompts[1]


@pytest.mark.asyncio
async def test_first_stage_protocol_violation_is_retried_once_then_continues():
    docs = documents("建议完善痰培养。已完善痰培养。")
    client = Client(
        # 第一次复读原文，引文不能在原文中逐字找到。
        opinions("建议完善痰培养建议完善痰培养", "已完善痰培养"),
        opinions("建议完善痰培养", "已完善痰培养"),
        response(item("完善痰培养", "已完善痰培养", "performed")),
    )
    result = await record.check_disposition_record(documents=docs, llm_client=client)
    assert result.status == "compliant" and result.llm_call_count == 3


@pytest.mark.asyncio
async def test_second_stage_invalid_output_is_not_retried():
    docs = documents("建议完善痰培养。已完善痰培养。")
    client = Client(opinions("建议完善痰培养", "已完善痰培养"), {"content": "bad"}, {"content": "bad"})
    result = await record.check_disposition_record(documents=docs, llm_client=client)
    assert (result.status, result.reason, result.llm_call_count) == ("technical_error", "model_invalid_output", 2)
    assert len(client.prompts) == 2


@pytest.mark.asyncio
async def test_source_redaction_and_quote_verification_use_the_same_text():
    body = "建议完善痰培养。已向家属（电话：13900000000）说明，遵照执行。"
    feedback = "已向家属（电话：[手机号已脱敏]）说明，遵照执行。"
    client = Client(
        opinions("建议完善痰培养", feedback),
        response(item("完善痰培养", feedback, "generic")),
    )
    result = await record.check_disposition_record(
        documents=documents(body), llm_client=client
    )
    assert result.status == "non_compliant"
    assert all("13900000000" not in prompt for prompt in client.prompts)


@pytest.mark.asyncio
async def test_medication_and_followup_are_checked_in_separate_groups():
    docs = documents("建议给予药物甲抗感染一周后复查胸部CT。处理：已加用药物甲。")
    client = Client(
        opinions("给予药物甲抗感染一周后复查胸部CT", "已加用药物甲"),
        response(
            medications=[item("给予药物甲抗感染", "已加用药物甲", "performed")],
            examinations=[item("复查胸部CT", "", "missing")],
        ),
    )
    result = await record.check_disposition_record(documents=docs, llm_client=client)
    assert result.status == "non_compliant" and result.llm_call_count == 2


@pytest.mark.parametrize("group", ["medications", "examinations"])
def test_a_merged_medication_and_followup_cannot_be_passed_by_medication_feedback(
    group,
):
    opinion = "给予药物甲抗感染一周后复查胸部CT"
    feedback = "已加用药物甲"
    docs = documents("建议" + opinion + "。" + feedback + "。")
    roles = record.parse_opinions(opinions(opinion, feedback), docs)
    result = record.parse_facts(
        response(**{group: [item(opinion, feedback, "performed")]}), docs, roles
    )
    assert result[0] == "data_gap"


def test_an_omitted_explicit_followup_is_unresolved_even_if_medication_is_specific():
    opinion = "给予药物甲抗感染，一周后复查胸部CT"
    docs = documents(opinion + "。已加用药物甲。")
    roles = record.parse_opinions(opinions(opinion, "已加用药物甲"), docs)
    assert (
        record.parse_facts(
            response(
                medications=[item("给予药物甲抗感染", "已加用药物甲", "performed")]
            ),
            docs,
            roles,
        )[0]
        == "data_gap"
    )


@pytest.mark.parametrize("prefix", ["必要时", "无需", "无须", "不必"])
def test_a_conditional_or_negated_followup_is_not_mandatory(prefix):
    opinion = "给予药物甲抗感染，" + prefix + "复查胸部CT"
    docs = documents(opinion + "。已加用药物甲。")
    roles = record.parse_opinions(opinions(opinion, "已加用药物甲"), docs)
    assert (
        record.parse_facts(
            response(
                medications=[item("给予药物甲抗感染", "已加用药物甲", "performed")]
            ),
            docs,
            roles,
        )[0]
        == "compliant"
    )


@pytest.mark.asyncio
async def test_supported_client_uses_existing_output_options_without_extra_calls():
    import jsonschema

    seen_schemas = []

    class StructuredClient(Client):
        def supports_strict_json_schema(self):
            return True

        async def generate(self, prompt, **kwargs):
            # 两阶段都不叠加 json_object；strict 客户端附加对应阶段的 json_schema。
            assert kwargs.get("enable_thinking") is False
            rf = kwargs.get("response_format")
            assert isinstance(rf, dict) and rf.get("type") == "json_schema"
            assert set(kwargs) == {"enable_thinking", "response_format"}
            seen_schemas.append(rf["json_schema"])
            return await super().generate(prompt)

    opinion_resp = opinions("给予气压治疗", "遵照执行")
    action_resp = response({**item("给予气压治疗", "遵照执行", "generic"), "gap_reason": "未写明是否安排气压治疗"})
    client = StructuredClient(opinion_resp, action_resp)
    result = await record.check_disposition_record(
        documents=documents("建议给予气压治疗。遵照执行。"), llm_client=client
    )
    assert result.status == "non_compliant" and len(client.prompts) == 2
    assert [s["name"] for s in seen_schemas] == [
        "lx0609_consultation_opinions",
        "lx0609_consultation_actions",
    ]
    jsonschema.validate(json.loads(opinion_resp["content"]), seen_schemas[0]["schema"])
    jsonschema.validate(json.loads(action_resp["content"]), seen_schemas[1]["schema"])

    class DisableThinkingOnlyClient(Client):
        def supports_strict_json_schema(self):
            return False

        def supports_structured_disable_thinking(self):
            return True

        async def generate(self, prompt, **kwargs):
            assert kwargs == {"enable_thinking": False}
            return await super().generate(prompt)

    non_strict = DisableThinkingOnlyClient(opinion_resp, action_resp)
    ns_result = await record.check_disposition_record(
        documents=documents("建议给予气压治疗。遵照执行。"), llm_client=non_strict
    )
    assert ns_result.status == "non_compliant" and len(non_strict.prompts) == 2


@pytest.mark.asyncio
async def test_new_rule_reads_only_execution_record_and_does_not_read_orders(
    monkeypatch, no_response_freeze,
):
    requested = []

    def read(*, source_key, **kwargs):
        requested.append(source_key)
        assert source_key == "consultation_record"
        return [
            {
                "document_title": "会诊执行记录",
                "record_time": "2026-07-20 15:59:00",
                "record_content": "会诊建议给予气压治疗。以上已遵嘱执行。",
            }
        ]

    monkeypatch.setattr(episode, "read_luxian_0609_native_source_rows", read)
    client = Client(
        opinions("给予气压治疗", "以上已遵嘱执行"),
        response(item("给予气压治疗", "以上已遵嘱执行", "generic")),
    )
    execution = await episode.execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=(record.RULE_ID,),
        institute_id="i",
        patient_id="p",
        visit_id="v",
        source_schema=None,
        llm_client=client,
    )
    assert requested == ["consultation_record", "inpat_drug_order", "inpat_nondrug_order", "discharge_record"]
    assert execution.results[0]["status"] == "non_compliant"
    assert execution.planned_rule_ids == (record.RULE_ID,)

    # 书面已明确具体处置时，不额外读取医嘱（保持零开销快路径）。
    requested.clear()

    def read_compliant(**kwargs):
        requested.append(kwargs["source_key"])
        return [
            {
                "document_title": "会诊执行记录",
                "record_time": "2026-07-20 15:59:00",
                "record_content": "会诊建议给予气压治疗。已给予气压治疗每日2次。",
            }
        ]

    monkeypatch.setattr(episode, "read_luxian_0609_native_source_rows", read_compliant)
    compliant_client = Client(
        opinions("给予气压治疗", "已给予气压治疗每日2次"),
        response(item("给予气压治疗", "已给予气压治疗每日2次", "performed")),
    )
    compliant_exec = await episode.execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=(record.RULE_ID,),
        institute_id="i",
        patient_id="p",
        visit_id="v",
        source_schema=None,
        llm_client=compliant_client,
    )
    assert requested == ["consultation_record"]
    assert compliant_exec.results[0]["status"] == "compliant"


def test_new_rule_is_registered_as_independent_writing_check():
    from app.services.luxian_0609.native_package import (
        load_luxian_0609_dependency_inventory,
    )
    from app.services.luxian_0609.rule_contracts import load_luxian_0609_rule_contracts

    dependency = next(
        row
        for row in load_luxian_0609_dependency_inventory()
        if row.rule_id == record.RULE_ID
    )
    assert dependency.executor_key == "consultation_quality"
    assert dependency.applicable_documents == ("consultation_record",)
    contract = next(
        row
        for row in load_luxian_0609_rule_contracts()
        if row.rule_id == record.RULE_ID
    )
    assert contract.max_llm_calls_per_rule == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper_reference", [False, True])
async def test_new_rule_binds_record_evidence_and_renders_independent_customer_result(
    monkeypatch, tamper_reference, no_response_freeze,
):
    from app.services.luxian_0609.evidence_snapshot_provider import (
        SnapshotSourceRows,
        build_luxian_0609_evidence_read_session,
    )
    from app.services.luxian_0609.decision_binding import (
        bind_and_reduce_luxian_0609_rule_decisions,
    )
    from app.services.luxian_0609.customer_renderer import (
        render_luxian_0609_customer_result,
    )
    from app.services.luxian_0609.canonical_result_finalizer import (
        validate_luxian_0609_published_customer_display_facts,
    )

    source_keys = []

    def read(**kwargs):
        source_keys.append(kwargs["source_key"])
        assert kwargs["source_key"] in {
            "consultation_record",
            "daily_course_record",
            "senior_course_record",
            "discharge_record",
            "inpat_drug_order",
            "inpat_nondrug_order",
        }
        return SnapshotSourceRows.create(
            source_key=kwargs["source_key"],
            rows=(
                [
                    {
                        "document_id": "SYNTHETIC-DOCUMENT",
                        "document_title": "会诊执行记录",
                        "record_time": "2026-07-20 15:59:00",
                        "record_content": "会诊建议给予气压治疗。以上已遵嘱执行。",
                    }
                ]
                if kwargs["source_key"] == "consultation_record"
                else []
            ),
            truncated=False,
            limit_rows=48,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(record.RULE_ID,),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-07-20T17:00:00+08:00",
        row_reader=read,
    )
    if tamper_reference:
        real_documents = episode._documents

        def missing_material_reference(rows):
            result = real_documents(rows)
            for document in result:
                document.pop("material_ref", None)
            return result

        monkeypatch.setattr(episode, "_documents", missing_material_reference)
    outcome = await episode.execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=(record.RULE_ID,),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=(record.RULE_ID,),
        llm_client=Client(
            opinions("给予气压治疗", "以上已遵嘱执行"),
            response(item("给予气压治疗", "以上已遵嘱执行", "generic")),
        ),
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=(record.RULE_ID,),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    from app.services.luxian_0609.canonical_result_finalizer import finalize_luxian_0609_reduced_customer_result
    result = finalize_luxian_0609_reduced_customer_result(
        decision=reduced[0],
        raw_customer_display_facts=dict(outcome.customer_display_facts).get(record.RULE_ID),
        evidence_snapshot=session.snapshot, evidence_materials=session.materials,
    )
    if not tamper_reference:
        from app.services.qc_workspace.canonical_result_store import validated_customer_explanation
        facts, _ = validated_customer_explanation(result, rule_id=record.RULE_ID, status=result["status"])
        assert facts["unspecific_document_count"] == 1
    result = render_luxian_0609_customer_result(decision=reduced[0])
    assert set(source_keys) == {
        "consultation_record",
        "daily_course_record",
        "senior_course_record",
        "discharge_record",
        "inpat_drug_order",
        "inpat_nondrug_order",
    }
    assert result["status"] == (
        "technical_error" if tamper_reference else "non_compliant"
    )
    if not tamper_reference:
        assert "处置记录不具体" in result["findings"] and reduced[0].fact_refs
    assert "SYNTHETIC-DOCUMENT" not in json.dumps(result, ensure_ascii=False)
    assert (
        validate_luxian_0609_published_customer_display_facts(
            rule_id=record.RULE_ID,
            raw=None,
            status="non_compliant",
            reason_code="requirement_violated",
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("feedback", "kind", "action_error", "mixed", "unquoted_feedback", "expected"), [
    ("以上已遵嘱执行", "generic", False, False, "", ("non_compliant", "requirement_violated")),
    ("遵照执行", "generic", False, False, "", ("non_compliant", "requirement_violated")),
    ("遵照执行", "generic", False, False, "已执行气压治疗。", ("data_gap", "source_readiness_unproven")),
    ("以上已遵嘱执行", "generic", True, False, "", ("data_gap", "source_readiness_unproven")),
    ("", "missing", False, False, "", ("data_gap", "source_readiness_unproven")),
    ("以上已遵嘱执行", "generic", False, True, "", ("non_compliant", "requirement_violated")),
    pytest.param(
        "以上已遵嘱执行", "generic", False, False, "本科已于今日完成气压治疗。",
        ("data_gap", "source_readiness_unproven"), id="response-omitted-from-both-stages",
    ),
    pytest.param(
        "以上已遵嘱执行", "generic", True, False, "本科已于今日完成气压治疗。",
        ("data_gap", "source_readiness_unproven"), id="response-omitted-before-action-error",
    ),
])
@pytest.mark.parametrize("observed_only", [False, True])
async def test_automatic_disposition_requires_independent_grounded_evidence(
    no_response_freeze, feedback, kind, action_error, mixed, unquoted_feedback, expected, observed_only,
):
    from contextlib import nullcontext
    from app.services.material_review import material_review
    from app.services import automatic_material_scope, case_material_snapshot as material
    from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
    from app.services.luxian_0609.evidence_snapshot_provider import (
        SnapshotSourceRows,
        build_luxian_0609_evidence_read_session,
    )

    source_key = "consultation_record"
    row = {
        "document_id": "SYNTHETIC-DISPOSITION",
        "document_title": "会诊执行记录",
        "record_time": "2026-07-20 15:59:00",
        "record_content": "会诊建议给予气压治疗。" + unquoted_feedback + feedback,
    }
    advice = "给予气压治疗"
    if feedback == "遵照执行":
        advice = "建议给予气压治疗"
        row["record_content"] = f"会诊意见：{advice}。{unquoted_feedback}本科室处理：{feedback}。"
    rows = [row]
    opinion_answer = opinions(advice, feedback)
    action_answer = response(item("给予气压治疗", feedback, kind))
    if mixed:
        rows.append({
            **row, "document_id": "SYNTHETIC-MISSING", "record_time": "2026-07-20 15:58:00",
            "record_content": "会诊建议复查合成检查。",
        })
        second_opinion = opinions("复查合成检查")
        second_action = response(examinations=(item("复查合成检查", "", "missing"),))
        for first, second in ((opinion_answer, second_opinion), (action_answer, second_action)):
            first_payload = json.loads(first["content"])
            second_document, = json.loads(second["content"])["documents"]
            first_payload["documents"].append({**second_document, "ref": "consultation_record-2"})
            first["content"] = json.dumps(first_payload, ensure_ascii=False)
    scope = automatic_material_scope.describe_source(row.keys(), rows)
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(record.RULE_ID,), institute_id="I", patient_id="P", visit_id="V",
        source_schema=None, created_at="2026-07-20T17:00:00+08:00",
        row_reader=lambda **kwargs: SnapshotSourceRows.create(
            source_key=kwargs["source_key"], rows=rows, truncated=False, limit_rows=48,
        ),
    )
    snapshot = {} if observed_only else {"automatic_material": {"sources": {source_key: scope}}}
    with material.activate(snapshot), (material_review() if observed_only else nullcontext()):
        outcome = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(record.RULE_ID,), decision_rule_ids=(record.RULE_ID,),
            institute_id="I", patient_id="P", visit_id="V", source_schema=None,
            evidence_materials=session.materials, evidence_snapshot=session.snapshot,
            llm_client=Client(
                opinion_answer, RuntimeError("合成抽取失败") if action_error else action_answer,
            ),
        )
        reduced, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=outcome.decisions, expected_rule_ids=(record.RULE_ID,),
            snapshot=session.snapshot, evidence_materials=session.materials,
        )
    assert (reduced.final_state.value, reduced.reason_code) == expected
    decision, = outcome.decisions
    expected_ref, = (
        ref for ref, material_row in session.materials.document_rows(source_key, snapshot=session.snapshot)
        if material_row["document_id"] == "SYNTHETIC-DISPOSITION"
    )
    assert decision.fact_refs == (expected_ref,)
    expected_positive = expected[0] == "non_compliant"
    assert decision.positive_document_refs == ((expected_ref,) if expected_positive else ())
    if expected_positive:
        assert dict(outcome.customer_display_facts)[record.RULE_ID]["unspecific_document_count"] == 1
    assert outcome.llm_call_count == 2


@pytest.mark.parametrize("raw", [
    {"failure_kind": "consultation_disposition_unspecific", "unspecific_document_count": True},
    {"failure_kind": "consultation_disposition_unspecific", "unspecific_document_count": 0},
    {"failure_kind": "consultation_disposition_unspecific", "unspecific_document_count": 1, "patient_name": "合成患者"},
    {
        "failure_kind": "consultation_disposition_unspecific",
        "unspecific_document_count": 2,
        "generic_feedback_document_count": 1,
        "missing_feedback_document_count": 0,
        "document_issues": [
            {
                "document_index": 1,
                "document_title": "请会诊执行记录",
                "issue_kind": "generic_feedback",
                "unspecific_suggestions": ["复查血常规"],
            }
        ],
    },
    {
        "failure_kind": "consultation_disposition_unspecific",
        "unspecific_document_count": 1,
        "generic_feedback_document_count": 1,
        "missing_feedback_document_count": 0,
        "document_issues": [
            {
                "ref": "consultation_record-1",
                "document_index": 1,
                "document_title": "请会诊执行记录",
                "issue_kind": "generic_feedback",
                "unspecific_suggestions": ["复查血常规"],
            }
        ],
    },
])
def test_disposition_explanation_rejects_invalid_counts_and_extra_fields(raw):
    from app.services.luxian_0609.canonical_result_finalizer import validate_luxian_0609_published_customer_display_facts
    with pytest.raises(ValueError):
        validate_luxian_0609_published_customer_display_facts(
            rule_id=record.RULE_ID, raw=raw, status="non_compliant", reason_code="requirement_violated",
        )


_LONG_OPINION = (
    "呼吸科会诊意见:病史敬悉。患者咳嗽咳痰,活动后呼吸困难明显,结合辅助检查考虑慢性阻塞性肺病急性加重,"
    "建议完善痰培养及药敏,继续抗感染、解痉平喘治疗,必要时转我科进一步治疗。"
)
_LONG_BODY = "患者高龄,目前持续经鼻高流量吸氧,故请呼吸科会诊。 " + _LONG_OPINION + " 遵会诊意见,已完善痰培养。"


def _anchored_opinions(opinion_quotes, feedback_quotes=("遵会诊意见,已完善痰培养。",)):
    return {
        "content": json.dumps({
            "schema_version": record.SCHEMA_VERSION + "-opinions",
            "documents": [{
                "ref": "consultation_record-1", "scope": "ordinary", "suggestion_state": "present",
                "opinion_quotes": list(opinion_quotes), "feedback_quotes": list(feedback_quotes),
            }],
        }, ensure_ascii=False)
    }


def test_long_opinion_anchors_resolve_to_the_full_source_paragraph():
    roles = record.parse_opinions(
        _anchored_opinions([{"start": "呼吸科会诊意见:病史敬悉", "end": "必要时转我科进一步治疗。"}]),
        documents(_LONG_BODY),
    )
    assert roles["consultation_record-1"]["opinion_quotes"] == [_LONG_OPINION]
    assert roles["consultation_record-1"]["feedback_quotes"] == ["遵会诊意见,已完善痰培养。"]


@pytest.mark.parametrize("anchor", [
    {"start": "呼吸科会诊意见:病史知悉", "end": "必要时转我科进一步治疗。"},  # 开头不是原文
    {"start": "呼吸科会诊意见:病史敬悉", "end": "必要时转外科进一步治疗。"},  # 结尾不是原文
    {"start": "呼吸科", "end": "必要时转我科进一步治疗。"},  # 锚点过短
    {"start": "遵会诊意见,已完善", "end": "呼吸科会诊意见:病史敬悉"},  # 结尾在开头之前
    {"start": "呼吸科会诊意见:病史敬悉", "end": "必要时转我科进一步治疗。", "text": "多余字段"},
])
def test_invalid_anchor_is_rejected_as_ungrounded(anchor):
    with pytest.raises(ValueError, match="role quotes not grounded"):
        record.parse_opinions(_anchored_opinions([anchor]), documents(_LONG_BODY))


@pytest.mark.parametrize("anchor", [
    {"start": "呼吸科会诊意见:病史敬悉。患者咳嗽...建议完善痰培养及药敏", "end": "必要时转我科进一步治疗。"},
    {"start": "呼吸科会诊意见:病史敬悉……继续抗感染", "end": "建议完善……必要时转我科进一步治疗。"},
])
def test_anchor_ellipsis_keeps_only_the_verbatim_outer_parts(anchor):
    roles = record.parse_opinions(_anchored_opinions([anchor]), documents(_LONG_BODY))
    assert roles["consultation_record-1"]["opinion_quotes"] == [_LONG_OPINION]


@pytest.mark.parametrize("anchor", [
    {"start": "呼吸...建议完善痰培养及药敏", "end": "必要时转我科进一步治疗。"},  # 省略号前过短
    {"start": "呼吸科会诊意见:病史知悉...建议完善", "end": "必要时转我科进一步治疗。"},  # 省略号前非原文
    {"start": "呼吸科会诊意见:病史敬悉", "end": "必要时转我科进一步...治疗"},  # 省略号后过短
])
def test_anchor_ellipsis_parts_must_still_be_grounded(anchor):
    with pytest.raises(ValueError, match="role quotes not grounded"):
        record.parse_opinions(_anchored_opinions([anchor]), documents(_LONG_BODY))


def test_anchor_start_must_be_unique_in_the_document():
    body = "建议完善痰培养及药敏。另建议完善痰培养及药敏复查,继续抗感染治疗。遵照执行。"
    with pytest.raises(ValueError, match="role quotes not grounded"):
        record.parse_opinions(
            _anchored_opinions([{"start": "建议完善痰培养及药敏", "end": "继续抗感染治疗。"}], ["遵照执行。"]),
            documents(body),
        )


def test_opinion_prompt_asks_for_anchors_on_long_paragraphs():
    prompt = record.build_opinion_prompt(documents(_LONG_BODY))
    assert '"start"' in prompt and '"end"' in prompt and "60字" in prompt


@pytest.mark.asyncio
async def test_specific_item_beside_remainder_wording_is_rechecked_once_then_compliant():
    """“予某药，其余遵会诊意见”对该药本身是具体处置：词表命中只补核一次，不判缺陷。"""
    text = "建议头孢呋辛抗感染。我科处理：予头孢呋辛抗感染，其余遵会诊意见。"
    docs = documents(text)
    feedback = "予头孢呋辛抗感染，其余遵会诊意见"
    facts = response(medications=[item("头孢呋辛抗感染", feedback, "performed")])
    client = Client(opinions("建议头孢呋辛抗感染", feedback), facts, facts)
    outcome = await record.check_disposition_record(documents=docs, llm_client=client)
    assert (outcome.status, outcome.llm_call_count) == ("compliant", 3)
    assert "generic feedback hint" in client.prompts[2]


def test_required_followups_ignores_past_results_and_conditional_clauses():
    """已完成的既往复查结果及条件性复查（如病情允许）不得被强制列入必查复查项。"""
    opinion_texts = [
        "患者复查胸部CT示：双侧胸腔积液，复查白蛋白24.9g/L；"
        "病情允许可复查右侧髋关节X片；建议1周后复查血常规及肝肾功。"
    ]
    assert record._required_followups(opinion_texts) == ("血常规", "肝肾功")


def test_signoff_only_other_actions_do_not_trigger_false_positive():
    """会诊医师客套结语（如“我科随访。”）即便被模型放进 other_actions，也不得导致假阳性。"""
    text = "神经内科会诊意见：建议加用甲药125mg tid，我科随访。遵会诊意见，已加用甲药125mg tid。"
    docs = documents(text)
    roles = record.parse_opinions(
        opinions("建议加用甲药125mg tid，我科随访。", "遵会诊意见，已加用甲药125mg tid。"),
        docs,
    )
    facts = {
        "content": json.dumps(
            {
                "schema_version": record.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [item("建议加用甲药125mg tid", "遵会诊意见，已加用甲药125mg tid。", "performed")],
                        "examinations": [],
                        "therapies": [],
                        "other_actions": [item("我科随访。", "", "missing")],
                    }
                ],
            },
            ensure_ascii=False,
        )
    }
    assert record.parse_facts(facts, docs, roles) == (
        "compliant",
        "requirement_satisfied",
        ("consultation_record-1",),
    )


@pytest.mark.parametrize("feedback", ["医嘱已执行。", "尊会诊意见执行。", "尊嘱。"])
def test_generic_wording_covers_order_executed_and_typo_variants(feedback):
    text = f"会诊意见：建议完善甲检查。{feedback}"
    docs = documents(text)
    roles = record.parse_opinions(opinions("建议完善甲检查。", feedback), docs)
    facts = response(examinations=[item("建议完善甲检查。", feedback, "generic")])
    assert record.parse_facts(facts, docs, roles) == (
        "non_compliant",
        "requirement_violated",
        ("consultation_record-1",),
    )


@pytest.mark.asyncio
async def test_dynamic_chunking_splits_large_batch_and_merges_outcomes():
    """超过单块数量上限时自动分块并发执行并正确汇总缺陷文书引用。"""
    docs = [
        {"ref": f"consultation_record-{idx}", "text": f"会诊意见：建议项目{idx}。遵照执行。"}
        for idx in range(1, 9)
    ]
    chunks = record._chunk_documents(docs)
    assert len(chunks) == 2 and len(chunks[0]) == 6 and len(chunks[1]) == 2

    class DynamicClient:
        def __init__(self):
            self.calls = 0

        async def generate(self, prompt, **kwargs):
            self.calls += 1
            if "DOCUMENTS_JSON=" in prompt:
                payload = json.loads(prompt.split("DOCUMENTS_JSON=", 1)[1])
                return {
                    "content": json.dumps(
                        {
                            "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                            "documents": [
                                {
                                    "ref": d["ref"],
                                    "scope": "ordinary",
                                    "suggestion_state": "present",
                                    "opinion_quotes": [f"建议项目{d['ref'].split('-')[-1]}"],
                                    "feedback_quotes": ["遵照执行。"],
                                }
                                for d in payload
                            ],
                        },
                        ensure_ascii=False,
                    )
                }
            payload = json.loads(prompt.split("ROLE_FACTS_JSON=", 1)[1].split("\n资料结束", 1)[0])
            return {
                "content": json.dumps(
                    {
                        "schema_version": record.SCHEMA_VERSION,
                        "documents": [
                            {
                                "ref": d["ref"],
                                "medications": [],
                                "examinations": [
                                    item(f"建议项目{d['ref'].split('-')[-1]}", "遵照执行。", "generic")
                                ],
                                "therapies": [],
                                "other_actions": [],
                            }
                            for d in payload
                        ],
                    },
                    ensure_ascii=False,
                )
            }

    client = DynamicClient()
    outcome = await record.check_disposition_record(documents=docs, llm_client=client)
    assert outcome.status == "non_compliant"
    assert len(outcome.fact_refs) == 8
    assert outcome.llm_call_count == 4


@pytest.mark.asyncio
async def test_split_fallback_isolates_malformed_document_in_three_doc_chunk():
    """3 份及以上文书在第一阶段协议违约重试耗尽后，拆单隔离避免 1 份异常拖垮同块其余文书。"""
    docs = [
        {"ref": "consultation_record-1", "text": "建议完善检查甲。遵照执行。"},
        {"ref": "consultation_record-2", "text": "建议完善检查乙。已完善检查乙。"},
        {"ref": "consultation_record-3", "text": "建议完善检查丙。遵照执行。"},
    ]

    class SplitFallbackClient:
        def __init__(self):
            self.chunk_calls = 0
            self.solo_calls = 0

        async def generate(self, prompt, **kwargs):
            if "DOCUMENTS_JSON=" in prompt:
                payload = json.loads(prompt.split("DOCUMENTS_JSON=", 1)[1])
                if len(payload) == 3:
                    self.chunk_calls += 1
                    # 前两次整块返回包含未落地引文的 _ReviewViolation
                    return {
                        "content": json.dumps(
                            {
                                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                                "documents": [
                                    {
                                        "ref": d["ref"],
                                        "scope": "ordinary",
                                        "suggestion_state": "present",
                                        "opinion_quotes": ["不存在的原文引文"],
                                        "feedback_quotes": [],
                                    }
                                    for d in payload
                                ],
                            },
                            ensure_ascii=False,
                        )
                    }
                self.solo_calls += 1
                doc = payload[0]
                if doc["ref"] == "consultation_record-1":
                    return opinions("建议完善检查甲。", "遵照执行。")
                if doc["ref"] == "consultation_record-2":
                    return {
                        "content": json.dumps(
                            {
                                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                                "documents": [
                                    {
                                        "ref": "consultation_record-2",
                                        "scope": "ordinary",
                                        "suggestion_state": "present",
                                        "opinion_quotes": ["建议完善检查乙。"],
                                        "feedback_quotes": ["已完善检查乙。"],
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        )
                    }
                # 第 3 份持续失败，只影响它自己，不拖垮第 1 份已确认缺陷
                return {
                    "content": json.dumps(
                        {
                            "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                            "documents": [
                                {
                                    "ref": "consultation_record-3",
                                    "scope": "ordinary",
                                    "suggestion_state": "present",
                                    "opinion_quotes": ["仍不存在的原文"],
                                    "feedback_quotes": [],
                                }
                            ],
                        },
                        ensure_ascii=False,
                    )
                }
            payload = json.loads(prompt.split("ROLE_FACTS_JSON=", 1)[1].split("\n资料结束", 1)[0])
            doc = payload[0]
            if doc["ref"] == "consultation_record-1":
                return response(examinations=[item("建议完善检查甲。", "遵照执行。", "generic")])
            return {
                "content": json.dumps(
                    {
                        "schema_version": record.SCHEMA_VERSION,
                        "documents": [
                            {
                                "ref": "consultation_record-2",
                                "medications": [],
                                "examinations": [item("建议完善检查乙。", "已完善检查乙。", "performed")],
                                "therapies": [],
                                "other_actions": [],
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            }

    client = SplitFallbackClient()
    outcome = await record.check_disposition_record(documents=docs, llm_client=client)
    assert client.chunk_calls == 2 and client.solo_calls >= 3
    assert outcome.status == "non_compliant"
    assert outcome.fact_refs == ("consultation_record-1",)


@pytest.mark.asyncio
async def test_explicit_temperature_client_receives_zero_temperature():
    """真实客户端显式声明 temperature 参数时传入 temperature=0.0 提升稳定性。"""
    seen_kwargs: list[dict] = []

    class DeterministicClient(Client):
        def supports_strict_json_schema(self):
            return True

        async def generate(self, prompt, *, enable_thinking=None, temperature=None, **kwargs):
            seen_kwargs.append({"enable_thinking": enable_thinking, "temperature": temperature, **kwargs})
            return await super().generate(prompt)

    client = DeterministicClient(
        opinions("建议加用甲药。", "遵照执行。"),
        response(medications=[item("建议加用甲药。", "遵照执行。", "generic")]),
    )
    outcome = await record.check_disposition_record(
        documents=documents("建议加用甲药。遵照执行。"), llm_client=client
    )
    assert outcome.status == "non_compliant"
    assert len(seen_kwargs) == 2
    for call_kw, expected_name in zip(
        seen_kwargs, ("lx0609_consultation_opinions", "lx0609_consultation_actions")
    ):
        assert call_kw["enable_thinking"] is False
        assert call_kw["temperature"] == 0.0
        assert call_kw["response_format"]["type"] == "json_schema"
        assert call_kw["response_format"]["json_schema"]["name"] == expected_name


def test_long_multi_specialty_document_under_4000_chars_not_truncated():
    """多科联合会诊记录（如 2,000 字）在 4,000 字上限内不再触发 _SourceGap。"""
    from app.services.luxian_0609.native_consultation_episode_execution import _documents

    long_note = "多科联合会诊记录：" + ("临床药学建议调整抗感染方案并监测肝肾功。" * 95)
    assert 1600 < len(long_note) < 4000
    docs = _documents([{"document_id": "doc-multi-1", "record_time": "2026-07-27 11:10:00", "record_content": long_note}])
    assert len(docs) == 1 and docs[0]["document_id"] == "doc-multi-1"


def test_no_action_with_trailing_feedback_quote_is_normalized_cleanly():
    """会诊意见为“暂无特殊处理”且句尾有“遵执。”时，模型顺带摘出 feedback_quotes 不应拖垮整批。"""
    docs = documents("眼科会诊意见：暂无特殊处理。遵执。")
    raw = {
        "content": json.dumps(
            {
                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "no_action",
                        "opinion_quotes": [],
                        "feedback_quotes": ["遵执。"],
                    }
                ],
            },
            ensure_ascii=False,
        )
    }
    parsed = record.parse_opinions(raw, docs)
    assert parsed["consultation_record-1"]["feedback_quotes"] == []


def test_unexpected_opinion_quote_on_non_target_raises_review_violation():
    docs = documents("麻醉科术前评估：无绝对禁忌症。遵执。")
    raw = {
        "content": json.dumps(
            {
                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "non_target",
                        "suggestion_state": "no_action",
                        "opinion_quotes": ["无绝对禁忌症。"],
                        "feedback_quotes": [],
                    }
                ],
            },
            ensure_ascii=False,
        )
    }
    with pytest.raises(record._ReviewViolation, match="unexpected role text"):
        record.parse_opinions(raw, docs)


@pytest.mark.asyncio
async def test_duplicate_action_triggers_single_review_retry_and_recovers(caplog):
    """第二阶段单文书重复列出同一 action_quote 时，经定向去重补核一次即可恢复正常结论。"""
    docs = documents("建议复查胸部CT。处理：暂未复查。")
    duplicate_resp = response(
        examinations=[
            item("复查胸部CT", "", "missing"),
            item("复查胸部CT", "", "missing"),
        ]
    )
    clean_resp = response(examinations=[item("复查胸部CT", "", "missing")])
    client = Client(opinions("建议复查胸部CT", "暂未复查"), duplicate_resp, clean_resp)

    outcome = await record.check_disposition_record(documents=docs, llm_client=client)

    assert (outcome.status, outcome.reason, outcome.llm_call_count) == (
        "non_compliant", "requirement_violated", 3,
    )
    assert outcome.fact_refs == ("consultation_record-1",)
    assert "duplicate action" in client.prompts[2]
    messages = [r.getMessage() for r in caplog.records if r.name == record.__name__]
    assert any("review_codes=duplicate_action" in message for message in messages)


@pytest.mark.asyncio
async def test_persistent_duplicate_action_fails_closed_after_single_retry():
    """定向去重补核一次后仍重复列出同一 action_quote 时，单文书保持 fail-closed 技术错误。"""
    docs = documents("建议复查胸部CT。处理：已复查胸部CT。")
    duplicate_resp = response(
        examinations=[
            item("复查胸部CT", "已复查胸部CT", "performed"),
            item("复查胸部CT", "已复查胸部CT", "performed"),
        ]
    )
    client = Client(opinions("建议复查胸部CT", "已复查胸部CT"), duplicate_resp, duplicate_resp)

    outcome = await record.check_disposition_record(documents=docs, llm_client=client)

    assert (outcome.status, outcome.reason, outcome.llm_call_count) == (
        "technical_error", "model_invalid_output", 3,
    )


@pytest.mark.asyncio
async def test_two_doc_mixed_proven_defect_and_persistent_duplicate_action_preserves_proven_defect():
    """两份文书中第一份已独立证实缺陷、第二份连续两次重复动作时，经单次去重重试后保留第一份已证实缺陷。"""
    docs = (
        {"ref": "consultation_record-1", "text": "建议复查胸部CT。处理：暂未复查。"},
        {"ref": "consultation_record-2", "text": "建议复查头颅CT。处理：已复查头颅CT。"},
    )
    two_doc_opinions = {
        "content": json.dumps(
            {
                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议复查胸部CT"],
                        "feedback_quotes": ["暂未复查"],
                    },
                    {
                        "ref": "consultation_record-2",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议复查头颅CT"],
                        "feedback_quotes": ["已复查头颅CT"],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    mixed_duplicate = {
        "content": json.dumps(
            {
                "schema_version": record.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [item("复查胸部CT", "", "missing")],
                        "therapies": [],
                        "other_actions": [],
                    },
                    {
                        "ref": "consultation_record-2",
                        "medications": [],
                        "examinations": [
                            item("复查头颅CT", "已复查头颅CT", "performed"),
                            item("复查头颅CT", "已复查头颅CT", "performed"),
                        ],
                        "therapies": [],
                        "other_actions": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    client = Client(two_doc_opinions, mixed_duplicate, mixed_duplicate)

    outcome = await record.check_disposition_record(documents=docs, llm_client=client)

    assert (outcome.status, outcome.reason, outcome.llm_call_count) == (
        "non_compliant", "requirement_violated", 3,
    )
    assert outcome.fact_refs == ("consultation_record-1",)


@pytest.mark.asyncio
async def test_two_doc_opinion_persistent_unexpected_role_text_splits_and_recovers():
    """两篇文书第一阶段连续两次只报 unexpected_role_text 时，先给出明确补核提示，仍失败才拆篇并按本篇证据恢复。"""
    docs = (
        {"ref": "consultation_record-1", "text": "普通会诊：建议复查胸部CT。处理：暂未复查。"},
        {"ref": "consultation_record-2", "text": "麻醉科术前评估：无绝对禁忌症。"},
    )
    contradictory_two_doc = {
        "content": json.dumps(
            {
                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议复查胸部CT"],
                        "feedback_quotes": ["暂未复查"],
                    },
                    {
                        "ref": "consultation_record-2",
                        "scope": "non_target",
                        "suggestion_state": "no_action",
                        "opinion_quotes": ["无绝对禁忌症"],
                        "feedback_quotes": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }

    class SplitRecoveryClient:
        def __init__(self) -> None:
            self.prompts: list[str] = []

        async def generate(self, prompt: str, **_kwargs):
            self.prompts.append(prompt)
            if "DOCUMENTS_JSON=" in prompt:
                payload = json.loads(prompt.split("DOCUMENTS_JSON=", 1)[1])
                if len(payload) == 2:
                    return contradictory_two_doc
                ref = payload[0]["ref"]
                if ref == "consultation_record-1":
                    return {
                        "content": json.dumps(
                            {
                                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                                "documents": [
                                    {
                                        "ref": "consultation_record-1",
                                        "scope": "ordinary",
                                        "suggestion_state": "present",
                                        "opinion_quotes": ["建议复查胸部CT"],
                                        "feedback_quotes": ["暂未复查"],
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        )
                    }
                return {
                    "content": json.dumps(
                        {
                            "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                            "documents": [
                                {
                                    "ref": "consultation_record-2",
                                    "scope": "non_target",
                                    "suggestion_state": "no_action",
                                    "opinion_quotes": [],
                                    "feedback_quotes": [],
                                }
                            ],
                        },
                        ensure_ascii=False,
                    )
                }
            return response(examinations=[item("复查胸部CT", "", "missing")])

    client = SplitRecoveryClient()
    outcome = await record.check_disposition_record(documents=docs, llm_client=client)

    assert (outcome.status, outcome.reason) == ("non_compliant", "requirement_violated")
    assert outcome.fact_refs == ("consultation_record-1",)
    # 2 次两篇合抽 + 第1篇(opinion+action=2次) + 第2篇(opinion=1次) = 5 次实际调用。
    assert outcome.llm_call_count == 5
    # 第二次合抽补核提示须明确要求先核对 scope 与 suggestion_state，再决定是否留空引文数组。
    assert "请先根据这篇原文重新核对 scope 和 suggestion_state。" in client.prompts[1]
    assert "仅当 scope=ordinary 且 suggestion_state=present 时，填写本篇的意见引文，并按原文填写反馈引文。" in client.prompts[1]
    assert "其他组合的两个引文数组都必须是 []。" in client.prompts[1]


@pytest.mark.asyncio
async def test_two_doc_opinion_does_not_split_when_retry_recovers_or_other_violation_occurs():
    """两篇文书在第二次补核通过时不拆篇；第二次报其他校验错时也不触发两篇专属拆篇。"""
    docs = (
        {"ref": "consultation_record-1", "text": "普通会诊：建议复查胸部CT。处理：已复查胸部CT。"},
        {"ref": "consultation_record-2", "text": "麻醉科术前评估：无绝对禁忌症。"},
    )
    contradictory = {
        "content": json.dumps(
            {
                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议复查胸部CT"],
                        "feedback_quotes": ["已复查胸部CT"],
                    },
                    {
                        "ref": "consultation_record-2",
                        "scope": "non_target",
                        "suggestion_state": "no_action",
                        "opinion_quotes": ["无绝对禁忌症"],
                        "feedback_quotes": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    recovered = {
        "content": json.dumps(
            {
                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议复查胸部CT"],
                        "feedback_quotes": ["已复查胸部CT"],
                    },
                    {
                        "ref": "consultation_record-2",
                        "scope": "non_target",
                        "suggestion_state": "no_action",
                        "opinion_quotes": [],
                        "feedback_quotes": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    action_ok = {
        "content": json.dumps(
            {
                "schema_version": record.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [item("复查胸部CT", "已复查胸部CT", "performed")],
                        "therapies": [],
                        "other_actions": [],
                    },
                    {
                        "ref": "consultation_record-2",
                        "medications": [],
                        "examinations": [],
                        "therapies": [],
                        "other_actions": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    # 首次即通过：不补核、不拆篇（2次调用：opinion + action）。
    client_first = Client(recovered, action_ok)
    outcome_first = await record.check_disposition_record(documents=docs, llm_client=client_first)
    assert (outcome_first.status, outcome_first.reason, outcome_first.llm_call_count) == (
        "compliant", "requirement_satisfied", 2,
    )

    # 第二次补核通过：不拆篇（3次调用：opinion×2 + action）。
    client_ok = Client(contradictory, recovered, action_ok)
    outcome_ok = await record.check_disposition_record(documents=docs, llm_client=client_ok)

    assert (outcome_ok.status, outcome_ok.reason, outcome_ok.llm_call_count) == (
        "compliant", "requirement_satisfied", 3,
    )
    # 全程未出现单篇 DOCUMENTS_JSON 拆篇调用。
    for prompt in client_ok.prompts:
        if "DOCUMENTS_JSON=" in prompt:
            assert len(json.loads(prompt.split("DOCUMENTS_JSON=", 1)[1])) == 2

    # 非 unexpected_role_text（如引文未落地）连续两次失败时，两篇文书不触发拆篇，直接 fail-closed。
    ungrounded = {
        "content": json.dumps(
            {
                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["不存在于原文的建议"],
                        "feedback_quotes": [],
                    },
                    {
                        "ref": "consultation_record-2",
                        "scope": "non_target",
                        "suggestion_state": "no_action",
                        "opinion_quotes": [],
                        "feedback_quotes": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    client_other = Client(ungrounded, ungrounded)
    outcome_other = await record.check_disposition_record(documents=docs, llm_client=client_other)
    assert (outcome_other.status, outcome_other.reason, outcome_other.llm_call_count) == (
        "technical_error", "model_invalid_output", 2,
    )


@pytest.mark.asyncio
async def test_two_doc_opinion_split_fails_closed_when_budget_exhausted_or_evidence_still_invalid(
    monkeypatch: pytest.MonkeyPatch,
):
    """预算不足或拆篇后单篇证据仍不成立时，绝不凭空报合规或医生漏写，统一 fail-closed。"""
    docs = (
        {"ref": "consultation_record-1", "text": "普通会诊：建议复查胸部CT。处理：已复查胸部CT。"},
        {"ref": "consultation_record-2", "text": "麻醉科术前评估：无绝对禁忌症。"},
    )
    contradictory_two = {
        "content": json.dumps(
            {
                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议复查胸部CT"],
                        "feedback_quotes": ["已复查胸部CT"],
                    },
                    {
                        "ref": "consultation_record-2",
                        "scope": "non_target",
                        "suggestion_state": "no_action",
                        "opinion_quotes": ["无绝对禁忌症"],
                        "feedback_quotes": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }

    # 1. 第二次合抽后剩余时间预算不足 -> 阻止拆篇，fail-closed 返回 technical_error。
    budget_answers = iter([True, False])
    monkeypatch.setattr(record, "follow_up_fits", lambda _client: next(budget_answers))
    budget_client = Client(contradictory_two, contradictory_two)
    budget_outcome = await record.check_disposition_record(documents=docs, llm_client=budget_client)
    assert (budget_outcome.status, budget_outcome.reason, budget_outcome.llm_call_count) == (
        "technical_error", "model_invalid_output", 2,
    )
    assert budget_outcome.fact_refs == ()

    # 2. 预算充足进入拆篇，但第2篇单篇仍持续矛盾（且无已证实缺陷）-> 不递归拆篇、不误报合规或漏写。
    monkeypatch.setattr(record, "follow_up_fits", lambda _client: True)

    class PersistentConflictAfterSplitClient:
        async def generate(self, prompt: str, **_kwargs):
            if "DOCUMENTS_JSON=" in prompt:
                payload = json.loads(prompt.split("DOCUMENTS_JSON=", 1)[1])
                if len(payload) == 2:
                    return contradictory_two
                ref = payload[0]["ref"]
                if ref == "consultation_record-1":
                    return {
                        "content": json.dumps(
                            {
                                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                                "documents": [
                                    {
                                        "ref": "consultation_record-1",
                                        "scope": "ordinary",
                                        "suggestion_state": "present",
                                        "opinion_quotes": ["建议复查胸部CT"],
                                        "feedback_quotes": ["已复查胸部CT"],
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        )
                    }
                return {
                    "content": json.dumps(
                        {
                            "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                            "documents": [
                                {
                                    "ref": "consultation_record-2",
                                    "scope": "non_target",
                                    "suggestion_state": "no_action",
                                    "opinion_quotes": ["无绝对禁忌症"],
                                    "feedback_quotes": [],
                                }
                            ],
                        },
                        ensure_ascii=False,
                    )
                }
            return response(examinations=[item("复查胸部CT", "已复查胸部CT", "performed")])

    still_bad_outcome = await record.check_disposition_record(
        documents=docs, llm_client=PersistentConflictAfterSplitClient()
    )
    assert (still_bad_outcome.status, still_bad_outcome.reason) == (
        "technical_error", "model_invalid_output",
    )
    assert still_bad_outcome.fact_refs == ()
    # 2次两篇合抽 + 第1篇(opinion+action=2次) + 第2篇(opinion重试=2次，单篇不递归) = 6次。
    assert still_bad_outcome.llm_call_count == 6


@pytest.mark.asyncio
async def test_two_doc_action_stage_behavior_remains_unchanged_without_splitting():
    """两篇文书第二阶段（action）行为不变：共享阈值保持 3，持续重复动作不触发拆篇，按原约定 fail-closed。"""
    assert record._SPLIT_FALLBACK_MIN_DOCS == 3
    docs = (
        {"ref": "consultation_record-1", "text": "建议复查胸部CT。处理：已复查胸部CT。"},
        {"ref": "consultation_record-2", "text": "建议复查头颅CT。处理：已复查头颅CT。"},
    )
    two_doc_opinions = {
        "content": json.dumps(
            {
                "schema_version": f"{record.SCHEMA_VERSION}-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议复查胸部CT"],
                        "feedback_quotes": ["已复查胸部CT"],
                    },
                    {
                        "ref": "consultation_record-2",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议复查头颅CT"],
                        "feedback_quotes": ["已复查头颅CT"],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    action_dup = {
        "content": json.dumps(
            {
                "schema_version": record.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [],
                        "examinations": [item("复查胸部CT", "已复查胸部CT", "performed")],
                        "therapies": [],
                        "other_actions": [],
                    },
                    {
                        "ref": "consultation_record-2",
                        "medications": [],
                        "examinations": [
                            item("复查头颅CT", "已复查头颅CT", "performed"),
                            item("复查头颅CT", "已复查头颅CT", "performed"),
                        ],
                        "therapies": [],
                        "other_actions": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    client = Client(two_doc_opinions, action_dup, action_dup)
    outcome = await record.check_disposition_record(documents=docs, llm_client=client)

    assert (outcome.status, outcome.reason, outcome.llm_call_count) == (
        "technical_error", "model_invalid_output", 3,
    )
    for prompt in client.prompts:
        if "DOCUMENTS_JSON=" in prompt:
            assert len(json.loads(prompt.split("DOCUMENTS_JSON=", 1)[1])) == 2


@pytest.mark.asyncio
async def test_disposition_distinguishes_generic_and_missing_feedback_with_per_document_basis():
    from app.services.luxian_0609.decision_binding import (
        bind_and_reduce_luxian_0609_rule_decisions,
    )
    from app.services.luxian_0609.evidence_snapshot_provider import (
        SnapshotSourceRows,
        build_luxian_0609_evidence_read_session,
    )

    rows = [
        {
            "document_id": "SYNTHETIC-DOC-1",
            "document_title": "请会诊执行记录",
            "record_time": "2026-08-10 09:30:00",
            "record_content": "会诊意见：建议给予头孢曲松抗感染，复查血常规。本科室反馈：以上已遵嘱执行。",
        },
        {
            "document_id": "SYNTHETIC-DOC-2",
            "document_title": "请会诊执行记录",
            "record_time": "2026-08-12 14:20:00",
            "record_content": "会诊意见：建议完善头颅MRI检查，监测血压变化。",
        },
    ]
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(record.RULE_ID,),
        institute_id="SYNTHETIC-INST",
        patient_id="SYNTHETIC-PAT",
        visit_id="SYNTHETIC-VISIT",
        source_schema=None,
        created_at="2026-08-15T10:00:00+08:00",
        row_reader=lambda **kw: SnapshotSourceRows.create(
            source_key=kw["source_key"],
            rows=rows if kw["source_key"] == "consultation_record" else [],
            truncated=False,
            limit_rows=48,
        ),
    )
    opinions = {
        "content": json.dumps(
            {
                "schema_version": record.SCHEMA_VERSION + "-opinions",
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议给予头孢曲松抗感染，复查血常规"],
                        "feedback_quotes": ["以上已遵嘱执行"],
                    },
                    {
                        "ref": "consultation_record-2",
                        "scope": "ordinary",
                        "suggestion_state": "present",
                        "opinion_quotes": ["建议完善头颅MRI检查，监测血压变化"],
                        "feedback_quotes": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    actions = {
        "content": json.dumps(
            {
                "schema_version": record.SCHEMA_VERSION,
                "documents": [
                    {
                        "ref": "consultation_record-1",
                        "medications": [item("给予头孢曲松抗感染", "以上已遵嘱执行", "generic")],
                        "examinations": [item("复查血常规", "以上已遵嘱执行", "generic")],
                        "therapies": [],
                        "other_actions": [],
                    },
                    {
                        "ref": "consultation_record-2",
                        "medications": [],
                        "examinations": [item("完善头颅MRI检查", "", "missing")],
                        "therapies": [],
                        "other_actions": [],
                    },
                ],
            },
            ensure_ascii=False,
        )
    }
    outcome = await episode.execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=(record.RULE_ID,),
        institute_id="SYNTHETIC-INST",
        patient_id="SYNTHETIC-PAT",
        visit_id="SYNTHETIC-VISIT",
        source_schema=None,
        llm_client=Client(opinions, actions),
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=(record.RULE_ID,),
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=(record.RULE_ID,),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    from app.services.luxian_0609.canonical_result_finalizer import (
        finalize_luxian_0609_reduced_customer_result,
    )

    result = finalize_luxian_0609_reduced_customer_result(
        decision=reduced[0],
        raw_customer_display_facts=dict(outcome.customer_display_facts).get(record.RULE_ID),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    facts = result["customer_display_facts"]
    assert facts["unspecific_document_count"] == 2
    assert facts["generic_feedback_document_count"] == 1
    assert facts["missing_feedback_document_count"] == 1
    assert len(facts["document_issues"]) == 2
    assert facts["document_issues"][0]["issue_kind"] == "generic_feedback"
    assert "给予头孢曲松抗感染" in facts["document_issues"][0]["unspecific_suggestions"]
    assert facts["document_issues"][0]["feedback_excerpt"] == "以上已遵嘱执行"
    assert facts["document_issues"][1]["issue_kind"] == "missing_feedback"
    assert "完善头颅MRI检查" in facts["document_issues"][1]["unspecific_suggestions"]
    assert "请会诊执行记录" in result["findings"]
    assert "1 篇仅写笼统回应" in result["findings"]
    assert "1 篇未记载申请科室处置反馈" in result["findings"]
    assert "给予头孢曲松抗感染" in result["findings"]
    assert "完善头颅MRI检查" in result["findings"]
    assert "逐篇核对依据（仅核对请会诊执行记录" in result["evidence"]
    assert "给予头孢曲松抗感染" in result["evidence"]
    assert "完善头颅MRI检查" in result["evidence"]
    assert "SYNTHETIC-DOC" not in json.dumps(facts, ensure_ascii=False)
    assert "consultation_record-" not in json.dumps(facts, ensure_ascii=False)
    assert "SYNTHETIC-DOC" not in result["findings"]
    assert "SYNTHETIC-DOC" not in result["evidence"]


@pytest.mark.asyncio
async def test_030105_findings_and_suggestion_include_specific_gap_reasons():
    from app.services.luxian_0609.customer_remediation import build_customer_remediation_suggestion
    from app.services.luxian_0609.customer_renderer import _consultation_disposition_finding_and_evidence

    text = (
        "心内科会诊意见：建议继续服用原降压药，0.5片 qod，注意监测血压。"
        "处理：遵会诊意见，建议继续降血压治疗，定期复查。"
    )
    client = Client(
        opinions(
            "建议继续服用原降压药，0.5片 qod，注意监测血压。",
            "遵会诊意见，建议继续降血压治疗，定期复查。",
        ),
        response(
            medications=[
                {
                    **item(
                        "建议继续服用原降压药，0.5片 qod，注意监测血压。",
                        "遵会诊意见，建议继续降血压治疗，定期复查。",
                        "generic",
                    ),
                    "gap_reason": "未写明0.5片 qod具体用法及血压监测安排",
                }
            ]
        ),
    )
    outcome = await record.check_disposition_record(documents=documents(text), llm_client=client)
    assert outcome.status == "non_compliant"
    assert len(outcome.document_issues) == 1
    issue = outcome.document_issues[0]
    assert issue["issue_kind"] == "generic_feedback"
    assert issue["gap_reasons"] == ["未写明0.5片 qod具体用法及血压监测安排"]

    safe_facts = record.safe_disposition_display_facts(
        {
            "failure_kind": "consultation_disposition_unspecific",
            "unspecific_document_count": 1,
            "generic_feedback_document_count": 1,
            "missing_feedback_document_count": 0,
            "document_issues": [
                {
                    "document_index": 1,
                    "document_title": "请会诊执行记录",
                    "record_time": "2026-10-01 11:34",
                    "issue_kind": "generic_feedback",
                    "unspecific_suggestions": list(issue["unspecific_suggestions"]),
                    "feedback_excerpt": issue["feedback_excerpt"],
                    "gap_reasons": list(issue["gap_reasons"]),
                }
            ],
        }
    )
    assert safe_facts is not None
    finding, evidence = _consultation_disposition_finding_and_evidence(safe_facts)
    suggestion = build_customer_remediation_suggestion(
        rule_id=record.RULE_ID,
        status="non_compliant",
        reason_code="requirement_violated",
        facts=safe_facts,
    )
    assert "0.5片 qod" in finding
    assert "原文回应：「遵会诊意见，建议继续降血压治疗，定期复查。」" in finding
    assert "具体缺漏：未写明0.5片 qod具体用法及血压监测安排" in finding
    assert "具体缺漏：未写明0.5片 qod具体用法及血压监测安排" in evidence
    assert "请会诊执行记录（2026-10-01 11:34）" in suggestion
    assert "未写明0.5片 qod具体用法及血压监测安排" in suggestion


@pytest.mark.asyncio
async def test_030105_partial_missing_with_existing_feedback_preserves_feedback_excerpt():
    text = (
        "会诊意见：建议加用甲药并监测血压。"
        "处理：遵会诊意见，继续对症治疗。"
    )
    client = Client(
        opinions("建议加用甲药并监测血压。", "遵会诊意见，继续对症治疗。"),
        response(
            medications=[
                {
                    **item("建议加用甲药并监测血压。", "", "missing"),
                    "gap_reason": "未回应加用甲药及监测血压安排",
                }
            ]
        ),
    )
    outcome = await record.check_disposition_record(documents=documents(text), llm_client=client)
    assert outcome.status == "non_compliant"
    assert outcome.document_issues[0]["issue_kind"] == "generic_feedback"
    assert outcome.document_issues[0]["feedback_excerpt"] == "遵会诊意见，继续对症治疗。"
    assert outcome.document_issues[0]["gap_reasons"] == ["未回应加用甲药及监测血压安排"]


def _synthetic_submitted_sample_state(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from sqlalchemy.engine import make_url
    from app.database import connection as business
    from app.services import case_material_snapshot as material
    from app.services.clinical_source_contract import KEYS

    monkeypatch.setenv("QC_CASE_MATERIAL_DIR", str(tmp_path))
    monkeypatch.setattr(
        business,
        "engine",
        SimpleNamespace(url=make_url("postgresql://synthetic@invalid.test/synthetic")),
    )
    identity = ("SYNTHETIC-I", "pdfp_SYNTHETIC", "pdfv_SYNTHETIC")
    schema = "pdfmat_012345abcdef"
    return {
        "identity": list(identity),
        "binding": material.source_binding(identity),
        "schema": schema,
        "validation_material": {"identity": list(identity), "schema": schema, "documents": []},
        "read_contract": {"table_identity_columns": {"consultation_record": list(KEYS)}},
        "tables": {"consultation_record": []},
        "columns": {"consultation_record": list(KEYS)},
    }


@pytest.mark.parametrize(
    ("source", "opinion_quotes", "feedback_quotes", "expected"),
    [
        # 1. 签名后带医生姓名 + 分号衔接笼统回应
        (
            "会诊意见：建议1周后复查胸部CT；以上会诊意见遵嘱执行。医生签名：张合成",
            ["建议1周后复查胸部CT"],
            ["以上会诊意见遵嘱执行。"],
            True,
        ),
        # 2. 逗号衔接短笼统回应“遵执。” + 医生姓名
        (
            "今专科医师会诊示：建议给予电针康复治疗,遵执。医生签名:李合成",
            ["建议给予电针康复治疗"],
            ["遵执。"],
            True,
        ),
        # 3. 含“处理:”结构标签与非固定词表笼统回应
        (
            "会诊意见：建议完善胃肠镜检查。处理:遵会诊意见执行，与患者及家属进一步沟通胃肠镜检查。医生签名:",
            ["建议完善胃肠镜检查"],
            ["遵会诊意见执行，与患者及家属进一步沟通胃肠镜检查。"],
            True,
        ),
        # 4. 含“会诊执行:”结构标签与仅回应部分建议（其余遗漏）
        (
            "会诊意见：建议完善痰检验及支气管镜检查。会诊执行:患者家属表示不行支气管镜检查。医生签名:",
            ["建议完善痰检验及支气管镜检查"],
            ["患者家属表示不行支气管镜检查。"],
            True,
        ),
        # 5. 完全无反馈但文书完整至医生签名
        (
            "会诊意见：建议完善腹部彩超检查。医生签名：王合成",
            ["建议完善腹部彩超检查"],
            [],
            True,
        ),
        # 6. 意见与反馈之间仅有会诊医师客套结语（我科随访/谢邀）
        (
            "会诊意见：建议复查血常规，我科随访。以上已遵嘱执行。医生签名：",
            ["建议复查血常规"],
            ["以上已遵嘱执行。"],
            True,
        ),
        # 反例 7. 截断无医生签名 -> fail-closed
        (
            "会诊意见：建议完善腹部彩超检查。遵执。",
            ["建议完善腹部彩超检查"],
            ["遵执。"],
            False,
        ),
        # 反例 8. 医生签名后存在临床正文 -> fail-closed
        (
            "会诊意见：建议完善腹部彩超检查。遵执。医生签名：已安排明日彩超。",
            ["建议完善腹部彩超检查"],
            ["遵执。"],
            False,
        ),
        # 反例 9. 意见与反馈之间跳过未引用的具体处置正文 -> fail-closed
        (
            "会诊意见：建议给予气压治疗。已予气压治疗。遵照执行。医生签名：张合成",
            ["建议给予气压治疗"],
            ["遵照执行。"],
            False,
        ),
        # 反例 10. 反馈引文之后至签名前遗漏具体处置正文 -> fail-closed
        (
            "会诊意见：建议给予气压治疗。遵照执行，已予气压治疗。医生签名：张合成",
            ["建议给予气压治疗"],
            ["遵照执行"],
            False,
        ),
        # 反例 11. 声称无反馈但意见之后至签名前存在具体处置正文 -> fail-closed
        (
            "会诊意见：建议完善腹部彩超。已安排明日腹部彩超。医生签名：张合成",
            ["建议完善腹部彩超"],
            [],
            False,
        ),
        # 反例 12. 多段反馈引文之间跳过具体处置句子 -> fail-closed
        (
            "会诊意见：建议甲药和乙药。已用甲药。已用乙药。遵照执行。医生签名：张合成",
            ["建议甲药和乙药"],
            ["已用甲药", "遵照执行"],
            False,
        ),
        # 反例 13. 存在多个医生签名（疑似拼接文书） -> fail-closed
        (
            "会诊意见：建议甲药。医生签名：甲。遵执。医生签名：乙",
            ["建议甲药"],
            ["遵执"],
            False,
        ),
    ],
)
def test_submitted_complete_disposition_evidence_hard_boundaries(
    monkeypatch, tmp_path, source, opinion_quotes, feedback_quotes, expected
):
    from app.services import case_material_snapshot as material
    from app.services.material_review import material_review

    state = _synthetic_submitted_sample_state(monkeypatch, tmp_path)
    role = {"opinion_quotes": opinion_quotes, "feedback_quotes": feedback_quotes}
    with material.activate(state), material_review():
        assert record._has_complete_submitted_disposition_evidence(source, role) is expected
    # 非登记样本上下文（如自动取材或未激活 material_review）下绝不放行。
    assert record._has_complete_submitted_disposition_evidence(source, role) is False
    auto_state = {**state, "automatic_material": {"sources": {}}}
    with material.activate(auto_state), material_review():
        assert record._has_complete_submitted_disposition_evidence(source, role) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "expected_status", "expected_reason", "expected_positive"),
    [
        ("signed_generic_comma", "non_compliant", "requirement_violated", True),
        ("signed_missing_partial", "non_compliant", "requirement_violated", True),
        ("unquoted_middle_concrete", "data_gap", "source_readiness_unproven", False),
        ("stage2_transport_error", "data_gap", "source_readiness_unproven", False),
        ("other_doc_truncated_issue", "data_gap", "source_readiness_unproven", False),
    ],
)
async def test_submitted_sample_consultation_end_to_end_binding_and_guard(
    monkeypatch, tmp_path, no_response_freeze, variant, expected_status, expected_reason, expected_positive
):
    from app.services import case_material_snapshot as material
    from app.services.material_review import material_review
    from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
    from app.services.luxian_0609.evidence_snapshot_provider import (
        SnapshotSourceRows,
        build_luxian_0609_evidence_read_session,
    )

    state = _synthetic_submitted_sample_state(monkeypatch, tmp_path)
    if variant == "signed_generic_comma":
        content = "请康复科会诊示:建议给予电刺激治疗以缓解疼痛,遵执。医生签名:张合成"
        op_ans = opinions("建议给予电刺激治疗以缓解疼痛", "遵执。")
        act_ans = response(item("给予电刺激治疗以缓解疼痛", "遵执。", "generic"))
    elif variant == "signed_missing_partial":
        content = "请感染科会诊示:建议诱导痰检验及支气管镜检查。会诊执行:患者家属拒绝支气管镜检查。医生签名:李合成"
        op_ans = opinions("建议诱导痰检验及支气管镜检查", "患者家属拒绝支气管镜检查。")
        act_ans = response(
            examinations=(
                item("诱导痰检验", "", "missing"),
                item("支气管镜检查", "患者家属拒绝支气管镜检查。", "declined"),
            )
        )
    elif variant == "unquoted_middle_concrete":
        content = "请康复科会诊示:建议给予电刺激治疗。本科已安排电刺激治疗。遵执。医生签名:张合成"
        op_ans = opinions("建议给予电刺激治疗", "遵执。")
        act_ans = response(item("给予电刺激治疗", "遵执。", "generic"))
    elif variant == "stage2_transport_error":
        content = "请康复科会诊示:建议给予电刺激治疗以缓解疼痛,遵执。医生签名:张合成"
        op_ans = opinions("建议给予电刺激治疗以缓解疼痛", "遵执。")
        act_ans = RuntimeError("模拟二阶段调用异常")
    else:  # other_doc_held_issue
        content = "请感染科会诊示:建议诱导痰检验及支气管镜检查。会诊执行:患者家属拒绝支气管镜检查。医生签名:李合成"
        op_ans = opinions("建议诱导痰检验及支气管镜检查", "患者家属拒绝支气管镜检查。")
        act_ans = response(
            examinations=(
                item("诱导痰检验", "", "missing"),
                item("支气管镜检查", "患者家属拒绝支气管镜检查。", "declined"),
            )
        )

    rows = [
        {
            "document_id": "SYN-CONSULT-1",
            "document_title": "请会诊执行记录",
            "record_time": "2026-08-20 14:14:00",
            "record_content": content,
        }
    ]
    if variant == "other_doc_truncated_issue":
        rows.append(
            {
                "document_id": "SYN-CONSULT-TRUNC",
                "document_title": "请会诊执行记录",
                "record_time": "2026-08-21 10:00:00",
                "record_content": "受损文书[截断]",
            }
        )
    state["tables"]["consultation_record"] = rows
    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(record.RULE_ID,),
        institute_id="SYNTHETIC-I",
        patient_id="pdfp_SYNTHETIC",
        visit_id="pdfv_SYNTHETIC",
        source_schema=state["schema"],
        created_at="2026-08-25T10:00:00+08:00",
        row_reader=lambda **kwargs: SnapshotSourceRows.create(
            source_key=kwargs["source_key"],
            rows=rows,
            truncated=False,
            limit_rows=48,
        ),
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(record.RULE_ID,),
            decision_rule_ids=(record.RULE_ID,),
            institute_id="SYNTHETIC-I",
            patient_id="pdfp_SYNTHETIC",
            visit_id="pdfv_SYNTHETIC",
            source_schema=state["schema"],
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=Client(op_ans, act_ans),
        )
        reduced, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(record.RULE_ID,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert (reduced.final_state.value, reduced.reason_code) == (expected_status, expected_reason)
    assert bool(exec_res.decisions[0].positive_document_refs) is expected_positive


@pytest.mark.parametrize("wrapper_key", ["choices", "content", "text", "output_text", "response"])
def test_payload_extracts_all_supported_llm_response_shapes(wrapper_key):
    raw_json = json.dumps({"schema_version": record.SCHEMA_VERSION, "documents": []}, ensure_ascii=False)
    if wrapper_key == "choices":
        resp = {"choices": [{"finish_reason": "stop", "message": {"content": raw_json}}]}
    else:
        resp = {wrapper_key: raw_json}
    assert record._payload(resp) == {"schema_version": record.SCHEMA_VERSION, "documents": []}
    content, _ = record._review_response_parts(resp)
    assert content == raw_json


def _order_exec_response(*items):
    return {
        "content": json.dumps(
            {
                "schema_version": record.ORDER_EXECUTION_SCHEMA_VERSION,
                "items": list(items),
            },
            ensure_ascii=False,
        )
    }


@pytest.mark.asyncio
async def test_030105_order_execution_clears_generic_feedback_when_orders_match():
    text = "会诊意见：建议加用左氧氟沙星滴眼液 qid 抗炎；完善胸部CT检查。处理：遵会诊意见执行。"
    client = Client(
        opinions("建议加用左氧氟沙星滴眼液 qid 抗炎；完善胸部CT检查。", "遵会诊意见执行。"),
        response(
            medications=[item("建议加用左氧氟沙星滴眼液 qid 抗炎", "遵会诊意见执行。", "generic")],
            examinations=[item("完善胸部CT检查", "遵会诊意见执行。", "generic")],
        ),
        _order_exec_response(
            {
                "ref": "consultation_record-1",
                "action_index": 1,
                "verdict": "matched",
                "matched_order_refs": ["order-drug-1"],
                "matched_summary": "长期医嘱：左氧氟沙星滴眼液 qid",
                "gap_reason": "",
            },
            {
                "ref": "consultation_record-1",
                "action_index": 2,
                "verdict": "matched",
                "matched_order_refs": ["order-nondrug-1"],
                "matched_summary": "临时医嘱：胸部CT平扫",
                "gap_reason": "",
            },
        ),
    )
    orders = (
        {
            "ref": "order-drug-1",
            "order_kind": "drug",
            "name": "左氧氟沙星滴眼液",
            "dose": "1滴",
            "frequency": "qid",
            "route": "滴眼",
            "repeat_indicator": "长期",
            "start_time": "2026-07-20 16:20:00",
            "end_time": "",
            "order_status": "新开",
            "canceled_datetime": "",
        },
        {
            "ref": "order-nondrug-1",
            "order_kind": "nondrug",
            "name": "胸部CT平扫",
            "dose": "1次",
            "frequency": "",
            "route": "检查",
            "repeat_indicator": "临时",
            "start_time": "2026-07-20 16:25:00",
            "end_time": "",
            "order_status": "执行",
            "canceled_datetime": "",
        },
    )
    outcome = await record.check_disposition_record(
        documents=documents(text),
        order_records=orders,
        llm_client=client,
    )
    assert outcome.status == "compliant"
    assert outcome.reason == "requirement_satisfied"
    assert outcome.order_checked is True
    assert outcome.order_fact_refs == ("order-drug-1", "order-nondrug-1")
    assert outcome.llm_call_count == 3


@pytest.mark.asyncio
async def test_030105_order_execution_partial_match_keeps_non_compliant_with_matched_note():
    from app.services.luxian_0609.customer_renderer import _consultation_disposition_finding_and_evidence

    text = "会诊意见：建议继续服用原降压药0.5片 qod，注意监测血压。处理：遵会诊意见，继续降压治疗。"
    client = Client(
        opinions("建议继续服用原降压药0.5片 qod，注意监测血压。", "遵会诊意见，继续降压治疗。"),
        response(
            medications=[item("建议继续服用原降压药0.5片 qod，注意监测血压。", "遵会诊意见，继续降压治疗。", "generic")],
        ),
        _order_exec_response(
            {
                "ref": "consultation_record-1",
                "action_index": 1,
                "verdict": "partial",
                "matched_order_refs": ["order-nondrug-bp"],
                "matched_summary": "长期医嘱：测血压 每日2次",
                "gap_reason": "医嘱已有血压监测，但未见降压药0.5片 qod处方",
            },
        ),
    )
    orders = (
        {
            "ref": "order-nondrug-bp",
            "order_kind": "nondrug",
            "name": "测血压(无费用)",
            "dose": "",
            "frequency": "每日2次",
            "route": "治疗",
            "repeat_indicator": "长期",
            "start_time": "2026-07-19 14:00:00",
            "end_time": "2026-07-21 08:00:00",
            "order_status": "新开",
            "canceled_datetime": "",
        },
    )
    outcome = await record.check_disposition_record(
        documents=documents(text),
        order_records=orders,
        llm_client=client,
    )
    assert outcome.status == "non_compliant"
    assert outcome.order_checked is True
    assert outcome.order_fact_refs == ("order-nondrug-bp",)
    issue = outcome.document_issues[0]
    assert issue["matched_order_notes"] == ["长期医嘱：测血压 每日2次"]
    assert issue["gap_reasons"] == ["医嘱已有血压监测，但未见降压药0.5片 qod处方"]

    safe_facts = record.safe_disposition_display_facts(
        {
            "failure_kind": "consultation_disposition_unspecific",
            "unspecific_document_count": 1,
            "generic_feedback_document_count": 1,
            "missing_feedback_document_count": 0,
            "order_checked": True,
            "document_issues": [
                {
                    "document_index": 1,
                    "document_title": "请会诊执行记录",
                    "record_time": "2026-07-20 15:59",
                    "issue_kind": "generic_feedback",
                    "unspecific_suggestions": list(issue["unspecific_suggestions"]),
                    "feedback_excerpt": issue["feedback_excerpt"],
                    "gap_reasons": list(issue["gap_reasons"]),
                    "matched_order_notes": list(issue["matched_order_notes"]),
                    "order_checked": True,
                }
            ],
        }
    )
    assert safe_facts is not None
    finding, evidence = _consultation_disposition_finding_and_evidence(safe_facts)
    assert "已同步核对住院医嘱" in finding
    assert "有效医嘱已见：长期医嘱：测血压 每日2次" in finding
    assert "具体缺漏：医嘱已有血压监测，但未见降压药0.5片 qod处方" in finding
    assert "已结合请会诊执行记录与本次住院有效医嘱核对" in evidence


@pytest.mark.asyncio
async def test_030105_order_execution_excludes_voided_and_pre_consult_ended_orders():
    text = "会诊意见：建议加用甲药口服。处理：遵会诊意见执行。"
    client = Client(
        opinions("建议加用甲药口服。", "遵会诊意见执行。"),
        response(medications=[item("建议加用甲药口服。", "遵会诊意见执行。", "generic")]),
    )
    orders = (
        {
            "ref": "order-void",
            "order_kind": "drug",
            "name": "甲药",
            "dose": "1片",
            "frequency": "qd",
            "route": "口服",
            "repeat_indicator": "长期",
            "start_time": "2026-07-20 16:10:00",
            "end_time": "",
            "order_status": "作废",
            "canceled_datetime": "2026-07-20 16:15:00",
        },
        {
            "ref": "order-ended-before",
            "order_kind": "drug",
            "name": "甲药",
            "dose": "1片",
            "frequency": "qd",
            "route": "口服",
            "repeat_indicator": "长期",
            "start_time": "2026-07-18 09:00:00",
            "end_time": "2026-07-19 18:00:00",
            "order_status": "停止",
            "canceled_datetime": "",
        },
    )
    outcome = await record.check_disposition_record(
        documents=documents(text),
        order_records=orders,
        llm_client=client,
    )
    assert outcome.status == "non_compliant"
    assert outcome.order_checked is True
    assert outcome.order_fact_refs == ()


    # 窗口内无有效候选医嘱，不应再多发第 3 次 LLM 调用。
    assert outcome.llm_call_count == 2


@pytest.mark.asyncio
async def test_030105_order_execution_rejects_hallucinated_order_ref():
    text = "会诊意见：建议加用甲药口服。处理：遵会诊意见执行。"
    client = Client(
        opinions("建议加用甲药口服。", "遵会诊意见执行。"),
        response(medications=[item("建议加用甲药口服。", "遵会诊意见执行。", "generic")]),
        _order_exec_response(
            {
                "ref": "consultation_record-1",
                "action_index": 1,
                "verdict": "matched",
                "matched_order_refs": ["order-hallucinated-999"],
                "matched_summary": "不存在的医嘱",
                "gap_reason": "",
            },
        ),
    )
    orders = (
        {
            "ref": "order-real-other",
            "order_kind": "drug",
            "name": "氯化钠注射液",
            "dose": "250ml",
            "frequency": "qd",
            "route": "静脉滴注",
            "repeat_indicator": "长期",
            "start_time": "2026-07-20 16:10:00",
            "end_time": "",
            "order_status": "新开",
            "canceled_datetime": "",
        },
    )
    outcome = await record.check_disposition_record(
        documents=documents(text),
        order_records=orders,
        llm_client=client,
    )
    assert outcome.status == "non_compliant"
    assert outcome.order_checked is True
    assert outcome.order_fact_refs == ()


@pytest.mark.asyncio
async def test_030105_order_bucket_aggregation_preserves_nondrug_and_late_drug_orders():
    """P0 回归：150 条药嘱+150 条非药嘱不再被 80 上限截断，聚合分桶后非药与后段新开药均进入核对。"""
    text = "会诊意见：建议加用美罗培南抗感染，复查胸部CT及血气分析。处理：遵会诊意见执行。"
    orders = []
    # 120 条重复生理盐水 + 29 条其他静滴 + 第 150 条才是会诊后 30min 新开的美罗培南
    for i in range(1, 121):
        orders.append({
            "ref": f"order-drug-nacl-{i}",
            "order_kind": "drug",
            "name": "0.9%氯化钠注射液",
            "dose": "250ml",
            "frequency": "qd",
            "route": "静脉滴注",
            "repeat_indicator": "长期",
            "start_time": f"2026-07-18 08:{i % 60:02d}:00",
            "end_time": "",
            "order_status": "新开",
            "canceled_datetime": "",
        })
    orders.append({
        "ref": "order-drug-mero-150",
        "order_kind": "drug",
        "name": "注射用美罗培南",
        "dose": "1g",
        "frequency": "q8h",
        "route": "静脉滴注",
        "repeat_indicator": "长期",
        "start_time": "2026-07-20 16:30:00",
        "end_time": "",
        "order_status": "新开",
        "canceled_datetime": "",
    })
    for i in range(1, 41):
        orders.append({
            "ref": f"order-nondrug-abg-{i}",
            "order_kind": "nondrug",
            "name": "血气分析",
            "dose": "1次",
            "frequency": "",
            "route": "检验",
            "repeat_indicator": "临时",
            "start_time": f"2026-07-{21 + (i - 1) // 24:02d} {(i - 1) % 24:02d}:00:00",
            "end_time": "",
            "order_status": "执行",
            "canceled_datetime": "",
        })
    orders.append({
        "ref": "order-nondrug-ct-99",
        "order_kind": "nondrug",
        "name": "胸部CT平扫",
        "dose": "1次",
        "frequency": "",
        "route": "检查",
        "repeat_indicator": "临时",
        "start_time": "2026-07-20 16:45:00",
        "end_time": "",
        "order_status": "执行",
        "canceled_datetime": "",
    })

    client = Client(
        opinions("建议加用美罗培南抗感染，复查胸部CT及血气分析。", "遵会诊意见执行。"),
        response(
            medications=[item("建议加用美罗培南抗感染", "遵会诊意见执行。", "generic")],
            examinations=[
                item("复查胸部CT", "遵会诊意见执行。", "generic"),
                item("血气分析", "遵会诊意见执行。", "generic"),
            ],
        ),
        _order_exec_response(
            {
                "ref": "consultation_record-1",
                "action_index": 1,
                "verdict": "matched",
                "matched_order_refs": ["order-drug-mero-150"],
                "matched_summary": "长期医嘱注射用美罗培南1g q8h",
                "gap_reason": "",
            },
            {
                "ref": "consultation_record-1",
                "action_index": 2,
                "verdict": "matched",
                "matched_order_refs": ["order-nondrug-ct-99"],
                "matched_summary": "临时医嘱胸部CT平扫",
                "gap_reason": "",
            },
            {
                "ref": "consultation_record-1",
                "action_index": 3,
                "verdict": "matched",
                "matched_order_refs": ["order-nondrug-abg-1"],
                "matched_summary": "血气分析共40次",
                "gap_reason": "",
            },
        ),
    )
    outcome = await record.check_disposition_record(
        documents=documents(text),
        order_records=orders,
        llm_client=client,
    )
    # 确认第 3 次调用的 prompt 中同时包含美罗培南、胸部CT、血气分析且已聚合 count=40
    order_prompt = client.prompts[2]
    assert "order-drug-mero-150" in order_prompt
    assert "order-nondrug-ct-99" in order_prompt
    assert "血气分析" in order_prompt and '"count":40' in order_prompt
    assert outcome.status == "compliant"
    assert outcome.order_checked is True


@pytest.mark.asyncio
async def test_030105_same_day_morning_order_included_for_evening_consult_record():
    """P1 回归：同日 10:11 开立的中药处方，晚间 18:54 补录会诊执行记录时纳入窗口。"""
    text = "中医科会诊意见：予以生脉饮加减口服。处理：遵会诊意见加用药物。"
    docs = [{
        "ref": "consultation_record-1",
        "time": "2026-10-02 18:54:00",
        "text": text,
        "document_title": "请会诊执行记录",
    }]
    orders = (
        {
            "ref": "order-drug-tcm-1",
            "order_kind": "drug",
            "name": "党参(生脉饮加减)",
            "dose": "15g",
            "frequency": "qd",
            "route": "口服",
            "repeat_indicator": "临时",
            "start_time": "2026-10-02 10:11:00",
            "end_time": "",
            "order_status": "核实",
            "canceled_datetime": "",
        },
    )
    client = Client(
        opinions("予以生脉饮加减口服。", "遵会诊意见加用药物。"),
        response(medications=[item("予以生脉饮加减口服。", "遵会诊意见加用药物。", "generic")]),
        _order_exec_response(
            {
                "ref": "consultation_record-1",
                "action_index": 1,
                "verdict": "matched",
                "matched_order_refs": ["order-drug-tcm-1"],
                "matched_summary": "同日已开立生脉饮加减中药处方",
                "gap_reason": "",
            },
        ),
    )
    outcome = await record.check_disposition_record(documents=docs, order_records=orders, llm_client=client)
    assert outcome.status == "compliant"
    assert outcome.order_fact_refs == ("order-drug-tcm-1",)


@pytest.mark.asyncio
async def test_030105_near_discharge_within_24h_allows_ama_discharge_exemption():
    """P1 回归：会诊后 24h 内有出院记录且明确记载家属签字自动出院时可免责；72h 后出院不触发。"""
    text = "会诊意见：动态复查感染指标。处理：遵嘱。"
    docs = [{
        "ref": "consultation_record-1",
        "time": "2026-01-03 09:14:00",
        "text": text,
        "document_title": "请会诊执行记录",
    }]
    near_followups = (
        {
            "ref": "followup-discharge_record-1",
            "source": "discharge_record",
            "time": "2026-01-03 10:35:00",
            "text": "家属要求放弃继续住院治疗并签字自动出院。",
        },
    )
    client = Client(
        opinions("动态复查感染指标。", "遵嘱。"),
        response(examinations=[item("动态复查感染指标。", "遵嘱。", "generic")]),
        {
            "content": json.dumps(
                {
                    "schema_version": record.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
                    "items": [
                        {
                            "ref": "consultation_record-1",
                            "action_index": 1,
                            "resolution": "discharged_before_followup",
                            "consultation_comm_quote": "",
                            "followup_ref": "followup-discharge_record-1",
                            "refusal_quote": "家属要求放弃继续住院治疗并签字自动出院。",
                        }
                    ],
                },
                ensure_ascii=False,
            )
        },
    )
    outcome = await record.check_disposition_record(
        documents=docs,
        followup_documents=near_followups,
        llm_client=client,
    )
    assert outcome.status == "compliant"
    assert outcome.followup_fact_refs == ("followup-discharge_record-1",)

    # 负例：72h 后出院不满足 24h 门控，裸写“遵嘱”不调用后续病程（保持 2 次调用且违规）
    far_followups = (
        {
            "ref": "followup-discharge_record-1",
            "source": "discharge_record",
            "time": "2026-01-06 10:35:00",
            "text": "家属要求放弃继续住院治疗并签字自动出院。",
        },
    )
    far_client = Client(
        opinions("动态复查感染指标。", "遵嘱。"),
        response(examinations=[item("动态复查感染指标。", "遵嘱。", "generic")]),
    )
    far_outcome = await record.check_disposition_record(
        documents=docs,
        followup_documents=far_followups,
        llm_client=far_client,
    )
    assert far_outcome.status == "non_compliant"
    assert far_outcome.llm_call_count == 2
