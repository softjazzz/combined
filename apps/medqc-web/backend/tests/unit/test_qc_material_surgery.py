"""手术相关四条正式规则，按合成材料走生产执行器、绑定及保存信封。"""
from __future__ import annotations

import pytest

from app.services import case_material_snapshot
from app.services.automatic_material_scope import describe_source
from app.services.material_review import material_review
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_snapshot_provider import build_luxian_0609_evidence_read_session
from app.services.luxian_0609.native_extended_document_execution import execute_luxian_0609_native_extended_document_rules
from app.services.luxian_0609.native_surgery_document_execution import execute_luxian_0609_native_surgery_document_rules
from app.services.luxian_0609.native_surgery_gate_execution import execute_luxian_0609_native_surgery_gate_rules
from app.services.luxian_0609.source_evidence_reader import (
    SnapshotSourceRows, SourceEvidenceQueryError, SourceEvidenceUnavailable,
)
from app.services.luxian_0609_result_aggregator import CANONICAL_RESULT_DELIVERY_MODE, aggregate_luxian_0609_results
from app.services.qc_workspace.canonical_result_store import envelope_item_from_rule_result

SUMMARY, TIME, ANESTHESIA, POST = RULES = tuple(
    "LX0609-04-" + suffix for suffix in ("01-01", "02-01", "04-03", "05-03")
)
pytestmark = pytest.mark.asyncio


def rows():
    return {
        "surgery_record": [{
            "document_id": "S1", "record_content": "合成正式手术文书。", "surgery_name": "阑尾切除术",
            "surgery_begin_time": "2026-06-01 08:00:00+08:00", "surgery_end_time": "2026-06-01 10:00:00+08:00",
            "record_time": "2026-06-01 11:00:00", "surgeon": "甲医师", "anesthesia_method": "全身麻醉",
        }],
        "presurg_summary": [{"document_id": "P1", "record_time": "2026-06-01 07:00:00", "record_content": "拟行阑尾切除术。"}],
        "anesthesia_record": [{"document_id": "A1", "anesthesia_method": "全身麻醉",
                               "record_content": "合成麻醉记录。", "surgery_begin_time": "2026-06-01 08:00:00+08:00",
                               "surgery_end_time": "2026-06-01 10:00:00+08:00"}],
        "postsurg_firstcourse_record": [{"document_id": "F1", "record_time": "2026-06-01 11:30:00",
                                         "record_content": "合成术后首次病程。"}],
    }


async def evaluate(rule, data, *, protocol=True, errors=(), unavailable=(), truncated=(), saved_text=None):
    scopes = {}

    def read(**kwargs):
        key = kwargs["source_key"]
        if key in errors:
            raise SourceEvidenceQueryError(key)
        if key in unavailable:
            raise SourceEvidenceUnavailable(key)
        records = tuple(data.get(key, ()))
        scope = describe_source((), records)
        if protocol:
            scopes[key] = scope
        return SnapshotSourceRows.create(
            source_key=key, rows=records, truncated=key in truncated, limit_rows=200,
            material_scope=scope if protocol else None,
        )

    ctx = {"automatic_material": {"protocol": "cdm-auto-v1", "sources": scopes}} if protocol else {}
    identity = dict(institute_id="I", patient_id="P", visit_id="V", source_schema="cdm")
    with material_review(), case_material_snapshot.activate(ctx):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule,), **identity, created_at="2026-06-05T12:00:00+08:00",
            evaluation_as_of_date="2026-06-05", evaluation_horizon_policy="frozen_task_date", row_reader=read,
        )
        shared = dict(evidence_snapshot=session.snapshot, evidence_materials=session.materials)
        args = dict(rule_ids=(rule,), decision_rule_ids=(rule,), llm_client=None, **shared)
        if rule == POST:
            output = await execute_luxian_0609_native_extended_document_rules(**args)
        elif rule == TIME:
            output = await execute_luxian_0609_native_surgery_gate_rules(
                **args, **identity, wrapper_rules=(), evidence_payload=None,
            )
        else:
            output = await execute_luxian_0609_native_surgery_document_rules(
                **args, wrapper_rules=(), evidence_payload=None,
            )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=output.decisions, expected_rule_ids=(rule,), snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        result, = aggregate_luxian_0609_results(
            wrapper_rules=[{"rule_id": rule, "rule_code": rule, "name": rule}],
            execution_results=[], reduced_decisions=reduced, delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
            customer_display_facts=output.customer_display_facts, audit_context=shared,
        )
        if result["status"] != "technical_error":
            saved = envelope_item_from_rule_result(result, hmac_key="offline-only")
            assert saved["status"] == result["status"]
            if saved_text:
                assert saved_text in str(saved)
            if rule == TIME and len(data.get("surgery_record", ())) > 1:
                from app.services.luxian_0609.customer_renderer import project_saved_item_for_role
                events = saved["customer_display_facts"]["event_results"]
                assert len(events) == len(data["surgery_record"])
                if result["status"] == "non_compliant":
                    doctor = project_saved_item_for_role(saved, role="doctor")
                    assert "unresolved" not in str(doctor)
                    assert "overdue" in str(doctor)
                    assert "unresolved" in str(project_saved_item_for_role(saved, role="admin"))
        return result["status"], result["reason_code"]


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize("protocol", [True, False])
async def test_documented_surgery(rule, protocol):
    assert (await evaluate(rule, rows(), protocol=protocol))[0] == "compliant"


