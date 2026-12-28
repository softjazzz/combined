"""以合成的已发布事实验证缺项文案，不读病历、不调用模型。"""
from copy import deepcopy

import pytest

from app.services.luxian_0609.basic_timeliness_customer_projection import (
    RESCUE_CONTENT_FIELDS,
    validate_published_rescue_content_facts,
)
from app.services.luxian_0609.customer_renderer import project_saved_item_for_role
from app.services.luxian_0609.remediation_copy_service import build_remediation_copy_payload
from app.services.luxian_0609.discharge_rescue_copy import discharge_rescue_message
from app.services.luxian_0609.discharge_result_mapping import validate_published_discharge_facts

COURSE = "LX0609-08-01-05"
RESCUE = "LX0609-09-01-02"


def _atom(index, state):
    return {
        "document_index": index, "state": state,
        "start": 0 if state == "present" else None, "end": 4 if state == "present" else None,
    }


def _course():
    return {
        "verification_kind": "discharge_course_content",
        "documents": [
            {"document_index": i, "source": source, "document_ref": str(i) * 64, "text_length": 30}
            for i, source in enumerate(["discharge_record", "discharge_record", "surgery_record"], 1)
        ],
        "checks": [
            {"field": key, "basis": "不应直接展示的自由文本", **_atom(i, state)}
            for i, values in enumerate([("present", "missing", "uncertain"), ("present", "present", "present")], 1)
            for key, state in zip(("treatment", "evolution", "outcome"), values)
        ],
        "events": [{
            "document_index": 3, "kind": "surgery", "start": 0, "end": 6,
            "matches": [_atom(1, "present"), _atom(2, "missing")],
        }],
    }


def test_discharge_only_reports_confirmed_fields_for_same_record_and_omitted_event():
    facts = _course()
    before = deepcopy(facts)
    assert validate_published_discharge_facts(rule_id=COURSE, raw=facts) == facts
    title, finding, _, advice = discharge_rescue_message(rule_id=COURSE, facts=facts)
    assert "第1份出院记录已记录具体诊疗措施。" in finding
    assert "未明确记录：第1份出院记录的病情演变" in finding
    assert "第2份出院记录未提及住院期间的实际手术" in finding
    assert "第3份出院记录" not in finding
    assert "需人工复核" in finding
    assert "症状、体征或病情的变化" in advice and "实际手术" in advice
    assert "疗效" not in advice and "自由文本" not in finding + advice
    assert title == "诊疗经过未写明病情演变、实际手术"
    assert facts == before


def test_course_partial_extraction_preserves_limitations_without_projecting_new_defects():
    facts = _course()
    facts["review"] = {"stages": {"A": "failed"}, "unresolved_events": [{"note": "原文不可转写"}]}
    _, finding, _, advice = discharge_rescue_message(rule_id=COURSE, facts=facts)
    assert "其余内容尚不能判定" in finding and "未作为确定缺项" in finding
    assert "原文不可转写" not in finding + advice


def _rescue():
    events = []
    for i, missing in enumerate(["rescue_outcome", "participant_titles"], 1):
        fields = {k: {"state": "present"} for k in RESCUE_CONTENT_FIELDS}
        fields[missing] = {"state": "absent"}
        fields["rescue_time"] = {"state": "unknown"}
        events.append({
            "event_index": i, "record_time": "", "body_scope": "complete",
            "field_facts": fields, "missing_fields": [missing], "unknown_fields": ["rescue_time"],
        })
    return {
        "content_state": "non_compliant", "source_label": "抢救记录", "target_document": "rescue_record",
        "required_fields": list(RESCUE_CONTENT_FIELDS), "missing_fields": ["rescue_outcome", "participant_titles"],
        "unknown_fields": ["rescue_time"], "failure_kind": "", "rescue_content_events": events,
    }


def test_rescue_splits_events_and_excludes_unknown():
    facts = _rescue()
    assert validate_published_rescue_content_facts(facts) == facts
    _, finding, _, advice = discharge_rescue_message(rule_id=RESCUE, facts=facts)
    first, second, _ = finding.split("。")
    assert first.startswith("第1份抢救记录已记录") and first.endswith("但未写明抢救结果")
    assert second.startswith("第2份抢救记录已记录") and second.endswith("但未写明参加抢救人员的专业技术职称")
    assert "抢救时间" not in finding + advice
    assert "职称" in advice and "抢救后的病情及结果" in advice and "抢救措施" not in advice


def test_rescue_doctor_trimmed_facts_do_not_invent_present_elements():
    facts = _rescue()
    for event in facts["rescue_content_events"]:
        event["field_facts"] = {key: {"state": "absent"} for key in event["missing_fields"]}
    _, finding, _, _ = discharge_rescue_message(rule_id=RESCUE, facts=facts)
    assert "已记录" not in finding
    assert "第1份抢救记录未写明抢救结果" in finding


@pytest.mark.parametrize("rule_id,facts", [
    (COURSE, {"verification_kind": "discharge_course_pending"}),
    (COURSE, {"verification_kind": "discharge_course_content", "checks": [], "documents": [], "events": []}),
    (RESCUE, {"content_state": "data_gap", "missing_fields": ["rescue_time"]}),
    (RESCUE, {**_rescue(), "missing_fields": ["自由文本"]}),
    ("LX0609-09-01-01", _rescue()),
])
def test_no_confirmed_defects_or_unsupported_payload_preserves_existing_path(rule_id, facts):
    assert discharge_rescue_message(rule_id=rule_id, facts=facts) is None


def test_mixed_course_doctor_receives_only_confirmed_issues_and_matching_guidance():
    facts = _course()
    original = {"rule_id": COURSE, "status": "non_compliant", "reason_code": "requirement_violated",
                "customer_display_facts": facts, "findings": "待复核", "conclusion": "待复核"}
    before = deepcopy(original)
    doctor = project_saved_item_for_role(original, role="doctor")
    assert original == before
    assert "第1份出院记录已记录具体诊疗措施" in doctor["conclusion"]
    assert "第2份出院记录未提及住院期间的实际手术" in doctor["conclusion"]
    assert "需人工复核" not in doctor["conclusion"] and "待复核" not in doctor["conclusion"]
    assert all(row["state"] == "missing" for row in doctor["customer_display_facts"]["checks"])
    for item in (doctor, original):
        guidance = build_remediation_copy_payload(item=item)
        assert guidance["guidance"] == discharge_rescue_message(rule_id=COURSE, facts=facts)[-1]
        assert guidance["mode"] == "guidance_only" and guidance["can_copy"] is False
