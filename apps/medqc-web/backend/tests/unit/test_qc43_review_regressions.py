"""复用固定728453复审反例，并保护动作局部否定、独立肯定及历史边界。"""
from datetime import datetime

import pytest

from app.services.luxian_0609.extended_document.physician_handoff import evaluate_physician_handoff
from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    PASSAGE_SCHEMA_VERSION,
    DischargeApprovalInput,
    extract_discharge_approval,
)
from test_luxian_0609_native_extended_document_execution import _evaluate, _DischargeApprovalClient, _approval_item
from test_round2_tumor_dose_discharge_boundaries import execute


@pytest.mark.asyncio
@pytest.mark.parametrize("body,expected", [
    ("出院后不需要定期随访。", "non_compliant"),
    ("未制定出院后肿瘤随访计划。", "non_compliant"),
    ("未制定出院后乳腺专科门诊随访计划。", "non_compliant"),
    ("出院后肿瘤随访计划尚未制定。", "non_compliant"),
    ("既往曾随访，建议出院后定期随访。", "compliant"),
    ("出院后暂不化疗但定期复查。", "compliant"),
    ("出院后不需要定期随访但建议定期复查。", "compliant"),
    ("出院后不需要定期随访及定期复查。", "non_compliant"),
    ("因患者不愿继续住院建议出院后定期随访。", "compliant"),
])
async def test_follow_up_denial_scope(body, expected):
    result = await execute("LX0609-08-01-04", discharge=body)
    assert result["status"] == expected


class _R4AutoClient:
    def __init__(self, item: dict) -> None:
        self._item = item
        self.calls: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs):
        import json
        self.calls.append(prompt)
        payload = {"schema_version": PASSAGE_SCHEMA_VERSION, "items": [self._item]}
        return {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 30, "total_tokens": 80}}


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_slot", [
    "senior_consulted_passage_id",
    "risk_informed_or_dissuaded_passage_id",
    "form_signed_passage_id",
])
async def test_automatic_discharge_action_scope(missing_slot):
    """R4（B2 迁移）：删除旧 2 项正则旁路后，自动出院三项手续任缺一项均不得放行 automatic_discharge。"""
    body = "患者要求自动出院，已劝阻告知风险，已请示上级医师，已签署自动出院告知书。"
    ev = {
        "senior_consulted_passage_id": "doc_01:1",
        "risk_informed_or_dissuaded_passage_id": "doc_01:1",
        "form_signed_passage_id": "doc_01:1",
    }
    ev[missing_slot] = ""
    client = _R4AutoClient({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "automatic_discharge",
        "role": "senior",
        "passage_id": "doc_01:1",
        "conflicting_passage_id": "",
        "automatic_discharge_evidence": ev,
    })
    res = await extract_discharge_approval(
        (DischargeApprovalInput("doc_01", "daily_course_record", body),),
        client,
        numbered_passages=True,
    )
    assert res.state == "ready"
    assert res.assertions[0].opinion != "automatic_discharge"


@pytest.mark.asyncio
@pytest.mark.parametrize("signed", ["未签署", "拟签署", "取消签署", "既往已签署"])
async def test_automatic_discharge_requires_current_signature(signed):
    """R4（B2 迁移）：未签署/拟签署/取消签署/既往签署时无有效 form_signed 编号，绝不放行合规。"""
    body = f"患者要求自动出院，已劝阻告知风险，已请示上级医师，{signed}自动出院告知书。"
    client = _R4AutoClient({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "conditional",
        "role": "other",
        "passage_id": "doc_01:1",
        "conflicting_passage_id": "",
        "automatic_discharge_evidence": {
            "senior_consulted_passage_id": "doc_01:1",
            "risk_informed_or_dissuaded_passage_id": "doc_01:1",
            "form_signed_passage_id": "",
        },
    })
    res = await extract_discharge_approval(
        (DischargeApprovalInput("doc_01", "daily_course_record", body),),
        client,
        numbered_passages=True,
    )
    assert res.state == "ready"
    assert res.assertions[0].opinion != "automatic_discharge"


@pytest.mark.parametrize("name,status,expected", [
    ("因原医师未到岗现更换经治医师", "执行", "non_compliant"),
    ("因原医师不在岗已更换经治医师", "执行", "non_compliant"),
    ("因原医师不在岗已完成更换经治医师", "执行", "non_compliant"),
    ("未更换经治医师", "执行", "not_applicable"),
    ("未发现更换经治医师", "执行", "not_applicable"),
    ("已计划明日更换经治医师", "执行", "not_applicable"),
    ("已取消更换经治医师", "执行", "not_applicable"),
    ("拟于明日更换经治医师", "执行", "not_applicable"),
    ("拟明日更换经治医师", "执行", "not_applicable"),
    ("拟行更换经治医师", "执行", "not_applicable"),
    ("取消更换经治医师", "执行", "not_applicable"),
    ("取消了更换经治医师", "执行", "not_applicable"),
    ("既往已更换经治医师", "执行", "not_applicable"),
    ("曾经更换经治医师", "执行", "not_applicable"),
    ("更换经治医师", "作废", "not_applicable"),
    ("更换经治医师", "未执行", "not_applicable"),
    ("既往未更换经治医师但现更换经治医师", "执行", "non_compliant"),
])
def test_physician_change_action_scope(name, status, expected):
    result = evaluate_physician_handoff(
        physician_change_rows=(), physician_change_error="",
        nondrug_order_rows=({"order_name": name, "order_status": status, "prescribed_datetime": "2026-01-01 10:00:00"},),
        nondrug_order_error="", daily_course_rows=(), daily_course_error="",
        handoff_rows=(), handoff_error="", handover_rows=(), handover_error="",
        evaluation_horizon_datetime=datetime(2026, 1, 4),
    )
    assert result.final_state == expected


@pytest.mark.asyncio
async def test_automatic_discharge_actual_executor():
    """R4（B2 迁移）：自动出院须经 LLM 核实全部三项独立手续（请示上级+劝阻/风险告知+签署自动出院书）后方可合规。"""
    body = "患者要求自动出院，已反复劝阻并告知离院风险，因患者不愿继续住院已请示上级医师，已签署自动出院告知书。"
    client = _R4AutoClient({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "automatic_discharge",
        "role": "senior",
        "passage_id": "doc_01:1",
        "conflicting_passage_id": "",
        "automatic_discharge_evidence": {
            "senior_consulted_passage_id": "doc_01:1",
            "risk_informed_or_dissuaded_passage_id": "doc_01:1",
            "form_signed_passage_id": "doc_01:1",
        },
    })
    _, result = await _evaluate("LX0609-08-02-02", {
        "inpat_registration": ({"patient_status": "出院", "discharge_datetime": "2026-07-03 12:00:00"},),
        "discharge_record": ({"record_time": "2026-07-03 12:00:00"},),
        "daily_course_record": ({"document_id": "d1", "record_time": "2026-07-03 08:00:00", "record_content": body},),
    }, llm_client=client)
    assert (result.final_state, result.reason_code) == ("compliant", "requirement_satisfied")
    assert len(client.calls) == 1