@pytest.mark.parametrize("rule", RULES)
@pytest.mark.parametrize("protocol", [True, False])
async def test_missing_material_is_not_proof_of_absence(rule, protocol):
    assert (await evaluate(rule, {}, protocol=protocol))[0] == "data_gap"


@pytest.mark.parametrize("rule", RULES)
async def test_void_record_not_proof_of_performance(rule):
    data = rows()
    data["surgery_record"][0]["document_status"] = "作废"
    assert (await evaluate(rule, data))[0] == "data_gap"


@pytest.mark.parametrize("rule", RULES)
async def test_reversed_surgery_interval_is_not_positive_evidence(rule):
    data = rows()
    data["surgery_record"][0]["surgery_end_time"] = "2026-06-01 06:00:00+08:00"
    assert (await evaluate(rule, data))[0] == "data_gap"


@pytest.mark.parametrize("rule,target", [
    (SUMMARY, "presurg_summary"),
    (ANESTHESIA, "anesthesia_record"), (POST, "postsurg_firstcourse_record"),
    (TIME, "surgery_record"),
])
@pytest.mark.parametrize("protocol", [True, False])
async def test_target_absence_does_not_indict_doctor(rule, target, protocol):
    data = rows()
    del data[target]
    assert (await evaluate(rule, data, protocol=protocol))[0] == "data_gap"


@pytest.mark.parametrize("record_time, expected", [
    ("2026-06-02 10:00:00", "compliant"), ("2026-06-02 10:00:01", "non_compliant"),
])
async def test_time_uses_own_end_not_optional_application(record_time, expected):
    data = rows()
    data["surgery_record"][0]["record_time"] = record_time
    assert (await evaluate(
        TIME, data, errors=("surgery_application",),
        saved_text="超过 24 小时要求1秒" if expected == "non_compliant" else None,
    ))[0] == expected


async def test_anesthesia_conflicting_surgery_start():
    data = rows()
    data["anesthesia_record"][0]["surgery_begin_time"] = "2026-06-02 08:00:00+08:00"
    assert (await evaluate(ANESTHESIA, data))[0] == "data_gap"


@pytest.mark.parametrize("rule,source", [
    (SUMMARY, "presurg_summary"), (POST, "postsurg_firstcourse_record"),
    (TIME, "surgery_record"), (ANESTHESIA, "anesthesia_record"),
])
@pytest.mark.parametrize("kind,status", [
    ("errors", "technical_error"), ("truncated", "data_gap"), ("unavailable", "data_gap"),
])
async def test_required_source_outcomes(rule, source, kind, status):
    assert (await evaluate(rule, rows(), **{kind: (source,)}))[0] == status


