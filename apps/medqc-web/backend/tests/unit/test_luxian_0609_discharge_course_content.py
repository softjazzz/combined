"""固定响应验证分阶段合同；不将这些替身测试当作语义准确性验收。

用户口径（2026-10-11）：重要住院事件由程序按结构化来源确定，模型只做 A（出院记录自身）和 C（事件是否提到）。
"""
import copy
import json

import pytest

from app.services.luxian_0609.extended_document.discharge_course_content import (
    RULE_ID, SCHEMA, evaluate_discharge_course_content,
)
from app.services.luxian_0609.extended_document import discharge_course_stages as stages
from app.services.luxian_0609.discharge_result_mapping import validate_published_discharge_facts
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.native_extended_document_execution import execute_luxian_0609_native_extended_document_rules
from tests.unit.test_luxian_0609_native_extended_document_execution import _session, _canonical_extended_result

TEXT = "入院后予头孢曲松抗感染治疗。发热消退，咳嗽较前减轻。出院时体温正常、能自主活动。"
SURGERY = "腹腔镜胆囊切除术。"


def atom(state="present", span=1):
    return {"state": state, "span_id": span if state != "missing" else None,
            "conflict_span_id": span if state == "uncertain" else None,
            "conflict_kind": "meaning" if state == "uncertain" else "none"}


_DEFAULT_BASIS = {
    "treatment": {
        "present": "已写明具体抗感染药物治疗方案",
        "missing": "诊疗经过未交代具体诊疗措施",
        "uncertain": "治疗措施表述存在歧义",
    },
    "evolution": {
        "present": "已写明发热消退及咳嗽减轻等病情演变",
        "missing": "诊疗经过仅罗列用药与检查，未交代症状体征或病情走向演变",
        "uncertain": "病情演变前后表述存在冲突",
    },
    "outcome": {
        "present": "已写明出院时体温正常及活动恢复等转归情况",
        "missing": "未交代住院治疗后的疗效或转归情况",
        "uncertain": "疗效转归表述存在冲突",
    },
}


def field_atom(field, state="present", span=1, basis=None):
    return {**atom(state, span), "basis": _DEFAULT_BASIS[field][state] if basis is None else basis}


def payload(*, missing=None, uncertain=None, surgery=False, event_state="present"):
    return {
        "A": {"schema_version": SCHEMA + "-A", "discharges": [{"document_index": 1, "fields": {
            f: field_atom(f, "missing" if missing == f else "uncertain" if uncertain == f else "present", i)
            for i, f in enumerate(stages.FIELDS, 1)}}]},
        "C": {"schema_version": SCHEMA + "-C", "events": ([{"event_id": 1, "matches": [
            {"document_index": 1, **atom(event_state, 4 if event_state == "present" else 1)}]}] if surgery else [])},
    }


class Client:
    def __init__(self, result=None, fail=(), bad_once=()):
        self.result, self.fail, self.bad_once, self.calls = result or payload(), fail, set(bad_once), []

    def supports_strict_json_schema(self):
        return True

    async def generate(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        stage = prompt.splitlines()[0][-1]
        if stage in self.fail:
            raise TimeoutError()
        if stage in self.bad_once:
            self.bad_once.discard(stage)
            return {"content": "不是JSON", "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}}
        return {"content": json.dumps(self.result[stage], ensure_ascii=False),
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}}


async def run(response=None, *, text=TEXT, surgery=False, unavailable=(), fail=(), bad_once=()):
    rows = {"discharge_record": [{"document_id": "discharge", "treatment_course": text}]}
    if surgery:
        rows["surgery_record"] = [{"document_id": "surgery", "surgery_name": SURGERY}]
    snapshot, materials = _session(rows, unavailable_sources=frozenset(unavailable))
    client = Client(response, fail, bad_once)
    executed = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=(RULE_ID,), decision_rule_ids=(RULE_ID,), evidence_snapshot=snapshot,
        evidence_materials=materials, llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=executed.decisions, expected_rule_ids=(RULE_ID,), snapshot=snapshot, evidence_materials=materials,
    )
    final = _canonical_extended_result(rule_id=RULE_ID, snapshot=snapshot, materials=materials,
                                       result=executed, reduced=reduced)
    return executed, final, client


def test_span_coordinates_preserve_duplicate_text_and_unicode():
    text = "字段：恢复良好。\n另一个字段：恢复良好。🙂可活动！"
    for span in stages.segments(text):
        ref = stages.anchor({"document_index": 1, "text": text}, span["span_id"])
        assert text[ref["start"]:ref["end"]] == span["text"]


