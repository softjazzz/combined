"""合成快照验证单篇主诉、鉴别诊断、首程和入院时间的证据边界。"""

import pytest

from test_luxian_0609_course_frozen_sections import (
    ADMISSION_RULE, COURSE_BODY, DIFFERENTIAL_RULE, _018_output, _frozen, _Model, _run_frozen,
)
from test_qc_poc_material_to_verdict import ADM, FIRST, at, exercise

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("rule,source,label,time", [
    (ADM, "admission_record", "入院记录", at(1, 2)),
    (FIRST, "first_course_record", "首次病程记录", at(9)),
])
async def test_late_submission_only_explains_missing_time(rule, source, label, time):
    rows = {
        "inpat_registration": [{"admission_datetime": at(0)}],
        source: [{"document_id": "S1", "document_title": label, "submit_datetime": time,
                  "chief_complaint": "腹痛3天", "record_content": "已完成病史采集、体格检查、诊断分析和治疗计划。"}],
    }
    result = (await exercise((rule,), rows))[rule]
    assert (result["status"], result["reason_code"]) == ("data_gap", "document_completion_time_missing")
    assert result["missing_fields"] == [f"{label}实际书写时间（仅有提交时间）"]
    assert f"{label}只有提交时间" in result["findings"]


@pytest.mark.parametrize("child_status", ["empty_unconfirmed", "table_missing"])
async def test_nonspecific_complaint_is_grounded_in_single_document(monkeypatch, child_status):
    tables = {
        "admission_record": [{
            "document_id": "A1", "chief_complaint": "乏力2天",
            "record_content": "主诉：乏力2天。\n现病史：患者2天前感乏力。\n初步诊断：1. 社区获得性肺炎\n",
        }],
        "diagnosis": [],
    }
    child = "admission_record_diagnosis"
    if child_status == "empty_unconfirmed":
        tables[child] = []
    output = dict(_018_output("not_applicable"), chief_signal_kind="nonspecific_symptom_or_sign",
                  chief_complaint_signals=["乏力"], symptom_relation="nonspecific",
                  disease_direction_relation="nonspecific")
    ctx, raw, result = await _run_frozen(
        ADMISSION_RULE, _frozen(monkeypatch, ADMISSION_RULE, tables, statuses={child: child_status}),
        _Model(output), expected_model_calls=1,
    )
    assert result.final_state.value == "non_compliant"
    (ref, _), = ctx.materials.document_rows("admission_record", snapshot=ctx.snapshot)
    assert raw.positive_document_refs == raw.fact_refs == (ref,)


@pytest.mark.parametrize("rule,source", [
    (DIFFERENTIAL_RULE, "first_course_record"),
    (ADMISSION_RULE, "admission_record"),
])
@pytest.mark.parametrize("extra,reason", [
    ({"document_status": "作废"}, "required_field_missing"),
    ({"record_content": COURSE_BODY + "[截断]"}, "source_truncated"),
])
async def test_unusable_document_cannot_generate_clinical_finding(monkeypatch, rule, source, extra, reason):
    tables = {source: [dict({"document_id": "D1", "record_content": COURSE_BODY}, **extra)], "diagnosis": []}
    _, raw, result = await _run_frozen(
        rule, _frozen(monkeypatch, rule, tables, statuses={source + "_diagnosis": "table_missing"}),
        _Model({}), expected_model_calls=0,
    )
    assert (result.final_state.value, result.reason_code) == ("data_gap", reason)
    assert not raw.positive_document_refs


async def test_differential_cannot_drop_last_alternative(monkeypatch):
    body = "初步诊断：合成诊断甲\n鉴别诊断：" + "甲乙丙" * 1700 + "最后一个需排查的诊断。"
    tables = {"first_course_record": [{"document_id": "F1", "record_content": body}], "diagnosis": []}
    _, _, result = await _run_frozen(
        DIFFERENTIAL_RULE, _frozen(monkeypatch, DIFFERENTIAL_RULE, tables,
                                   statuses={"first_course_record_diagnosis": "table_missing"}),
        _Model({}), expected_model_calls=0,
    )
    assert (result.final_state.value, result.reason_code) == ("data_gap", "source_truncated")