async def test_order_with_summary_is_not_proof_of_performance():
    data = rows()
    del data["surgery_record"]
    data["inpat_nondrug_order"] = [{
        "order_id": "O1", "order_type": "手术", "order_status": "新开", "order_name": "阑尾切除术",
    }]
    assert (await evaluate(SUMMARY, data))[0] == "compliant"
    assert (await evaluate(POST, data))[0] == "data_gap"


async def test_multiple_procedures_need_separate_first_notes():
    data = rows()
    data["surgery_record"].append({
        **data["surgery_record"][0], "document_id": "S2", "surgery_begin_time": "2026-06-01 15:00:00+08:00",
        "surgery_end_time": "2026-06-01 17:00:00+08:00", "record_time": "2026-06-01 17:30:00",
    })
    assert (await evaluate(POST, data))[0] == "data_gap"
    data["postsurg_firstcourse_record"].append({
        **data["postsurg_firstcourse_record"][0], "document_id": "F2", "record_time": "2026-06-01 18:00:00",
    })
    assert (await evaluate(POST, data))[0] == "compliant"


async def test_independent_late_record_is_not_lost_to_uncertain_time_on_other_procedure():
    data = rows()
    data["surgery_record"][0]["record_time"] = "2026-06-02 11:00:00"
    data["surgery_record"].append({"document_id": "S2", "surgery_name": "合成其他手术"})
    assert (await evaluate(TIME, data))[0] == "non_compliant"


@pytest.mark.parametrize("rule,target", [
    (SUMMARY, "presurg_summary"), (POST, "postsurg_firstcourse_record"), (ANESTHESIA, "anesthesia_record"),
])
@pytest.mark.parametrize("invalid", [
    {"record_content": " "}, {"record_content": "请输入病历内容"},
    {"document_title": "已撤回"}, {"record_content": "合成文书[内容截断]"},
])
async def test_empty_or_invalid_target_note_is_not_positive_evidence(rule, target, invalid):
    data = rows()
    data[target][0].update(invalid)
    assert (await evaluate(rule, data))[0] == "data_gap"


@pytest.mark.parametrize("submitted,expected", [
    # 方案 B（MEDQC-611 确认口径）：04-02-01 手术记录完成时限在无修订覆写/撤回重提风险时，
    # 对称采信有效 submit_datetime（<=24h 合规，>24h 不合规）。
    ("2026-06-01 15:00:00", "compliant"), ("2026-06-02 12:00:00", "non_compliant"),
])
async def test_submission_is_not_first_writing_time(submitted, expected):
    data = rows()
    record = data["surgery_record"][0]
    del record["record_time"]
    record["submit_datetime"] = submitted
    assert (await evaluate(TIME, data))[0] == expected


async def test_independent_delay_and_separate_revocation():
    data = rows()
    data["surgery_record"][0]["record_time"] = "2026-06-02 11:00:00"
    data["surgery_record"].append({"document_id": "S2", "document_status": "已撤回"})
    assert (await evaluate(TIME, data, saved_text="positive_assertion_not_explicit"))[0] == "non_compliant"


async def test_revisions_of_one_document_are_not_independent():
    data = rows()
    first = data["surgery_record"][0]
    data["surgery_record"].append({**first, "record_time": "2026-06-02 11:00:00"})
    assert (await evaluate(TIME, data))[0] == "data_gap"


