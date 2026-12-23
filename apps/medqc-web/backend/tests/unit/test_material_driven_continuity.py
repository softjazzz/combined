"""冻结材料实证与未见事实的边界，全部使用合成行。"""
from datetime import datetime, timedelta

import pytest

from app.services import case_material_snapshot
from app.services.material_review import material_review
from app.services.automatic_material_scope import describe_source
from app.services.luxian_0609 import native_consultation_episode_execution as episode
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document.physician_handoff import evaluate_physician_handoff
from app.services.luxian_0609.positive_evidence_admission import document_validity_issue
from app.services.luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY,
    SourceEvidenceQueryError,
    SourceEvidenceUnavailable,
)
from luxian_0609_invasive_procedure_test_client import FrozenInvasiveProcedureClient
from test_luxian_0609_native_basic_timeliness import _typed_basic_session, _finalize_with_automatic_scope
from test_luxian_0609_native_extended_document_execution import _075_ORDER, _evaluate
from test_luxian_0609_stage_summary_timeliness import START, document, final_result
from test_luxian_0609_transfer_timeliness_closure import RULE, PRESENCE, order, record, run


@pytest.mark.parametrize("key", ["result_status", "documentstatus", "labtest_result_status"])
def test_withdrawn_material_never_supports_positive_fact(key):
    assert document_validity_issue({key: "已撤回"}) == "invalid_status"


@pytest.mark.parametrize(("override", "expected"), [
    ({}, "non_compliant"),
    ({"document_status": "已作废"}, "data_gap"),
    ({"content_truncated": True}, "data_gap"),
])
def test_rescue_record_supplies_its_own_clocks_without_a_second_order(override, expected):
    rule = "LX0609-09-01-01"
    rows = {
        "rescue_record": [{
            "document_id": "R1", "record_content": "抢救结束时间：2026-07-15 09:00:00。",
            "record_time": "2026-07-15 15:00:01", **override,
        }],
        CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY: [],
    }
    session = _typed_basic_session(rows, selected_rule_ids=(rule,))
    with material_review():
        execution, _, result = _finalize_with_automatic_scope(session, rows, rule)
    assert result["status"] == expected
    if expected == "non_compliant":
        assert {obs.source_key for obs in session.snapshot.observations
                if obs.snapshot_ref.removeprefix("sha256:") in execution.decisions[0].fact_refs} == {"rescue_record"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "status", "reason"), [
    ("unavailable", "data_gap", "source_unavailable"),
    ("error", "technical_error", "source_query_error"),
    ("truncated", "data_gap", "source_truncated"),
    ("void", "data_gap", "required_field_missing"),
])
async def test_consultation_read_failure_does_not_construct_defect_counts(case, status, reason):
    rule = "LX0609-03-01-05"

    def read(**kwargs):
        if case == "unavailable":
            raise SourceEvidenceUnavailable()
        if case == "error":
            raise SourceEvidenceQueryError()
        return SnapshotSourceRows.create(
            source_key=kwargs["source_key"], truncated=case == "truncated", limit_rows=1,
            rows=[{"document_id": "C", "document_status": "撤回", "record_content": "合成会诊意见"}],
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(rule,), institute_id="I", patient_id="P", visit_id="V", source_schema=None,
        created_at="2026-07-20T17:00:00+08:00", row_reader=read,
    )
    execution = await episode.execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=(rule,), decision_rule_ids=(rule,), institute_id="I", patient_id="P", visit_id="V",
        source_schema=None, llm_client=None, evidence_materials=session.materials, evidence_snapshot=session.snapshot,
    )
    reduced, = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions, expected_rule_ids=(rule,), snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    assert execution.llm_call_count == 0
    assert not execution.customer_display_facts
    assert (reduced.final_state.value, reduced.reason_code) == (status, reason)


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", [RULE, PRESENCE])
@pytest.mark.parametrize("bad", [{"document_status": "已撤销"}, {"content_truncated": True}])
async def test_transfer_invalid_records_do_not_confirm_transfer(rule, bad):
    result, _, _ = await run([order()], [record(identifier="I", **bad)], [record(identifier="O")], rule=rule)
    assert result["status"] == "data_gap"


def test_physician_signature_error_takes_priority_over_undefined_scope():
    # MEDQC-611 U1 确认口径：彻底废除凭日常病程签名差异推断经治医师变更；
    # 权威变更源为空且非观察态覆盖未证时返回 not_applicable / trigger_absent_complete。
    result = evaluate_physician_handoff(
        physician_change_rows=[], physician_change_error="", nondrug_order_rows=[], nondrug_order_error="",
        daily_course_rows=[{"record_content": "病情平稳。", "record_time": datetime(2026, 1, 1, 10)}],
        daily_course_error="", handoff_rows=[], handoff_error="", handover_rows=[], handover_error="",
        daily_scope_complete=False,
    )
    assert (result.final_state, result.reason_code) == ("not_applicable", "trigger_absent_complete")


