"""术前文书缺项说明使用正式执行链的已核验字段，禁止根据缺项清单推断其余齐全。"""
from copy import deepcopy

from app.services.luxian_0609.preop_completeness_copy import (
    preop_incomplete_message,
    preop_incomplete_title,
)
from app.services.luxian_0609.surgery_document_result_mapping import (
    safe_surgery_document_customer_display_facts,
)
from app.services.luxian_0609.remediation_copy_service import build_remediation_copy_payload
from tests.unit.test_luxian_0609_preop_unknown_delivery import RULE, publish


def _state(state, quote=None):
    return {"state": state, "quote": quote, "reviewed_all_sections": True}


def _discussion():
    items = {
        "preop_preparation": "已完善术前准备",
        "surgical_indication": "疼痛影响日常生活",
        "surgical_plan": "拟行腹腔镜手术",
        "risk_and_prevention": "考虑出血风险，已备血",
        "participants_with_titles": "参会人员为甲主任医师和乙主治医师",
        "specific_opinions": _state("missing"),
        "chair_summary": "主持人小结同意手术",
        "discussion_date": _state("missing"),
        "recorder_signature": _state("unknown"),
    }
    return publish(items, source_rows={"presurg_discussion": [{
        "document_id": "D1", "record_time": "2026-10-07 10:00:00",
        "record_content": "。".join(text for text in items.values() if isinstance(text, str)) + "。",
    }]})


def test_discussion_opinions_distinguished_from_chair_and_attendance():
    final, calls = _discussion()
    assert (calls, final["status"], final["reason_code"]) == (1, "non_compliant", "requirement_violated")
    facts = final["customer_display_facts"]
    assert facts["missing_fields"] == ["specific_opinions"]
    present = facts["documents"][0]["present_fields"]
    assert "discussion_date" in present and "recorder_signature" not in present
    assert "甲主任" not in str(facts)
    assert preop_incomplete_title(rule_id=RULE, facts=facts) == "术前讨论记录未体现参会人员的具体讨论意见"
    findings = final["findings"]
    for text in ("已记录", "参加人员及职称", "主持人小结", "集体讨论意见"):
        assert text in findings
    assert "记录者签名" not in findings and "未开展" not in findings
    assert "实际讨论" in final["suggestion"] and "集体讨论" in final["suggestion"]
    assert safe_surgery_document_customer_display_facts(rule_id=RULE, raw=facts) == facts


def test_summary_unknown_excluded_from_both_positives_and_recommendation():
    items = {
        "brief_condition": "腹部疼痛",
        "preop_diagnosis": "胆囊炎",
        "surgical_indication": "反复疼痛",
        "planned_procedure": "腹腔镜胆囊切除术",
        "planned_anesthesia": _state("missing"),
        "precautions": _state("unknown"),
        "surgeon_preop_visit": "术者术前已查看患者",
    }
    final, calls = publish(items, rule="LX0609-04-01-04", source_rows={"presurg_summary": [{
        "document_id": "D1", "record_time": "2026-10-07 10:00:00",
        "record_content": "。".join(text for text in items.values() if isinstance(text, str)) + "。",
    }]})
    assert (calls, final["status"], final["reason_code"]) == (1, "non_compliant", "requirement_violated")
    facts = final["customer_display_facts"]
    assert facts["missing_fields"] == ["planned_anesthesia"]
    assert facts["uncertain_fields"] == ["precautions"]
    assert "precautions" not in facts["documents"][0]["present_fields"]
    assert "已记录简要病情" in final["findings"]
    assert "注意事项的内容无法确认" in final["findings"]
    assert "拟施麻醉方式" in final["suggestion"] and "注意事项" not in final["suggestion"]


def test_old_or_multi_document_facts_do_not_claim_present_fields():
    final, _ = _discussion()
    facts = deepcopy(final["customer_display_facts"])
    doc = facts["documents"][0]
    doc.pop("present_fields")
    for multiple in (False, True):
        if multiple:
            facts["documents"].append({**doc, "document_index": 2, "missing_fields": []})
        safe = safe_surgery_document_customer_display_facts(rule_id=RULE, raw=facts)
        assert safe == facts
        findings, evidence, suggestion = preop_incomplete_message(rule_id=RULE, facts=safe)
        assert "已记录" not in findings
        assert "集体讨论" in suggestion
        if multiple:
            assert "有缺项的术前讨论记录" in findings
            assert "逐份核对" in evidence
    assert preop_incomplete_message(rule_id=RULE, facts={}) is None


def test_unrecognized_conflicting_or_duplicated_present_facts_are_not_delivered():
    final, _ = _discussion()
    facts = deepcopy(final["customer_display_facts"])
    for present in (["非白名单内容"], ["specific_opinions"], ["surgical_plan"] * 2, "chair_summary", [None]):
        facts["documents"][0]["present_fields"] = present
        assert safe_surgery_document_customer_display_facts(rule_id=RULE, raw=facts) is None


def test_confirmed_guidance_uses_same_description_without_raw_keys_or_copy():
    final, _ = _discussion()
    payload = build_remediation_copy_payload(item=final)
    assert payload["guidance"] == final["suggestion"]
    assert not payload["can_copy"] and not payload["copy_template"]
    assert "主持人小结" in payload["verified_facts"][0]["value"]
    assert "specific_opinions" not in str(payload["verified_facts"])
    final["customer_display_facts"] = {"missing_fields": ["未核验的任意文本"]}
    fallback = build_remediation_copy_payload(item=final)
    assert "未核验的任意文本" not in str(fallback["verified_facts"])
