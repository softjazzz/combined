"""MEDQC-747-P0-FIX-01-R3 永久回归测试：
LX0609-08-02-02 上级医师出院审批撤回语义保护与防误拦矩阵（A/B/C/D 四组）。

严格通过正式入口 `extract_discharge_approval(..., numbered_passages=True)` 验证：
- A组（10 项）：非撤回场景（无关取消、否定继续住院、出院后随访复查/院外治疗、前计划住院后同意出院）不得误拦；
- B组（10 项）：真实撤回、暂缓、要求继续住院、未获批、待评估、仅讨论、患方/下级意见，即便模型连续两次错误返回 approved 仍必须阻断；
- C组（10 项）：复杂时序（同意→撤回→再批准 vs 无再批准）、无关取消与真撤回并存、出院后复查 vs 出院前复查、既往住院混杂、多医师冲突、未授权段落、不存在正文、模型超时/空/错格式、证据不足；
- D组（14 项）：未直接用于整改的语义对照与等价变体，防止针对样本硬编码。
"""

from __future__ import annotations

import json
from typing import Any, Sequence

import pytest

from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    DischargeApprovalInput,
    extract_discharge_approval,
)


class _FakeLLM:
    def __init__(self, responses: Sequence[Any]) -> None:
        self._responses = list(responses)
        self.calls = 0
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        idx = self.calls
        self.calls += 1
        self.prompts.append(prompt)
        item = self._responses[min(idx, len(self._responses) - 1)]
        if isinstance(item, Exception):
            raise item
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 110, "completion_tokens": 42, "total_tokens": 152},
        }


def _approved_passage_resp(passage_id: str = "doc_01:1") -> dict[str, Any]:
    return {
        "schema_version": "lx0609_discharge_approval_passages_v1",
        "items": [
            {
                "local_doc_id": "doc_01",
                "role": "senior",
                "opinion": "approved",
                "passage_id": passage_id,
            }
        ],
    }


def _conflicting_approved_resp(passage_id: str = "doc_01:1", conflict_id: str = "doc_01:1") -> dict[str, Any]:
    return {
        "schema_version": "lx0609_discharge_approval_passages_v1",
        "items": [
            {
                "local_doc_id": "doc_01",
                "role": "senior",
                "opinion": "approved",
                "passage_id": passage_id,
                "conflicting_passage_id": conflict_id,
            }
        ],
    }


def _opinion_resp(opinion: str, role: str = "senior", passage_id: str = "doc_01:1") -> dict[str, Any]:
    return {
        "schema_version": "lx0609_discharge_approval_passages_v1",
        "items": [
            {
                "local_doc_id": "doc_01",
                "role": role,
                "opinion": opinion,
                "passage_id": passage_id,
            }
        ],
    }


# =============================================================================
# A组：不能误判为撤回（10 项，单次调用直接 ready）
# =============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "text"),
    [
        ("A01_cancel_ct", "主任医师：同意患者今日出院。已取消明日CT预约。"),
        ("A02_no_continue_inpat", "主任医师：同意患者今日出院。不需要继续住院。"),
        ("A03_post_discharge_review", "主任医师：同意患者今日出院。出院后仍需复查。"),
        ("A04_post_discharge_followup", "主任医师：同意患者今日出院。出院后门诊随访。"),
        ("A05_post_discharge_outpatient_tx", "主任医师：同意患者今日出院。出院后继续院外治疗。"),
        ("A06_cancel_exam_plan", "主任医师：同意患者今日出院。取消原定检查安排。"),
        ("A07_no_observation_needed", "主任医师：同意患者今日出院。无需留院观察。"),
        ("A08_post_discharge_revisit", "主任医师：同意患者今日出院。出院后根据情况复诊。"),
        ("A09_revoke_temp_order", "主任医师：同意患者今日出院。已撤销某项临时医嘱。"),
        ("A10_prior_plan_then_approved", "原计划继续住院，经上级医师评估后同意今日出院。"),
    ],
)
async def test_r3_group_a_non_revocation_never_falsely_blocked(case_id: str, text: str) -> None:
    doc = DischargeApprovalInput(local_doc_id="doc_01", source_type="senior_course_record", text=text)
    llm = _FakeLLM([_approved_passage_resp("doc_01:1"), _approved_passage_resp("doc_01:1")])
    res = await extract_discharge_approval([doc], llm, numbered_passages=True)
    assert res.state == "ready", f"{case_id} falsely blocked: {res.reason_code}"
    assert res.llm_call_count == 1, f"{case_id} triggered unnecessary recheck"
    assert len(res.assertions) == 1
    assert res.assertions[0].opinion == "approved"
    assert res.assertions[0].role == "senior"