@pytest.mark.parametrize("span", [True, 0, -1, 999, "1", None])
def test_invalid_span_cannot_create_evidence(span):
    with pytest.raises(ValueError):
        stages.anchor({"document_index": 1, "text": TEXT}, span)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [None, *stages.FIELDS])
async def test_field_completeness_survives_publication(missing):
    result, final, client = await run(payload(missing=missing))
    assert final["status"] == ("non_compliant" if missing else "compliant")
    # 无结构化事件时只调用 A。
    assert result.llm_call_count == len(client.calls) == 1
    assert result.total_tokens == 30
    assert all(not c[1]["allow_length_retry"] for c in client.calls)
    assert final["customer_display_facts"] == dict(result.customer_display_facts)[RULE_ID]
    assert final["customer_display_facts"]["review"]["stages"] == {"A": "complete", "B": "complete", "C": "skipped"}


@pytest.mark.asyncio
@pytest.mark.parametrize("state,expected", [("present", "compliant"), ("missing", "non_compliant"), ("uncertain", "data_gap")])
async def test_fixed_event_comparison(state, expected):
    result, final, client = await run(payload(surgery=True, event_state=state), text=TEXT + SURGERY, surgery=True)
    assert final["status"] == expected
    assert result.llm_call_count == len(client.calls) == 2
    facts = final["customer_display_facts"]
    assert facts == dict(result.customer_display_facts)[RULE_ID]
    assert bool(facts["review"]["conflicts"]) == (state == "uncertain")
    assert facts["review"]["event_basis"][0] == {
        "event_index": 0, "importance_kind": "actual_procedure",
        "anchors": [{"document_index": 2, "start": 0, "end": facts["documents"][1]["text_length"]}]}
    if state == "missing":
        from app.services.luxian_0609.customer_renderer import customer_finding_from_controlled_facts
        assert "出院记录未提及住院期间的实际手术" in customer_finding_from_controlled_facts(rule_id=RULE_ID, facts=facts)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["A", "C"])
async def test_stage_failure_preserves_other_facts_and_reports_incomplete(stage):
    response = payload(missing="treatment" if stage != "A" else None, surgery=True, event_state="missing")
    result, final, client = await run(response, text=TEXT + SURGERY, surgery=True, fail=(stage,))
    assert final["status"] == "non_compliant"
    facts = final["customer_display_facts"]
    assert facts["review"]["stages"][stage] == "failed"
    from app.services.luxian_0609.customer_renderer import customer_finding_from_controlled_facts
    assert "未完成" in customer_finding_from_controlled_facts(rule_id=RULE_ID, facts=facts)
    # 传输错误不重试。
    assert len(client.calls) == 2
    assert result.total_tokens == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["A", "C"])
async def test_protocol_violation_retries_once(stage):
    result, final, client = await run(payload(surgery=True), text=TEXT + SURGERY, surgery=True, bad_once=(stage,))
    assert final["status"] == "compliant"
    assert result.llm_call_count == len(client.calls) == 3
    assert result.total_tokens == 90
    retried = [p for p, _ in client.calls if p.startswith("阶段" + stage)]
    assert len(retried) == 2 and "上一次输出未通过校验" in retried[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["duplicate_a", "missing_a", "invalid_span", "new_c_event", "uncertain_without_evidence"])
async def test_invalid_response_fails_closed_after_one_retry(mode):
    response = payload(surgery=True)
    if mode == "duplicate_a":
        response["A"]["discharges"] *= 2
    elif mode == "missing_a":
        response["A"]["discharges"] = []
    elif mode == "invalid_span":
        response["A"]["discharges"][0]["fields"]["treatment"]["span_id"] = 999
    elif mode == "new_c_event":
        response["C"]["events"][0]["event_id"] = 2
    else:
        # 真实样本：给了候选片段和冲突类型，却没有冲突依据片段。
        response["C"]["events"][0]["matches"][0].update(state="uncertain", conflict_span_id=None, conflict_kind="time")
    _, final, client = await run(response, text=TEXT + SURGERY, surgery=True)
    assert final["status"] == "data_gap"
    assert len(client.calls) == 3
    if mode == "uncertain_without_evidence":
        # 重试附上违反的合同条款，而不是原样重发。
        assert "找不到具体冲突依据" in client.calls[-1][0]


