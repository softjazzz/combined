"""出院五规则的合成取材、执行、归约及结果信封验证。"""

import pytest

from app.services import case_material_snapshot
from app.services.luxian_0609.evidence_snapshot_provider import build_luxian_0609_evidence_read_session
from app.services.luxian_0609.native_extended_document_execution import execute_luxian_0609_native_extended_document_rules
from app.services.material_review import material_review
from luxian_0609_course_body_test_facts import FrozenCourseBodyClient
from test_luxian_0609_062_prescription_consistency import _medication, _prescription_rows
from test_luxian_0609_068_role_evidence import _Client, _item
from test_luxian_0609_discharge_course_content import Client, TEXT, SURGERY, payload
from test_lx0609_affirmative_applicability_remediation import _auto_material_state, _make_row_reader, _project_pipeline

pytestmark = pytest.mark.asyncio
DISCHARGE = {"document_id": "D", "discharge_datetime": "2026-06-03 10:00:00", "record_content": TEXT}
NO_EVOLUTION = "入院后予头孢曲松抗感染治疗。住院期间监测生命体征。出院时体温正常。"
APPROVAL = "主任医师指示：患者病情稳定，批准办理出院。"
COURSE = {"document_id": "C", "record_time": "2026-06-03 08:00:00", "record_content": APPROVAL}


async def evaluate(code, rows, client=None, *, unavailable=(), truncated=(), automatic=True):
    rule_id = f"LX0609-08-{code}"
    state = _auto_material_state(rows, status_overrides={k: "table_missing" for k in unavailable})
    if not automatic:
        state.pop("automatic_material", None)
    with material_review(), case_material_snapshot.activate(state):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,), institute_id="I", patient_id="P", visit_id="V",
            source_schema="cdm", created_at="2026-06-05T10:00:00+08:00", evaluation_as_of_date="2026-06-05",
            row_reader=_make_row_reader(rows, truncated_sources=truncated, unavailable_sources=unavailable),
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(rule_id,), decision_rule_ids=(rule_id,), evidence_snapshot=session.snapshot,
            evidence_materials=session.materials, llm_client=client,
        )
        reduced, canonical, envelope, _ = _project_pipeline(
            rule_id=rule_id, decisions=execution.decisions, display_facts=execution.customer_display_facts, session=session,
        )
    assert canonical["status"] == envelope["status"] == reduced.final_state.value
    return canonical, execution.decisions[0]


@pytest.mark.parametrize("time,status", [
    ("2026-06-04 10:00:00", "compliant"),
    ("2026-06-04 10:00:01", "non_compliant"),
    (None, "data_gap"),
])
async def test_discharge_anchor_without_registration(time, status):
    final, _ = await evaluate("01-01", {"discharge_record": [{**DISCHARGE, "record_time": time}]})
    assert final["status"] == status


@pytest.mark.parametrize("override", [
    {"document_status": "作废"}, {"content_truncated": True}, {"document_id": ""},
])
async def test_invalid_document_cannot_prove_omission(override):
    client = Client(payload(missing="evolution"))
    final, _ = await evaluate("01-05", {"discharge_record": [{**DISCHARGE, **override}]}, client)
    assert final["status"] == "data_gap"
    assert not client.calls


@pytest.mark.parametrize("event_state,missing,expected", [
    ("present", None, "compliant"),
    ("missing", None, "data_gap"),
    ("missing", "evolution", "non_compliant"),
])
async def test_discharge_own_fact_is_independent_of_unverified_surgery(event_state, missing, expected):
    text = NO_EVOLUTION if missing else TEXT
    if event_state == "present":
        text = TEXT + "住院期间行腹腔镜胆囊切除术。"
    rows = {
        "discharge_record": [{**DISCHARGE, "record_content": text}],
        "surgery_record": [{"document_id": "S", "surgery_name": SURGERY}],
    }
    client = Client(payload(surgery=True, missing=missing, event_state=event_state))
    final, decision = await evaluate("01-05", rows, client)
    assert final["status"] == expected
    assert len(client.calls) == 2
    if missing:
        assert len(decision.positive_document_refs) == 1
        assert "病情演变" in final["findings"]
        assert "未提及住院期间的实际手术" not in final["findings"]
        assert final["customer_display_facts"]["review"]["unresolved_events"]