@pytest.mark.parametrize("rule", RULES)
async def test_cdm_document_fields_do_not_require_legacy_aliases(rule):
    from app.database.models.cdm import AnesthesiaRecord, PostsurgFirstcourseRecord, PresurgSummary, SurgeryRecord

    data = rows()
    for source in ("surgery_record", "postsurg_firstcourse_record", "presurg_summary"):
        record = data[source][0]
        record["submit_datetime"] = record.pop("record_time")
    anesthetic = data["anesthesia_record"][0]
    del anesthetic["anesthesia_method"]
    for key in ("surgery_begin", "surgery_end"):
        anesthetic[key + "_datetime"] = anesthetic.pop(key + "_time")[:19]
    for model in (AnesthesiaRecord, SurgeryRecord, PostsurgFirstcourseRecord, PresurgSummary):
        assert set(data[model.__tablename__][0]) <= set(model.__table__.columns.keys())
    assert (await evaluate(rule, data))[0] == "compliant"


@pytest.mark.parametrize("begin,invalid,expected", [
    ("08:00", False, "compliant"), ("09:00", False, "data_gap"), ("08:00", True, "data_gap"),
])
async def test_only_same_procedure_structured_anesthetic_end_can_supply_missing_time(begin, invalid, expected):
    data = rows()
    del data["surgery_record"][0]["surgery_end_time"]
    data["anesthesia_record"] = [{
        "document_id": "A1", "document_status": "已撤回" if invalid else "Save",
        "surgery_begin_datetime": f"2026-06-01 {begin}:00", "surgery_end_datetime": "2026-06-01 10:00:00",
    }]
    assert (await evaluate(TIME, data))[0] == expected


@pytest.mark.parametrize("rule,target", [
    (SUMMARY, "presurg_summary"), (POST, "postsurg_firstcourse_record"),
    (TIME, "anesthesia_record"), (ANESTHESIA, "anesthesia_record"),
])
async def test_matching_time_does_not_override_explicit_procedure_conflict(rule, target):
    data = rows()
    data["surgery_record"][0]["surgery_id"] = "operation_1"
    data[target][0]["surgery_id"] = "operation_2"
    if rule == TIME:
        del data["surgery_record"][0]["surgery_end_time"]
        data["anesthesia_record"][0].update(
            surgery_begin_datetime="2026-06-01 08:00:00", surgery_end_datetime="2026-06-01 10:00:00",
        )
    assert await evaluate(rule, data) == ("data_gap", "association_failed")


@pytest.mark.parametrize("begin,end,expected", [
    (None, "2026-06-01 10:00:00", "compliant"),
    (None, "2026-06-01 07:00:00", "data_gap"),
    ("2026-06-01 08:00:00", "2026-06-01 07:59:59", "data_gap"),
    ("2026-06-01 08:00:00", "2026-06-02 10:00:00", "data_gap"),
    ("2026-06-01 00:00:00+00:00", "2026-06-01 02:00:00+00:00", "compliant"),
])
async def test_anesthesia_procedure_end_must_not_conflict(begin, end, expected):
    data = rows()
    data["anesthesia_record"] = [{
        "document_id": "A1", "record_content": "全麻平稳，术后安全转出。",
        "surgery_begin_datetime": begin, "surgery_end_datetime": end,
        "anesthesia_end_datetime": "2026-06-01 10:30:00",
    }]
    assert (await evaluate(ANESTHESIA, data))[0] == expected


@pytest.mark.parametrize("signed,expected", [
    ("2026-06-01 10:00:00", "compliant"),
    ("2026-06-01 07:59:59", "data_gap"),
])
async def test_first_postop_course_late_submission_does_not_override_preop_signature(signed, expected):
    data = rows()
    note = data["postsurg_firstcourse_record"][0]
    note["submit_datetime"] = note.pop("record_time")
    note["physician_sign_datetime"] = signed
    assert (await evaluate(POST, data))[0] == expected


@pytest.mark.parametrize("recorded,expected", [
    ("2026-06-01 07:59:59", "compliant"),
    ("2026-06-01 08:00:00", "data_gap"),
    ("2026-06-02 12:00:00", "data_gap"),
])
async def test_single_summary_must_precede_surgery(recorded, expected):
    data = rows()
    note = data["presurg_summary"][0]
    note.pop("record_time")
    note.update(record_datetime=recorded, submit_datetime="2026-06-02 12:30:00")
    assert (await evaluate(SUMMARY, data))[0] == expected