@pytest.mark.asyncio
async def test_unavailable_and_truncated_material_skip_model():
    for kwargs in ({"unavailable": ("rescue_record",)}, {"text": "长" * 60001}, {"text": ""}):
        result, final, client = await run(**kwargs)
        assert final["status"] == "data_gap" and result.llm_call_count == 0 and not client.calls


@pytest.mark.asyncio
async def test_no_discharge_is_not_applicable():
    snapshot, materials = _session({})
    client = Client()
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=client)
    assert result.state == "not_applicable" and not client.calls


@pytest.mark.asyncio
async def test_structured_events_shared_summary_and_input_isolation():
    rows = {"discharge_record": [{"document_id": "d", "treatment_course": TEXT + "住院期间转科治疗。"}],
            "transfer_out_record": [{"document_id": "o", "document_title": "转出记录", "submit_datetime": "2026-01-02 10:00:00"}],
            "transfer_in_record": [{"document_id": "i", "document_title": "转入记录", "submit_datetime": "2026-01-02 11:00:00"}],
            "senior_course_record": [{"document_id": "c", "record_content": "病程不再作为事件来源。"}],
            "discharge_record_diagnosis": [{"document_id": "d", "diagnosis_name": "肺炎"}]}
    response = payload()
    response["C"]["events"] = [{"event_id": i, "matches": [{"document_index": 1, **atom(span=4)}]} for i in (1, 2)]
    snapshot, materials = _session(rows)
    client = Client(response)
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=client)
    assert result.state == "compliant"
    assert result.facts["events"][0]["matches"] == result.facts["events"][1]["matches"]
    assert [e["kind"] for e in result.facts["events"]] == ["change", "change"]
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=result.facts) == result.facts
    inputs = {p.splitlines()[0][-1]: json.loads(p.split("以下为受控资料：\n")[1]) for p, _ in client.calls}
    for stage in ("A", "C"):
        assert [d["source"] for d in inputs[stage]["documents"]] == ["discharge_record", "discharge_record_diagnosis"]
    assert [e["event_label"] for e in inputs["C"]["fixed_events"]] == ["转科", "转科"]
    assert "转出记录" in inputs["C"]["fixed_events"][0]["event_text"]
    assert inputs["A"]["documents"][1]["parent_document_index"] == 1


TRANSFER_DOCS = {
    "transfer_out_record": [{"document_id": "o", "document_title": "转出记录", "submit_datetime": "2026-01-02 10:00:00"}],
    "transfer_in_record": [{"document_id": "i", "document_title": "转入记录", "submit_datetime": "2026-01-02 11:00:00"}],
}


def _fixed_events(client):
    prompt = next(p for p, _ in client.calls if p.startswith("阶段C"))
    return json.loads(prompt.split("以下为受控资料：\n")[1])["fixed_events"]


@pytest.mark.asyncio
async def test_transfer_events_follow_formal_transfer_orders():
    # 真实样本形态：转入/转出文书只有标题和时间；转科医嘱写明转入科室，且转 ICU 无对应文书。
    rows = {"discharge_record": [{"document_id": "d", "treatment_course": TEXT + "转入胸外科手术，术后转ICU，后转回胸外科。"}],
            **TRANSFER_DOCS,
            "inpat_nondrug_order": [
                {"order_id": "1", "order_name": "转入胸外科", "order_status": "新开", "prescribed_datetime": "2026-01-02 08:34:00"},
                {"order_id": "2", "order_name": "转入ICU", "order_status": "新开", "prescribed_datetime": "2026-01-04 12:15:00"},
                {"order_id": "3", "order_name": "转入胸外科", "order_status": "作废", "prescribed_datetime": "2026-01-05 08:00:00"},
                {"order_id": "4", "order_name": "外科护理常规", "order_status": "新开", "prescribed_datetime": "2026-01-02 08:40:00"}]}
    response = payload()
    response["C"]["events"] = [{"event_id": i, "matches": [{"document_index": 1, **atom(span=4)}]} for i in (1, 2)]
    snapshot, materials = _session(rows)
    client = Client(response)
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=client)
    assert result.state == "compliant"
    events = _fixed_events(client)
    # 作废医嘱与护理常规不构成事件；同一次转科不再按转出、转入文书拆成两个事件。
    assert [e["event_label"] for e in events] == ["转科", "转科"]
    assert "转入胸外科" in events[0]["event_text"] and "转入ICU" in events[1]["event_text"]
    assert not any("转出记录" in e["event_text"] or "转入记录" in e["event_text"] for e in events)
    assert {d["source"] for d in result.facts["documents"]} == {"discharge_record", "inpat_nondrug_order"}
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=result.facts) == result.facts


