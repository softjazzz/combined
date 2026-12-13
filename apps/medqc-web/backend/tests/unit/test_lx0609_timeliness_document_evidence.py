"""入院与首程时限只使用有效登记和实际文书内容。"""

import pytest

from app.services.luxian_0609.customer_evidence_enrichment import trace_customer_evidence

from test_qc_poc_material_to_verdict import ADM, BAD, FIRST, GAP, OK, at, exercise


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.parametrize("rule,source,title,field", [
        (ADM, "admission_record", "入院记录", "history_of_present_illness"),
        (FIRST, "first_course_record", "首次病程记录", "case_characteristic"),
    ]),
    pytest.mark.parametrize("time,expected", [(at(1), OK), (at(1, 3), BAD)]),
]

BODY = "患者腹痛伴反酸三天，入院后完善检查并评估病情。"


def materials(source, title, time):
    return {
        "inpat_registration": [{"admission_datetime": at(0)}],
        source: [{"document_id": "A", "document_title": title, "chief_complaint": "",
                  "record_content": BODY, "record_datetime": time}],
    }


@pytest.mark.parametrize("placeholder", ["请输入病历内容", "暂无相关病历资料"])
async def test_template_does_not_prove_completion(rule, source, title, field, time, expected, placeholder):
    rows = materials(source, title, time)
    row = rows[source][0]
    row["record_content"] = placeholder
    result = (await exercise((rule,), rows))[rule]
    assert result["status"] == GAP
    row[field] = BODY + "联系电话：13800001234"
    result = (await exercise((rule,), rows))[rule]
    assert result["status"] == expected
    if expected == BAD:
        evidence, = result["customer_evidence"]
        assert evidence["field_path"] == field
        assert BODY in evidence["evidence_excerpt"]
        assert "13800001234" not in evidence["evidence_excerpt"]
        assert trace_customer_evidence(evidence, rows[source]) == "verified_field_excerpt"


async def test_void_registration_cannot_anchor_time(rule, source, title, field, time, expected):
    rows = materials(source, title, time)
    row = rows["inpat_registration"][0]
    row["patient_status"] = "已作废"
    result = (await exercise((rule,), rows))[rule]
    assert (result["status"], result["reason_code"]) == (GAP, "authoritative_time_missing")
    row["patient_status"] = "在院"
    assert (await exercise((rule,), rows))[rule]["status"] == expected


async def test_conflicting_versions_cannot_select_earlier_time(rule, source, title, field, time, expected):
    rows = materials(source, title, time)
    other_time = at(1, 3) if time == at(1) else at(1)
    rows[source].append(dict(rows[source][0], record_datetime=other_time))
    result = (await exercise((rule,), rows))[rule]
    assert (result["status"], result["reason_code"]) == (GAP, "linkage_unresolved")


async def test_late_finding_requires_locatable_document(rule, source, title, field, time, expected):
    rows = materials(source, title, time)
    rows[source][0].pop("document_id")
    result = (await exercise((rule,), rows))[rule]
    if expected == BAD:
        assert (result["status"], result["reason_code"]) == (GAP, "linkage_unresolved")
    else:
        assert result["status"] == OK


async def test_repeated_identity_cannot_support_unlocatable_finding(rule, source, title, field, time, expected):
    rows = materials(source, title, time)
    rows[source].append(dict(rows[source][0]))
    result = (await exercise((rule,), rows))[rule]
    if expected == BAD:
        assert (result["status"], result["reason_code"]) == (GAP, "linkage_unresolved")
    else:
        assert result["status"] == OK