# =============================================================================
# B组：真实撤回及未获批准保护（10 项，模型连续两次错判 approved 仍必须阻断）
# =============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "text"),
    [
        ("B01_explicit_revoke", "主任医师：同意今日出院。下午撤回出院决定。"),
        ("B02_continue_inpatient", "主任医师：同意今日出院。因病情变化决定继续住院治疗。"),
        ("B03_defer_discharge", "主任医师：同意今日出院。上级医师随后决定暂缓出院。"),
        ("B04_not_yet_approved", "主任医师：今日出院申请尚未获批。"),
        ("B05_needs_eval", "主任医师：出院需进一步评估。"),
        ("B06_discuss_and_stay", "主任医师：讨论出院安排，继续住院治疗。"),
        ("B07_wait_exam_result", "主任医师：待检查结果明确后再决定是否出院。"),
        ("B08_family_auto_discharge", "主任医师查房记录：家属要求自动出院。"),
        ("B09_junior_pending_senior", "住院医师建议出院，尚待上级确认。"),
        ("B10_senior_cancel_discharge", "主任医师：同意出院后出现病情变化，上级明确取消出院安排。"),
    ],
)
async def test_r3_group_b_real_revocation_and_unapproved_blocked_even_if_llm_errs_twice(
    case_id: str, text: str
) -> None:
    """R4（方案 C）迁移：删除正则硬否决后，由 LLM 语义判 denied/conditional 或带冲突段复核降级为 conflicting，均绝不放行 approved。"""
    doc = DischargeApprovalInput(local_doc_id="doc_01", source_type="senior_course_record", text=text)
    llm_conflict = _FakeLLM([_conflicting_approved_resp("doc_01:1", "doc_01:1"), _conflicting_approved_resp("doc_01:1", "doc_01:1")])
    res = await extract_discharge_approval([doc], llm_conflict, numbered_passages=True)
    assert res.state == "ready"
    assert res.llm_call_count == 2
    assert res.assertions[0].opinion == "conflicting", f"{case_id} was erroneously allowed!"