@pytest.mark.asyncio
@pytest.mark.parametrize("orders", ["none", "unavailable"])
async def test_transfer_documents_remain_events_without_transfer_orders(orders):
    rows = {"discharge_record": [{"document_id": "d", "treatment_course": TEXT + "住院期间转科治疗。"}],
            "transfer_out_record": [{**TRANSFER_DOCS["transfer_out_record"][0],
                                     "transferout_department": "普通外科", "transferin_department": "呼吸内科"}],
            "transfer_in_record": TRANSFER_DOCS["transfer_in_record"]}
    unavailable = frozenset()
    if orders == "none":
        rows["inpat_nondrug_order"] = [{"order_id": "1", "order_name": "内科护理常规", "order_status": "新开"}]
    else:
        unavailable = frozenset({"inpat_nondrug_order"})
    response = payload()
    response["C"]["events"] = [{"event_id": i, "matches": [{"document_index": 1, **atom(span=4)}]} for i in (1, 2)]
    snapshot, materials = _session(rows, unavailable_sources=unavailable)
    client = Client(response)
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=client)
    assert result.state == "compliant"
    events = _fixed_events(client)
    assert len(events) == 2 and "转出记录" in events[0]["event_text"]
    # 文书填了科室时一并提供给模型，用于对应出院记录中的转科表述。
    assert "普通外科" in events[0]["event_text"] and "呼吸内科" in events[0]["event_text"]


@pytest.mark.asyncio
async def test_pathology_without_returned_result_is_not_an_event():
    rows = {"discharge_record": [{"document_id": "d", "treatment_course": TEXT}],
            "pathology_exam_report": [{"pathology_id": "p", "specimen_name": "胆囊", "report_datetime": "2026-01-03"}]}
    snapshot, materials = _session(rows)
    client = Client()
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=client)
    assert result.state == "compliant" and result.llm_call_count == 1
    assert not result.facts["events"]
    rows["pathology_exam_report"][0]["diagnosis"] = "慢性胆囊炎。"
    response = payload()
    response["C"]["events"] = [{"event_id": 1, "matches": [{"document_index": 1, **atom("missing")}]}]
    snapshot, materials = _session(rows)
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=Client(response))
    assert result.state == "non_compliant"
    assert result.facts["events"][0]["kind"] == "test"


@pytest.mark.asyncio
async def test_publication_rejects_missing_basis_and_conflicts():
    _, final, _ = await run(payload(surgery=True, event_state="uncertain"), text=TEXT + SURGERY, surgery=True)
    facts = final["customer_display_facts"]
    for key in ("event_basis", "conflicts"):
        bad = copy.deepcopy(facts)
        bad["review"][key] = []
        assert validate_published_discharge_facts(rule_id=RULE_ID, raw=bad) is None
    bad = copy.deepcopy(facts)
    bad["review"]["event_basis"][0]["anchors"][0]["end"] = 999999
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=bad) is None


@pytest.mark.asyncio
async def test_legacy_saved_facts_remain_readable():
    _, final, _ = await run()
    old = copy.deepcopy(final["customer_display_facts"])
    old.pop("review")
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=old) == old
    # 旧阶段 B 从病程识别的事件，已发布事实仍可读取。
    _, final, _ = await run(payload(surgery=True), text=TEXT + SURGERY, surgery=True)
    old = copy.deepcopy(final["customer_display_facts"])
    old.pop("review")
    old["documents"][1]["source"] = "daily_course_record"
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=old) == old


@pytest.mark.asyncio
async def test_unlinked_diagnosis_stops_before_model():
    snapshot, materials = _session({"discharge_record": [{"document_id": "d", "treatment_course": TEXT}],
                                  "discharge_record_diagnosis": [{"document_id": "other", "diagnosis_name": "骨折"}]})
    client = Client()
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=client)
    assert result.state == "data_gap" and not client.calls


@pytest.mark.asyncio
async def test_prompt_budget_never_silently_truncates_or_counts_non_calls(monkeypatch):
    from app.services.luxian_0609.extended_document import discharge_course_content as module
    monkeypatch.setattr(module, "MAX_PROMPT_CHARS", 1)
    result, final, client = await run()
    assert final["status"] == "data_gap"
    assert result.llm_call_count == 0 and not client.calls