@pytest.mark.parametrize("source, missing, expected", [
    ("surgery_record", None, "data_gap"),
    ("surgery_record", "evolution", "non_compliant"),
    # 诊断子表不产生独立的手术事件，缺子表不影响出院记录本身三项内容核对。
    ("discharge_record_diagnosis", None, "compliant"),
    ("discharge_record_diagnosis", "evolution", "non_compliant"),
])
async def test_unavailable_event_source_does_not_suppress_discharge_review(missing, expected, source):
    client = Client(payload(missing=missing))
    rows = {"discharge_record": [{**DISCHARGE, "record_content": NO_EVOLUTION if missing else TEXT}]}
    final, _ = await evaluate("01-05", rows, client, unavailable=(source,))
    assert final["status"] == expected
    assert len(client.calls) == 1


@pytest.mark.parametrize("extra,expected", [(False, "compliant"), (True, "non_compliant")])
async def test_prescription_comparison_uses_actual_rows(extra, expected):
    rows = {
        "discharge_record": [{**DISCHARGE, "discharge_medications": [_medication("合成甲")]}],
        **_prescription_rows(*(["合成甲", "合成乙"] if extra else ["合成甲"])),
    }
    final, decision = await evaluate("01-02", rows)
    assert final["status"] == expected
    if extra:
        assert final["customer_display_facts"]["missing_drug_names"] == ["合成乙"]
        assert len(decision.positive_document_refs) >= 3


@pytest.mark.parametrize("case", ["senior", "duplicate", "daily_unavailable"])
@pytest.mark.parametrize("code", ["02-01", "02-02"])
async def test_senior_is_evidence_without_daily_and_same_copy_is_not_counted_twice(code, case):
    rows = {"discharge_record": [DISCHARGE], "senior_course_record": [COURSE]}
    if case == "duplicate":
        rows["daily_course_record"] = [dict(COURSE)]
    client = (FrozenCourseBodyClient({APPROVAL: ("present", "患者病情稳定")}) if code == "02-01"
              else _Client(_item("doc_01", opinion="approved", quote=APPROVAL)))
    final, decision = await evaluate(
        code, rows, client, unavailable=("daily_course_record",) if case == "daily_unavailable" else (),
    )
    assert final["status"] == "compliant"
    assert len(client.calls) == len(decision.fact_refs) == 1


async def test_later_denial_does_not_turn_into_approval():
    denied = "主任医师明确不同意今日出院。"
    rows = {"discharge_record": [DISCHARGE], "senior_course_record": [
        COURSE, {"document_id": "C2", "record_time": "2026-06-03 09:00:00", "record_content": denied},
    ]}
    client = _Client(_item("doc_01", opinion="approved", quote=APPROVAL),
                     _item("doc_02", opinion="denied", quote=denied))
    final, _ = await evaluate("02-02", rows, client)
    assert final["status"] == "data_gap"
    assert final["reason_code"] == "association_failed"


@pytest.mark.parametrize("override", [
    {"prescription_item_id": ""}, {"prescription_item_id": "item-1"}, {"document_status": "作废"},
])
async def test_unproven_prescription_item_cannot_accuse_omission(override):
    rows = {
        "discharge_record": [{**DISCHARGE, "discharge_medications": [_medication("合成甲")]}],
        **_prescription_rows("合成甲", "合成乙"),
    }
    rows["inpat_prescription_item"][1].update(override)
    final, _ = await evaluate("01-02", rows)
    assert final["status"] == "data_gap"


@pytest.mark.parametrize("opinion,expected", [("automatic_discharge", "compliant"), ("denied", "data_gap")])
async def test_automatic_discharge_uses_verified_passage_instead_of_keyword(opinion, expected):
    """R4.1（P0-1 对齐）：自动出院须经正式 LLM 提供完整三项 automatic_discharge_evidence 方可合规。"""
    text = "患者申请自动出院，已反复劝阻告知风险，已请示上级医师，已签署自动出院书并办理出院。"
    if opinion == "denied":
        text += "以上为历史情况，今日上级医师明确不同意出院。"
    quote = text.split("。")[0 if opinion == "automatic_discharge" else 1] + "。"
    item = _item("doc_01", opinion=opinion, quote=quote)
    if opinion == "automatic_discharge":
        item["discharge_context"] = "automatic"
        item["automatic_discharge_evidence"] = {
            "senior_consulted": "已请示上级医师",
            "risk_informed_or_dissuaded": "已反复劝阻告知风险",
            "form_signed": "已签署自动出院书",
        }
    client = _Client(item)
    final, _ = await evaluate("02-02", {
        "discharge_record": [DISCHARGE], "daily_course_record": [{**COURSE, "record_content": text}],
    }, client)
    assert final["status"] == expected
    assert client.calls
    if expected == "compliant":
        assert final["customer_display_facts"]["approval_path"] == opinion