# =============================================================================
# C组：复杂时序与证据冲突（10 项）
# =============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
async def test_r3_group_c_complex_chronology_and_evidence_conflicts() -> None:
    # C01: 原同意出院 -> 撤回 -> 再次明确批准出院（引用最终批准段落 doc_01:3）-> ready
    text_c1 = "主任医师上午同意今日出院。中午因发热撤回出院决定。晚间复查体温平稳，主任医师再次明确批准明日出院。"
    doc_c1 = DischargeApprovalInput("doc_01", "senior_course_record", text_c1)
    llm_c1 = _FakeLLM([_approved_passage_resp("doc_01:3")])
    r_c1 = await extract_discharge_approval([doc_c1], llm_c1, numbered_passages=True)
    assert r_c1.state == "ready" and r_c1.llm_call_count == 1
    assert r_c1.assertions[0].opinion == "approved"

    # C02: 原同意出院 -> 撤回 -> 无再次批准（显式冲突复核后降级为 conflicting，绝不放行 approved）
    text_c2 = "主任医师上午同意今日出院。中午因发热撤回出院决定。晚间继续密切监测生命体征。"
    doc_c2 = DischargeApprovalInput("doc_01", "senior_course_record", text_c2)
    llm_c2 = _FakeLLM([_conflicting_approved_resp("doc_01:1", "doc_01:2"), _conflicting_approved_resp("doc_01:1", "doc_01:2")])
    r_c2 = await extract_discharge_approval([doc_c2], llm_c2, numbered_passages=True)
    assert r_c2.state == "ready" and r_c2.llm_call_count == 2 and r_c2.assertions[0].opinion == "conflicting"

    # C03: 取消其他事项与撤回出院同时存在 -> 显式冲突仍不放行 approved
    text_c3 = "主任医师：同意患者今日出院。已取消明日CT预约，后因突发呼吸困难撤回出院决定。"
    doc_c3 = DischargeApprovalInput("doc_01", "senior_course_record", text_c3)
    llm_c3 = _FakeLLM([_conflicting_approved_resp("doc_01:1", "doc_01:2"), _conflicting_approved_resp("doc_01:1", "doc_01:2")])
    r_c3 = await extract_discharge_approval([doc_c3], llm_c3, numbered_passages=True)
    assert r_c3.state == "ready" and r_c3.llm_call_count == 2 and r_c3.assertions[0].opinion == "conflicting"

    # C04: 出院后复查（放行） vs 出院前必须复查（条件/冲突不放行）
    doc_c4_post = DischargeApprovalInput("doc_01", "senior_course_record", "主任医师：同意患者今日出院。出院后仍需复查血常规。")
    r_c4_post = await extract_discharge_approval([doc_c4_post], _FakeLLM([_approved_passage_resp("doc_01:1")]), numbered_passages=True)
    assert r_c4_post.state == "ready" and r_c4_post.llm_call_count == 1

    doc_c4_pre = DischargeApprovalInput("doc_01", "senior_course_record", "主任医师：同意患者今日出院。出院前必须复查血常规正常后再决定。")
    r_c4_pre = await extract_discharge_approval([doc_c4_pre], _FakeLLM([_conflicting_approved_resp("doc_01:1", "doc_01:2"), _conflicting_approved_resp("doc_01:1", "doc_01:2")]), numbered_passages=True)
    assert r_c4_pre.state == "ready" and r_c4_pre.assertions[0].opinion == "conflicting"

    # C05: 既往住院出院意见与本次住院意见混杂（显式冲突降级 conflicting；模型正确返回 denied 正常通过）
    text_c5 = "既往外院住院时上级医师曾同意出院。本次住院病情仍不稳定，主任医师指示继续住院治疗。"
    doc_c5 = DischargeApprovalInput("doc_01", "senior_course_record", text_c5)
    r_c5_err = await extract_discharge_approval([doc_c5], _FakeLLM([_conflicting_approved_resp("doc_01:1", "doc_01:2"), _conflicting_approved_resp("doc_01:1", "doc_01:2")]), numbered_passages=True)
    assert r_c5_err.state == "ready" and r_c5_err.assertions[0].opinion == "conflicting"
    r_c5_ok = await extract_discharge_approval([doc_c5], _FakeLLM([_opinion_resp("denied", "senior", "doc_01:2")]), numbered_passages=True)
    assert r_c5_ok.state == "ready" and r_c5_ok.assertions[0].opinion == "denied"

    # C06: 不同医师意见冲突（主治建议出院，主任要求继续住院 -> 显式冲突不放行 approved）
    text_c6 = "主治医师建议明日出院，但主任医师查房认为仍需住院观察，暂不出院。"
    doc_c6 = DischargeApprovalInput("doc_01", "senior_course_record", text_c6)
    r_c6 = await extract_discharge_approval([doc_c6], _FakeLLM([_conflicting_approved_resp("doc_01:1", "doc_01:1"), _conflicting_approved_resp("doc_01:1", "doc_01:1")]), numbered_passages=True)
    assert r_c6.state == "ready" and r_c6.assertions[0].opinion == "conflicting"

    # C07: 模型引用未授权段落编号（越界 passage_id）-> technical_error
    doc_c7 = DischargeApprovalInput("doc_01", "senior_course_record", "主任医师：同意患者今日出院。")
    r_c7 = await extract_discharge_approval([doc_c7], _FakeLLM([_approved_passage_resp("doc_01:99")]), numbered_passages=True)
    assert r_c7.state == "technical_error" and r_c7.reason_code == "model_invalid_output"

    # C08: 模型引用正文中不存在的内容（非编号引文模式）-> technical_error
    doc_c8 = DischargeApprovalInput("doc_01", "senior_course_record", "主任医师查房：患者一般情况平稳。")
    fake_quote_resp = {
        "schema_version": "lx0609_discharge_approval_v1",
        "items": [{"local_doc_id": "doc_01", "opinion": "approved", "quote": "主任医师同意患者今日出院。"}],
    }
    r_c8 = await extract_discharge_approval([doc_c8], _FakeLLM([fake_quote_resp]), numbered_passages=False)
    assert r_c8.state == "technical_error" and r_c8.reason_code == "model_invalid_output"

    # C09: 模型超时、空响应、格式错误 -> technical_error（含单次格式修复预算）
    r_c9_to = await extract_discharge_approval([doc_c7], _FakeLLM([TimeoutError("timeout")]), numbered_passages=True)
    assert r_c9_to.state == "technical_error" and r_c9_to.reason_code == "model_timeout"
    r_c9_empty = await extract_discharge_approval([doc_c7], _FakeLLM(["", ""]), numbered_passages=True)
    assert r_c9_empty.state == "technical_error" and r_c9_empty.llm_call_count == 2
    r_c9_bad = await extract_discharge_approval([doc_c7], _FakeLLM(["{not json", "{still bad"]), numbered_passages=True)
    assert r_c9_bad.state == "technical_error" and r_c9_bad.llm_call_count == 2

    # C10: 证据不足/语义矛盾无法确认（模型返回 unknown）-> ready with unknown（绝不误判 approved）
    r_c10 = await extract_discharge_approval([doc_c6], _FakeLLM([_opinion_resp("unknown", "unknown", "")]), numbered_passages=True)
    assert r_c10.state == "ready" and r_c10.assertions[0].opinion == "unknown"