@pytest.mark.asyncio
@pytest.mark.parametrize(("days", "status"), [(4, "not_applicable"), (30, "not_applicable"), (31, "data_gap")])
async def test_review_stage_only_when_the_stay_is_long_enough(days, status):
    with material_review():
        result = await final_result(days=days, unavailable=("summary_record", "handover_record"))
    assert result["status"] == status


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "status"), [
    ({}, "compliant"), ({"document_status": "已作废"}, "data_gap"), ({"content_truncated": True}, "data_gap"),
])
async def test_real_alternative_course_evidence_despite_unavailable_operation_table(monkeypatch, change, status):
    from app.services.luxian_0609 import validated_fact_freeze

    monkeypatch.setattr(validated_fact_freeze, "load_payload", lambda *_a: None)
    monkeypatch.setattr(validated_fact_freeze, "save_payload", lambda *_a: None)
    rows = {
        "inpat_nondrug_order": (_075_ORDER,),
        "senior_course_record": ({"document_id": "S", "record_time": "2026-06-01 15:00:00",
                                "record_content": "今日胃镜下行胃窦息肉圈套切除，创面钛夹夹闭。", **change},),
        "daily_course_record": (),
    }
    client = FrozenInvasiveProcedureClient(
        mapping={"经胃镜特殊治疗(息肉肿物切除)": "内镜下胃息肉切除术"},
        records={"内镜下胃息肉切除术": ("documented", "胃镜下行胃窦息肉圈套切除")},
    )
    sources = {k: describe_source((), v) for k, v in rows.items()}
    sources["surgery_record"] = describe_source((), (), status="table_missing")
    with case_material_snapshot.activate({"automatic_material": {"protocol": "cdm-auto-v1", "sources": sources}}):
        _, decision = await _evaluate(
            "LX0609-10-03-01", rows, llm_client=client, unavailable_sources={"surgery_record"},
        )
    assert decision.final_state.value == status


@pytest.mark.parametrize(("kind", "expected"), [
    ("malformed", "technical_error"), ("timeout", "technical_error"),
    ("uncertain", "data_gap"), ("valid", "compliant"),
])
def test_rescue_distinguishes_protocol_failure_from_uncertain_facts(kind, expected):
    from test_luxian_0609_rescue_record_completeness import FakeLLM, _execute, _response, _row, _session, _state

    session = _session([_row()])
    payload = _response(session, occurred_by_id={"R1": ("unknown", "")} if kind == "uncertain" else {})
    client = FakeLLM({} if kind == "malformed" else payload, failure=kind == "timeout")
    with material_review():
        result = _execute(session, client)
    assert _state(result) == expected
    assert result.llm_call_count == 1
    if expected == "technical_error":
        assert not result.customer_display_facts


@pytest.mark.asyncio
@pytest.mark.parametrize(("substitute", "expected"), [(True, "compliant"), (False, "data_gap")])
async def test_stage_summary_positive_alternative_when_primary_absent(substitute, expected):
    sources = {
        "inpat_registration": [{"admission_datetime": START}],
        "inpat_registration.discharge_horizon": [{"discharge_datetime": START + timedelta(days=40)}],
        "transfer_in_record": [document(20, document_title="转入记录")] if substitute else [],
    }
    with material_review():
        result = await final_result(sources, unavailable=("summary_record",))
    assert result["status"] == expected


@pytest.mark.parametrize(("paired", "expected"), [(True, "compliant"), (False, "data_gap")])
def test_handoff_positive_records_without_daily_coverage(paired, expected):
    from test_luxian_0609_physician_handoff import _daily

    # MEDQC-611 U1：显性接管变更事件触发后，即使日常病程覆盖未证，配对完整的交/接班文书仍可判合规。
    result = evaluate_physician_handoff(
        physician_change_rows=[],
        physician_change_error="source_unavailable",
        nondrug_order_rows=[], nondrug_order_error="source_unavailable",
        daily_course_rows=[_daily(str(i), f"2026-08-{20 + i} 08:00:00", name)
                           for i, name in enumerate(("张甲", "张甲", "李乙", "李乙"))],
        daily_course_error="", daily_scope_complete=False,
        llm_takeover_events=[{"change_datetime": "2026-08-22 08:00:00", "old_physician_name": "张甲", "new_physician_name": "李乙"}],
        handoff_rows=[{"document_id": "A", "handoff_doctor": "张甲", "record_time": "2026-08-22 07:30:00"}],
        handoff_error="", handover_error="",
        handover_rows=[{"document_id": "B", "handover_doctor": "李乙",
                        "record_time": "2026-08-22 10:00:00"}] if paired else [],
    )
    assert result.final_state == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("clock", "expected"), [
    # 方案 B / MEDQC-611：10-02-01 已有实际转入记录且明确超 24h 时直接判 non_compliant；缺记录仍保 data_gap。
    (None, "data_gap"), ("2026-06-02 08:00:00", "compliant"), ("2026-06-02 08:00:01", "non_compliant"),
])
async def test_transfer_does_not_upgrade_late_or_missing_record_to_defect(clock, expected):
    with material_review():
        result, _, execution = await run(
            [order()], [record(clock, identifier="I")] if clock else [], [record(identifier="O")],
        )
    assert result["status"] == expected
    assert execution.decisions[0].reason_code == result["reason_code"]


