"""合成快照验证单篇主诉、鉴别诊断、首程和入院时间的证据边界。"""

import pytest

from app.services.material_review import material_review

from test_luxian_0609_course_frozen_sections import (
    ADMISSION_RULE, COURSE_BODY, DIFFERENTIAL_RULE, _018_output, _frozen, _Model, _run_frozen,
)
from test_qc_poc_material_to_verdict import ADM, FIRST, at, exercise

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def current_review():
    with material_review():
        yield


@pytest.mark.parametrize("rule,source,label,time", [
    (ADM, "admission_record", "入院记录", at(1, 2)),
    (FIRST, "first_course_record", "首次病程记录", at(9)),
])
async def test_late_submission_only_explains_missing_time(rule, source, label, time):
    """方案 B（MEDQC-611 确认口径）：
    - 有效首次 submit_datetime 且无修订覆写/撤回重提风险时，对称判超时 non_compliant (threshold_exceeded)；
    - 存在修订覆写/撤回重提标记（如 is_revised=True）时，严格保留 data_gap (document_completion_time_missing)。
    """
    base_doc = {
        "document_id": "S1",
        "document_title": label,
        "submit_datetime": time,
        "chief_complaint": "腹痛3天",
        "record_content": "已完成病史采集、体格检查、诊断分析和治疗计划。",
    }
    rows = {
        "inpat_registration": [{"admission_datetime": at(0)}],
        source: [base_doc],
    }
    result = (await exercise((rule,), rows))[rule]
    assert (result["status"], result["reason_code"]) == ("non_compliant", "threshold_exceeded")

    revised_rows = {
        "inpat_registration": [{"admission_datetime": at(0)}],
        source: [{**base_doc, "is_revised": True}],
    }
    revised_result = (await exercise((rule,), revised_rows))[rule]
    assert (revised_result["status"], revised_result["reason_code"]) == (
        "data_gap",
        "document_completion_time_missing",
    )
    assert revised_result["missing_fields"] == [f"{label}实际书写时间（仅有提交时间）"]
    assert f"{label}只有提交时间" in revised_result["findings"]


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


async def test_round_documents_retained_when_stable_period_is_unclear():
    from test_lx0609_affirmative_applicability_remediation import (
        CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY, _run_rule_under_cdm_auto,
    )

    async def run(rounds):
        return await _run_rule_under_cdm_auto(
            rule_id="LX0609-02-01-03", rows_by_source={
                "inpat_registration": [{"admission_datetime": at(1)}],
                CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
                "senior_course_record": rounds,
            },
            horizon_rows=({"basis": "discharge_date", "horizon_date": "2026-06-05",
                           "horizon_datetime": at(4, 5)},),
        )
    empty, *_ = await run([])
    raw, reduced, result, envelope, _ = await run([
        {"document_id": f"S{day}", "document_title": "主任医师查房记录",
         "record_time": at(2, day), "record_content": "主任医师查房，患者腹痛缓解，继续观察。"}
        for day in (1, 2, 3, 4)
    ])
    assert len(raw.fact_refs) == len(empty.fact_refs) + 4
    assert reduced.final_state.value == envelope["status"] == "data_gap"
    assert result["reason_code"] == "applicability_source_gap"
    assert "无法确认病情稳定期间" in result["findings"]
    assert result["missing_fields"] == ["病情分级及对应时段"]


@pytest.mark.parametrize("with_scopes", [True, False])
async def test_existing_pair_needs_no_coverage_metadata(monkeypatch, with_scopes):
    from test_luxian_0609_course_frozen_sections import COPY_RULE, HISTORY, material, session

    tables = {
        "admission_record": [{"document_id": "A1", "record_content": f"现病史：{HISTORY}"}],
        "first_course_record": [{"document_id": "F1", "record_content": f"病例特点：{HISTORY}"}],
    }
    state, snapshot_hash, count, db = _frozen(monkeypatch, COPY_RULE, tables)
    if not with_scopes:
        state.pop("automatic_material")
        with material.activate(state):
            snapshot_hash = session(COPY_RULE).snapshot.snapshot_hash
    context, raw, result = await _run_frozen(COPY_RULE, (state, snapshot_hash, count, db))
    assert result.final_state.value == "non_compliant"
    assert set(raw.positive_document_refs) == set(context.snapshot.document_refs)