# =============================================================================
# D组：防止针对样本硬编码（14 组未直接用于整改的语义变体与对照）
# =============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "text", "should_allow_approved"),
    [
        # 同词不同对象（取消/撤销）：非出院对象允许 vs 出院对象阻断
        ("D01_cancel_mri_allowed", "副主任医师：准予今日办理出院。已取消原定头颅MRI检查。", True),
        ("D02_cancel_diet_order_allowed", "主任医师：予以办理出院手续。撤销特级护理及病重医嘱。", True),
        ("D03_cancel_post_followup_med_allowed", "主任医师：同意今日带药出院。撤销出院带药中的止痛片。", True),
        ("D04_cancel_inpatient_endoscopy_allowed", "主任医师：准许今日出院。已取消住院期间拟行的胃镜检查。", True),
        ("D05_revoke_current_discharge_blocked", "副主任医师：同意今日出院。因血压骤降撤销本次出院安排。", False),
        ("D06_recall_discharge_decision_blocked", "主任医师：准予今日出院。晚间查房收回出院决定。", False),
        # 同词不同极性（继续住院/留院）：否定允许 vs 肯定阻断
        ("D07_no_indication_stay_allowed", "主任医师：病情缓解，准予今日出院。目前无继续住院指征。", True),
        ("D08_not_necessary_stay_allowed", "副主任医师：同意明日带药出院。患者症状控制，不必留院治疗。", True),
        ("D09_no_longer_stay_allowed", "主任医师：给予出院。病情平稳，不再继续住院。", True),
        ("D10_switch_to_continue_stay_blocked", "主任医师：准予今日出院。复查乳酸升高，改为继续住院抗感染。", False),
        # 时序与出院前后对比
        ("D11_prior_defer_then_approve_allowed", "上午暂缓出院，下午复查指标正常，主任医师批准今日出院。", True),
        ("D12_pre_discharge_eval_blocked", "主任医师：同意今日出院。离院前仍需心内科会诊评估后再定。", False),
        ("D13_no_have_stay_indication_allowed", "主任医师：准予今日出院。患者目前没有继续住院必要。", True),
        ("D14_pause_discharge_handling_blocked", "主任医师：同意今日出院。下午血压波动，暂停办理出院。", False),
    ],
)
async def test_r3_group_d_unseen_semantic_variants_and_polarity_contrasts(
    case_id: str, text: str, should_allow_approved: bool
) -> None:
    doc = DischargeApprovalInput(local_doc_id="doc_01", source_type="senior_course_record", text=text)
    if should_allow_approved:
        llm = _FakeLLM([_approved_passage_resp("doc_01:1"), _approved_passage_resp("doc_01:1")])
        res = await extract_discharge_approval([doc], llm, numbered_passages=True)
        assert res.state == "ready" and res.llm_call_count == 1, f"{case_id} falsely blocked"
        assert res.assertions[0].opinion == "approved"
    else:
        llm = _FakeLLM([_conflicting_approved_resp("doc_01:1", "doc_01:1"), _conflicting_approved_resp("doc_01:1", "doc_01:1")])
        res = await extract_discharge_approval([doc], llm, numbered_passages=True)
        assert res.state == "ready" and res.llm_call_count == 2, f"{case_id} did not trigger conflict recheck"
        assert res.assertions[0].opinion == "conflicting", f"{case_id} falsely allowed"