@pytest.mark.asyncio
async def test_stage_summary_absent_from_observed_material_is_a_gap():
    with material_review():
        result = await final_result({
            "inpat_registration": [{"admission_datetime": START}],
            "inpat_registration.discharge_horizon": [{"discharge_datetime": START + timedelta(days=31)}],
        })
    assert result["status"] == "data_gap"
    assert result["reason_code"] == "candidate_scope_incomplete"


@pytest.mark.parametrize("block_call", [1, 2])
def test_rescue_privacy_rejection_keeps_reason_on_initial_or_disambiguation_call(block_call):
    from app.services.luxian_0609.llm_prompt_privacy import PatientPrivacyViolation
    from test_luxian_0609_rescue_record_completeness import (
        SNIPPETS, FakeLLM, _execute, _response, _row, _session, _state,
    )

    row = _row()
    row["record_content"] += "\n" + SNIPPETS["rescue_measures"]
    session = _session([row])
    payload = _response(session)
    payload["documents"][0]["fields"]["rescue_measures"].update(start=1, end=8)

    class BlockedClient(FakeLLM):
        async def generate(self, prompt, **kwargs):
            if len(self.calls) + 1 == block_call:
                raise PatientPrivacyViolation("synthetic refusal")
            return await super().generate(prompt, **kwargs)

    with material_review():
        result = _execute(session, BlockedClient(payload))
    assert _state(result) == "technical_error"
    assert result.decisions[0].reason_code == "privacy_guard_blocked"
    assert result.llm_call_count == block_call
    assert not result.customer_display_facts


@pytest.mark.parametrize(("times", "expected", "reason"), [
    ({"submit_datetime": "2026-07-15 15:30:00"}, "data_gap", "document_completion_time_missing"),
    ({"record_time": "2026-07-15 15:30:00", "record_datetime": "2026-07-15 10:00:00"},
     "data_gap", "authoritative_time_conflict"),
    ({"record_time": "2026-07-15 10:00:00", "record_datetime": "2026-07-15 15:30:00"},
     "data_gap", "authoritative_time_conflict"),
    ({"record_datetime": "2026-07-15 15:00:01"}, "non_compliant", "threshold_exceeded"),
    ({"record_time": "2026-07-15 15:00:00", "record_datetime": "2026-07-15T07:00:00Z"},
     "compliant", "requirement_within_threshold"),
])
def test_rescue_clock_requires_consistent_record_times(times, expected, reason):
    rule = "LX0609-09-01-01"
    rows = {
        "rescue_record": [{"document_id": "R1", "record_content": "抢救结束时间：2026-07-15 09:00:00。", **times}],
        CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY: [],
    }
    session = _typed_basic_session(rows, selected_rule_ids=(rule,))
    with material_review():
        _, _, result = _finalize_with_automatic_scope(session, rows, rule)
    assert (result["status"], result["reason_code"]) == (expected, reason)


@pytest.mark.asyncio
@pytest.mark.parametrize(("registration", "admission"), [
    ([], [{"document_id": "A", "admission_datetime": START, "document_status": "已作废"}]),
    ([{"admission_datetime": START, "status": "作废"}], []),
    ([{"admission_datetime": START}], [{"document_id": "A", "admission_datetime": START - timedelta(days=50)}]),
])
async def test_stage_summary_requires_valid_consistent_admission_anchors(registration, admission):
    with material_review():
        result = await final_result({
            "inpat_registration": registration,
            "admission_record": admission,
            "inpat_registration.discharge_horizon": [{"discharge_datetime": START + timedelta(days=3)}],
        }, unavailable=("summary_record", "handover_record"))
    assert result["status"] == "data_gap"