@pytest.mark.parametrize("course_ref,expected", [
    ("C02", "compliant"), ("C03", "data_gap"), ("", "data_gap"),
])
async def test_change_without_timely_note_is_pending_before_binding_and_after_readback(course_ref, expected):
    from app.services.luxian_0609.canonical_result_finalizer import finalize_luxian_0609_reduced_customer_result
    from test_luxian_0609_death_record_timeliness import saved_roundtrip
    from test_luxian_0609_native_course_quality_execution import _run_typed_009, _severity_session
    from test_luxian_0609_stable_critical_timeliness import CRITICAL, note, order

    notes = [note(f"2026-01-0{day} 09:00:00", f"N{day}") for day in (1, 2, 3)]
    if course_ref:
        notes[int(course_ref[-1]) - 1]["record_content"] = "今日查房，胸片提示病情进展。"
    session = _severity_session(
        rows=[order("2026-01-01 08:00:00", "2026-01-03 11:00:00")],
        senior_rows=notes, evaluation_as_of_date="2026-01-04",
        external_rows={"exam_item_report": [{
            "exam_id": "XR1", "report_time": "2026-01-01 10:00:00", "exam_result": "胸片较前进展。",
        }]},
    )
    client = _Model({"events": [{
        "event_ref": "E01", "change_category": "exam_lab", "is_explicit_change": True,
        "corresponding_course_ref": course_ref,
    }]})
    execution, (reduced,) = await _run_typed_009(session, client)
    assert execution.llm_call_count == client.calls == 1
    raw, = execution.decisions
    assert raw.reason_code == reduced.reason_code
    assert not reduced.guard_origin_reason_code
    result = finalize_luxian_0609_reduced_customer_result(
        decision=reduced, raw_customer_display_facts=dict(execution.customer_display_facts)[CRITICAL],
        evidence_snapshot=session.snapshot, evidence_materials=session.materials,
    )
    saved = saved_roundtrip(result)
    assert result["status"] == saved["status"] == expected
    if expected == "data_gap":
        assert raw.evidence_state.value == "data_gap"
        assert raw.reason_code == "positive_assertion_not_explicit"
        assert saved["customer_display_facts"]["failure_kind"] == "critical_change_course_pending"
        assert "2026-01-02 10:00:00" in result["findings"]
        assert ("2026-01-03 09:00:00" in result["findings"]) is bool(course_ref)
        assert result["findings"] == result["customer_message"]


@pytest.mark.parametrize("rule,severity,label", [
    ("LX0609-02-01-04", "serious", "病重期间每两天"),
    ("LX0609-02-01-05", "critical", "病危期间每日"),
])
async def test_interval_shortage_is_not_a_clinical_defect(rule, severity, label):
    from test_luxian_0609_stable_critical_timeliness import final, note, order

    result = await final(rule, [note("2026-01-02 09:00:00")],
                         [dict(order("2026-01-02 08:00:00"), severity=severity)])
    assert (result["status"], result["reason_code"]) == ("data_gap", "positive_assertion_not_explicit")
    assert label in result["customer_message"]
    assert "同步" not in result["findings"]


async def test_only_late_senior_round_is_pending_from_rule_entry():
    from test_lx0609_affirmative_applicability_remediation import _run_rule_under_cdm_auto

    raw, reduced, result, envelope, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02", rows_by_source={
            "inpat_registration": [{"admission_datetime": at(1)}],
            "senior_course_record": [{"document_id": "SR", "document_title": "主任医师查房记录",
                                       "record_time": at(2, 4), "record_content": "主任医师查房，患者腹痛缓解。"}],
        },
        horizon_rows=({"basis": "discharge_date", "horizon_date": "2026-06-05",
                       "horizon_datetime": at(4, 5)},),
    )
    assert raw.reason_code == reduced.reason_code == "positive_assertion_not_explicit"
    assert envelope["status"] == "data_gap"
    assert "72小时" in result["customer_message"]
    assert "同步" not in result["findings"]


@pytest.mark.parametrize("rule,source,label,late", [
    (ADM, "admission_record", "入院记录", at(1, 2)),
    (FIRST, "first_course_record", "首次病程记录", at(9)),
])
@pytest.mark.parametrize("late_first", [True, False])
async def test_expanded_schema_conflicting_clocks_do_not_decide(rule, source, label, late, late_first):
    """扩展结构具有两列记录时间，交换顺序不会把冲突判成合规或违规。"""
    a, b = (late, at(1)) if late_first else (at(1), late)
    document = {
        "document_id": "D1", "document_title": label, "record_time": a, "record_datetime": b,
        "chief_complaint": "腹痛3天", "record_content": "已完成病史采集、体格检查、诊断分析和治疗计划。",
    }
    rows = {"inpat_registration": [{"admission_datetime": at(0)}], source: [document]}
    result = (await exercise((rule,), rows))[rule]
    assert (result["status"], result["reason_code"]) == ("data_gap", "authoritative_time_conflict")
    rows[source].append(dict(document, document_id="D2", record_time=at(1), record_datetime=at(1)))
    assert (await exercise((rule,), rows))[rule]["status"] == "compliant"