@pytest.mark.parametrize("code", ["01-01", "01-02", "01-05", "02-01", "02-02"])
@pytest.mark.parametrize("automatic", [True, False])
async def test_admission_alone_does_not_prove_discharge_or_its_absence(code, automatic):
    final, _ = await evaluate(code, {
        "inpat_registration": [{"admission_datetime": "2026-06-01 10:00:00"}],
    }, automatic=automatic)
    assert (final["status"], final["reason_code"]) == ("data_gap", "source_empty")


@pytest.mark.parametrize("reason", ["model_timeout", "model_invalid_output", "model_output_truncated"])
async def test_discharge_unusable_model_response_is_technical(reason):
    class InvalidClient:
        async def generate(self, prompt, **kwargs):
            if reason == "model_timeout":
                raise TimeoutError()
            if reason == "model_output_truncated":
                return {"choices": [{"finish_reason": "length"}]}
            return {"content": "invalid"}

    final, _ = await evaluate("01-05", {"discharge_record": [DISCHARGE]}, InvalidClient())
    assert (final["status"], final["reason_code"]) == ("technical_error", reason)


LATE = "2026-06-04 17:00:00"
TIMELY = "2026-06-03 17:00:00"


@pytest.mark.parametrize("override,expected_status,expected", [
    # 方案 B（MEDQC-611 确认口径）：08-01-01 出院记录完成时限无修订覆写风险时对称采信 submit_datetime/submit_time。
    ({"record_time": None, "submit_datetime": LATE}, "non_compliant", "threshold_exceeded"),
    ({"record_time": None, "submit_time": TIMELY}, "compliant", "requirement_within_threshold"),
    ({"record_datetime": TIMELY}, "data_gap", "authoritative_time_conflict"),
    ({"record_datetime": "2026-06-03"}, "data_gap", "authoritative_time_missing"),
    ({"document_id": ""}, "data_gap", "association_failed"),
    ({"record_content": ""}, "data_gap", "required_field_missing"),
    ({"record_content": "请输入病历内容"}, "data_gap", "required_field_missing"),
    ({"document_status": "作废"}, "data_gap", "association_failed"),
    ({"content_truncated": True}, "data_gap", "source_truncated"),
])
async def test_discharge_timeliness_requires_actual_document_and_unambiguous_time(override, expected_status, expected):
    row = {**DISCHARGE, "record_time": LATE, **override}
    final, decision = await evaluate("01-01", {"discharge_record": [row]})
    assert (final["status"], final["reason_code"]) == (expected_status, expected)
    assert decision.reason_code == expected


@pytest.mark.parametrize("record_time,status", [(TIMELY, "compliant"), (LATE, "non_compliant")])
async def test_explicit_document_time_wins_over_later_submission(record_time, status):
    row = {**DISCHARGE, "record_datetime": record_time, "submit_datetime": LATE}
    final, _ = await evaluate("01-01", {"discharge_record": [row]})
    assert final["status"] == status
    assert final["customer_display_facts"]["record_time"] == record_time


async def test_conflicting_versions_of_same_discharge_document():
    rows = [{**DISCHARGE, "record_time": t} for t in (TIMELY, LATE)]
    final, _ = await evaluate("01-01", {"discharge_record": rows})
    assert (final["status"], final["reason_code"]) == ("data_gap", "association_failed")


@pytest.mark.parametrize("code", ["02-01", "02-02"])
@pytest.mark.parametrize("source", ["daily_course_record", "senior_course_record"])
@pytest.mark.parametrize("conflict", ["time", "body", "independent", "identical"])
async def test_predischarge_course_identity_before_date_filter(code, source, conflict):
    variant = dict(COURSE)
    if conflict in {"time", "independent"}:
        variant["record_time"] = "2026-06-01 23:59:59"
    if conflict == "body":
        variant["record_content"] = "主任医师不同意出院。"
    records = [COURSE, variant]
    if conflict == "independent":
        records.append({**COURSE, "document_id": "C-independent"})
    rows = {"discharge_record": [DISCHARGE], source: records}
    client = (FrozenCourseBodyClient({APPROVAL: ("present", "患者病情稳定")}) if code == "02-01"
              else _Client(_item("doc_01", opinion="approved", quote=APPROVAL)))
    final, _ = await evaluate(code, rows, client)
    if conflict in {"time", "body"}:
        assert (final["status"], final["reason_code"]) == ("data_gap", "association_failed")
        assert not client.calls
    else:
        assert final["status"] == "compliant"
        assert len(client.calls) == 1