@pytest.mark.asyncio
async def test_multiple_discharges_cannot_share_missing_coverage():
    response = payload(surgery=True)
    response["A"]["discharges"].append({"document_index": 2, "fields": {f: field_atom(f, span=i) for i, f in enumerate(stages.FIELDS, 1)}})
    response["C"]["events"][0]["matches"] = [
        {"document_index": 1, **atom(span=4)}, {"document_index": 2, **atom("missing")}]
    snapshot, materials = _session({"discharge_record": [
        {"document_id": "d1", "treatment_course": TEXT + SURGERY},
        {"document_id": "d2", "treatment_course": TEXT}], "surgery_record": [{"surgery_name": SURGERY}]})
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=Client(response))
    assert result.state == "non_compliant"
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=result.facts) == result.facts
    response["C"]["events"][0]["matches"] = response["C"]["events"][0]["matches"][:1]
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=Client(response))
    assert result.state == "data_gap" and result.facts["review"]["stages"]["C"] == "failed"


@pytest.mark.asyncio
async def test_structured_temperature_and_response_time_are_forwarded():
    class _TempClient(Client):
        def structured_output_temperature(self):
            return 0.0

        async def generate(self, prompt, **kwargs):
            out = await super().generate(prompt, **kwargs)
            out["response_time"] = 0.25
            return out

    snapshot, materials = _session({"discharge_record": [{"document_id": "d1", "treatment_course": TEXT}]})
    client = _TempClient(payload())
    result = await evaluate_discharge_course_content(snapshot=snapshot, materials=materials, llm_client=client)
    assert result.state == "compliant"
    assert client.calls[0][1]["temperature"] == 0.0
    assert client.calls[0][1]["enable_thinking"] is False
    assert result.api_time == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_judgment_basis_and_excerpts_surface_for_doctor_review():
    result, final, _ = await run(payload(missing="evolution", surgery=True, event_state="missing"), surgery=True)
    assert final["status"] == "non_compliant"
    facts = final["customer_display_facts"]
    by_field = {c["field"]: c for c in facts["checks"]}
    assert by_field["evolution"]["basis"] == _DEFAULT_BASIS["evolution"]["missing"]
    assert "excerpt" not in by_field["evolution"]
    assert "头孢曲松" in by_field["treatment"]["excerpt"]
    assert "腹腔镜胆囊切除术" in facts["events"][0]["excerpt"]
    # 主结论保持精炼一句，不拼成长段；详细条理化依据落在 evidence 与 customer_display_facts。
    assert "未明确记录：第1份出院记录的病情演变" in final["findings"]
    assert "判断依据：" not in final["findings"]
    assert final["evidence"].startswith("判断依据：\n")
    assert "- 病情演变（缺失）：诊疗经过仅罗列用药与检查，未交代症状体征或病情走向演变" in final["evidence"]
    assert "- 具体诊疗措施（已记录）" in final["evidence"]
    assert "- 未提及重要事件：实际手术（「腹腔镜胆囊切除术。」）" in final["evidence"]

    # 缺失状态不得夹带 excerpt，超长 basis 也必须被白名单拒收。
    bad_missing = copy.deepcopy(facts)
    bad_missing["checks"][1]["excerpt"] = "伪造摘录"
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=bad_missing) is None
    bad_basis = copy.deepcopy(facts)
    bad_basis["checks"][1]["basis"] = "长" * 121
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=bad_basis) is None


@pytest.mark.asyncio
async def test_blank_basis_triggers_retry_and_legacy_facts_without_basis_still_render():
    response = payload(missing="evolution")
    response["A"]["discharges"][0]["fields"]["evolution"]["basis"] = "   "
    _, final, client = await run(response)
    assert final["status"] == "data_gap"
    assert len(client.calls) == 2
    assert "basis" in client.calls[-1][0]

    _, good_final, _ = await run(payload(missing="evolution"))
    legacy = copy.deepcopy(good_final["customer_display_facts"])
    for check in legacy["checks"]:
        check.pop("basis", None)
        check.pop("excerpt", None)
    assert validate_published_discharge_facts(rule_id=RULE_ID, raw=legacy) == legacy
    from app.services.luxian_0609.customer_renderer import (
        _discharge_course_judgment_basis,
        customer_finding_from_controlled_facts,
    )
    rendered = customer_finding_from_controlled_facts(rule_id=RULE_ID, facts=legacy)
    assert "未明确记录：第1份出院记录的病情演变" in rendered
    assert "- 病情演变（缺失）：出院记录未见明确描述" in _discharge_course_judgment_basis(legacy)
