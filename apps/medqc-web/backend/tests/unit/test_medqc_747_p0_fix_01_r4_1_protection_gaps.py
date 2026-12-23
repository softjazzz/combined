"""MEDQC-747-P0-FIX-01-R4.1 永久回归套件：068 规则三项确定性保护缺口专项验证。

覆盖：
- A组：P0-1 自动出院证据对象保护（缺失/null/空对象/类型错/缺槽/非法段落/绕过/完整三项/普通出院/C01边界）
- B组：P0-2 跨文书同事件关联（同事件单篇/2篇/3篇、撤回重申、两起独立事件、未确认关联、窗外、转院混合、同时间戳、非法字段）
- C组：P0-3 unknown 混合状态保护（双篇/多篇/乱序/同时间戳/空断言/漏返回/自动出院+unknown/正向批准保留/覆盖双模式）
- D组：Codex probe_r4.py 全部 7 项端到端正式链路永久固化回归
"""

from __future__ import annotations

import pytest

from test_medqc_747_p0_fix_01_r4_option_c_068 import (
    _r4_payload,
    _run_068_formal_pipeline,
    _ScriptedLLM,
)


def _auto_ev(consult: str = "", risk: str = "", signed: str = "") -> dict[str, str]:
    return {
        "senior_consulted_passage_id": consult,
        "risk_informed_or_dissuaded_passage_id": risk,
        "form_signed_passage_id": signed,
    }


# =============================================================================
# A组：P0-1 自动出院证据对象保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_1_group_a_missing_evidence_object_recovers_or_fails_closed() -> None:
    """automatic_discharge_evidence 整个对象缺失：先复用1次定向补核；仍缺失则 technical_error（绝不误合规、绝不误判病历违规）。"""
    rows = {
        "senior_course_record": [{
            "document_id": "a-missing-1",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "患者要求自动出院，家属签字。",
        }]
    }
    bad = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "automatic_discharge",
        "role": "senior",
        "passage_id": "doc_01:1",
    })
    del bad["items"][0]["automatic_discharge_evidence"]

    # 1) 两轮均缺失对象 -> technical_error / model_invalid_output（2次调用）
    c_fail, ex_fail = await _run_068_formal_pipeline(rows, _ScriptedLLM([bad, bad]), mode="pdf_verified")
    assert c_fail["status"] == "technical_error"
    assert c_fail["reason_code"] == "model_invalid_output"
    assert ex_fail.llm_call_count == 2

    # 2) 首轮缺失对象，定向补核后如实返回空三槽 -> 区分模型漏字段与原文缺手续，直达 non_compliant
    repaired_empty = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "patient_request",
        "role": "other",
        "passage_id": "doc_01:1",
        "automatic_discharge_evidence": _auto_ev(),
    })
    c_rep, ex_rep = await _run_068_formal_pipeline(rows, _ScriptedLLM([bad, repaired_empty]), mode="pdf_verified")
    assert c_rep["status"] == "non_compliant"
    assert c_rep["reason_code"] == "requirement_violated"
    assert ex_rep.llm_call_count == 2


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_ev",
    [None, {}, {"senior_consulted_passage_id": "doc_01:1"}, [], "doc_01:1", 123],
    ids=["null", "empty-dict", "partial-keys", "list-type", "str-type", "int-type"],
)
async def test_r4_1_group_a_invalid_evidence_object_type_or_null_rejected(bad_ev: object) -> None:
    """automatic_discharge_evidence 为 null、空对象、缺键或类型错误时一律拒绝（technical_error）。"""
    rows = {
        "senior_course_record": [{
            "document_id": "a-bad-type",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "家属要求自动出院并签字。",
        }]
    }
    payload = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "automatic_discharge",
        "role": "senior",
        "passage_id": "doc_01:1",
        "automatic_discharge_evidence": bad_ev,
    })
    canonical, ex = await _run_068_formal_pipeline(rows, _ScriptedLLM([payload, payload]), mode="pdf_verified")
    assert canonical["status"] == "technical_error"
    assert canonical["reason_code"] == "model_invalid_output"
    assert ex.llm_call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ev", "desc"),
    [
        (_auto_ev(risk="doc_01:1", signed="doc_01:1"), "missing-consult"),
        (_auto_ev(consult="doc_01:1", signed="doc_01:1"), "missing-risk"),
        (_auto_ev(consult="doc_01:1", risk="doc_01:1"), "missing-signed"),
        (_auto_ev(), "all-three-empty"),
    ],
    ids=["missing-consult", "missing-risk", "missing-signed", "all-three-empty"],
)
async def test_r4_1_group_a_incomplete_three_slots_never_compliant(ev: dict[str, str], desc: str) -> None:
    """任一必需证据槽为空或三项全空时绝不放行 compliant（完整材料 -> non_compliant，未证明CDM -> data_gap）。"""
    rows = {
        "daily_course_record": [{
            "document_id": f"a-slot-{desc}",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "家属要求自动出院，办理离院。",
        }]
    }
    payload = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "automatic_discharge",
        "role": "senior",
        "passage_id": "doc_01:1",
        "automatic_discharge_evidence": ev,
    })
    c_pdf, _ = await _run_068_formal_pipeline(rows, _ScriptedLLM([payload]), mode="pdf_verified")
    assert c_pdf["status"] == "non_compliant" and c_pdf["reason_code"] == "requirement_violated"
    c_cdm, _ = await _run_068_formal_pipeline(rows, _ScriptedLLM([payload]), mode="cdm_unproven")
    assert c_cdm["status"] == "data_gap" and c_cdm["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_1_group_a_invalid_slot_ref_and_approved_bypass_and_ordinary_untouched() -> None:
    """验证非法槽位段落编号、approved绕过自动出院、完整三项合规、普通出院无需自动证据及C01边界。"""
    # 1) 非法段落编号（越界与跨文书） -> technical_error
    rows_two = {
        "daily_course_record": [
            {"document_id": "d1", "record_time": "2026-07-03 08:00:00", "record_content": "已请示主任医师并劝阻。"},
            {"document_id": "d2", "record_time": "2026-07-03 09:00:00", "record_content": "已签《自动出院书》。"},
        ]
    }
    cross_ref_ev = _r4_payload(
        {
            "local_doc_id": "doc_01",
            "discharge_context": "automatic",
            "opinion": "automatic_discharge",
            "role": "senior",
            "passage_id": "doc_01:1",
            "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", "doc_02:1"),
        },
        {"local_doc_id": "doc_02", "opinion": "not_found", "role": "unknown", "passage_id": ""},
    )
    c_cross, _ = await _run_068_formal_pipeline(rows_two, _ScriptedLLM([cross_ref_ev]), mode="pdf_verified")
    assert c_cross["status"] == "technical_error" and c_cross["reason_code"] == "model_invalid_output"

    # 2) discharge_context=automatic + opinion=approved + 缺失证据对象 -> 复核仍缺 -> technical_error
    rows_one = {
        "daily_course_record": [{
            "document_id": "d-auto-appr",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "家属要求自动出院，请示主任医师后离院。",
        }]
    }
    appr_missing = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "approved",
        "role": "senior",
        "passage_id": "doc_01:1",
    })
    del appr_missing["items"][0]["automatic_discharge_evidence"]
    c_bypass, ex_bypass = await _run_068_formal_pipeline(
        rows_one, _ScriptedLLM([appr_missing, appr_missing]), mode="pdf_verified"
    )
    assert c_bypass["status"] == "technical_error" and ex_bypass.llm_call_count == 2

    # 3) 普通出院（无 automatic_discharge_evidence 键）不受影响，正常 compliant
    rows_ord = {
        "senior_course_record": [{
            "document_id": "s-ord",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "主任医师查房：病情明显好转，同意今日办理出院。",
        }]
    }
    ord_4field = {
        "schema_version": "lx0609_discharge_approval_passages_v1",
        "items": [{"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"}],
    }
    c_ord, ex_ord = await _run_068_formal_pipeline(rows_ord, _ScriptedLLM([ord_4field]), mode="pdf_verified")
    assert c_ord["status"] == "compliant" and ex_ord.llm_call_count == 1

    # 4) C01 边界：仅有告知书名称无独立风险告知事实时，模型如实留空 risk 槽并标 unknown -> data_gap（绝不误合规）
    rows_c01 = {
        "daily_course_record": [{
            "document_id": "d-c01-boundary",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "家属决定放弃治疗，签署《自动出院告知书》，请示上级医师后办理出院。",
        }]
    }
    c01_uncertain = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "unknown",
        "role": "unknown",
        "passage_id": "",
        "automatic_discharge_evidence": _auto_ev(consult="doc_01:1", risk="", signed="doc_01:1"),
    })
    c_c01, _ = await _run_068_formal_pipeline(rows_c01, _ScriptedLLM([c01_uncertain]), mode="pdf_verified")
    assert c_c01["status"] == "data_gap" and c_c01["reason_code"] == "positive_assertion_not_explicit"


# =============================================================================
# B组：P0-2 跨文书同事件关联保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_1_group_b_same_event_single_two_and_three_docs_compliant() -> None:
    """同一自动出院事件：单篇、跨2篇、跨3篇显式同 event_id 且 active 时均 1 次调用合规。"""
    # 跨 2 篇同事件
    rows_2 = {
        "daily_course_record": [
            {"document_id": "b2-1", "record_time": "2026-07-02 16:00:00", "record_content": "请示主任医师并反复劝阻告知病情恶化风险。"},
            {"document_id": "b2-2", "record_time": "2026-07-03 09:00:00", "record_content": "家属仍坚持昨日自动出院请求，现签署《自动出院书》离院。"},
        ]
    }
    p2 = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", ""),
            "automatic_discharge_event_id": "auto_event_1", "automatic_discharge_event_status": "active",
        },
        {
            "local_doc_id": "doc_02", "discharge_context": "automatic", "opinion": "patient_request", "role": "other",
            "passage_id": "doc_02:1", "automatic_discharge_evidence": _auto_ev("", "", "doc_02:1"),
            "automatic_discharge_event_id": "auto_event_1", "automatic_discharge_event_status": "active",
        },
    )
    c2, ex2 = await _run_068_formal_pipeline(rows_2, _ScriptedLLM([p2]), mode="pdf_verified")
    assert c2["status"] == "compliant" and ex2.llm_call_count == 1
    assert c2["customer_display_facts"]["approval_path"] == "automatic_discharge"

    # 跨 3 篇同事件（每篇各占1项）
    rows_3 = {
        "daily_course_record": [
            {"document_id": "b3-1", "record_time": "2026-07-02 15:00:00", "record_content": "家属要求自动出院，已电话请示主任医师。"},
            {"document_id": "b3-2", "record_time": "2026-07-02 18:00:00", "record_content": "就本次自动出院再次反复劝阻并详细告知离院休克风险。"},
            {"document_id": "b3-3", "record_time": "2026-07-03 08:30:00", "record_content": "家属仍坚持离院，完成《自动出院书》签字后离院。"},
        ]
    }
    p3 = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev(consult="doc_01:1"),
            "automatic_discharge_event_id": "evt_same", "automatic_discharge_event_status": "active",
        },
        {
            "local_doc_id": "doc_02", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_02:1", "automatic_discharge_evidence": _auto_ev(risk="doc_02:1"),
            "automatic_discharge_event_id": "evt_same", "automatic_discharge_event_status": "active",
        },
        {
            "local_doc_id": "doc_03", "discharge_context": "automatic", "opinion": "patient_request", "role": "other",
            "passage_id": "doc_03:1", "automatic_discharge_evidence": _auto_ev(signed="doc_03:1"),
            "automatic_discharge_event_id": "evt_same", "automatic_discharge_event_status": "active",
        },
    )
    c3, ex3 = await _run_068_formal_pipeline(rows_3, _ScriptedLLM([p3]), mode="pdf_verified")
    assert c3["status"] == "compliant" and ex3.llm_call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_1_group_b_different_revoked_and_unconfirmed_events_never_stitched() -> None:
    """撤回后重申、两起独立事件、同时间戳不同事件禁止拼接；事件归属不明或uncertain保守 data_gap(association_failed)。"""
    rows = {
        "senior_course_record": [
            {"document_id": "diff-1", "record_time": "2026-07-03 08:30:00", "record_content": "早晨第一次提出自动出院，已请示上级医师并告知风险，家属随后撤回申请。"},
            {"document_id": "diff-2", "record_time": "2026-07-03 09:30:00", "record_content": "家属重新提出第二次自动出院申请，现签署自动出院书。"},
        ]
    }
    # 1) 明确不同事件（前次 revoked + 后次 active 缺2项） -> 禁止拼接 -> 完整材料 non_compliant，未证明CDM data_gap
    p_revoked_diff = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "denied", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", ""),
            "automatic_discharge_event_id": "auto_event_1", "automatic_discharge_event_status": "revoked",
        },
        {
            "local_doc_id": "doc_02", "discharge_context": "automatic", "opinion": "patient_request", "role": "other",
            "passage_id": "doc_02:1", "automatic_discharge_evidence": _auto_ev("", "", "doc_02:1"),
            "automatic_discharge_event_id": "auto_event_2", "automatic_discharge_event_status": "active",
        },
    )
    c_diff_pdf, ex_diff = await _run_068_formal_pipeline(rows, _ScriptedLLM([p_revoked_diff]), mode="pdf_verified")
    assert c_diff_pdf["status"] == "non_compliant" and c_diff_pdf["reason_code"] == "requirement_violated"
    assert ex_diff.llm_call_count == 1
    c_diff_cdm, _ = await _run_068_formal_pipeline(rows, _ScriptedLLM([p_revoked_diff]), mode="cdm_unproven")
    assert c_diff_cdm["status"] == "data_gap" and c_diff_cdm["reason_code"] == "source_readiness_unproven"

    # 2) 两起均 active 但明确不同 event_id（含同时间戳） -> 禁止拼接 -> non_compliant
    same_ts_rows = {
        "senior_course_record": [
            {"document_id": "ts-1", "record_time": "2026-07-03 09:00:00", "record_content": "上午事件一：请示上级并告知风险。"},
            {"document_id": "ts-2", "record_time": "2026-07-03 09:00:00", "record_content": "上午事件二：新签署自动出院书。"},
        ]
    }
    p_two_active_diff = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", ""),
            "automatic_discharge_event_id": "evt_1", "automatic_discharge_event_status": "active",
        },
        {
            "local_doc_id": "doc_02", "discharge_context": "automatic", "opinion": "patient_request", "role": "other",
            "passage_id": "doc_02:1", "automatic_discharge_evidence": _auto_ev("", "", "doc_02:1"),
            "automatic_discharge_event_id": "evt_2", "automatic_discharge_event_status": "active",
        },
    )
    c_two, _ = await _run_068_formal_pipeline(same_ts_rows, _ScriptedLLM([p_two_active_diff]), mode="pdf_verified")
    assert c_two["status"] == "non_compliant" and c_two["reason_code"] == "requirement_violated"

    # 3) 无 event_id（事件归属未确认） -> 触发1次关联复核；复核仍未确认 -> data_gap(association_failed)
    p_unlinked = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", ""),
        },
        {
            "local_doc_id": "doc_02", "discharge_context": "automatic", "opinion": "patient_request", "role": "other",
            "passage_id": "doc_02:1", "automatic_discharge_evidence": _auto_ev("", "", "doc_02:1"),
        },
    )
    c_unlinked, ex_unlinked = await _run_068_formal_pipeline(
        rows, _ScriptedLLM([p_unlinked, p_unlinked]), mode="pdf_verified"
    )
    assert c_unlinked["status"] == "data_gap" and c_unlinked["reason_code"] == "association_failed"
    assert ex_unlinked.llm_call_count == 2

    # 4) 首轮未给 event_id，复核后模型确认属同一有效事件 -> 恢复 compliant（2次调用内完成）
    p_confirmed = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", ""),
            "automatic_discharge_event_id": "evt_same", "automatic_discharge_event_status": "active",
        },
        {
            "local_doc_id": "doc_02", "discharge_context": "automatic", "opinion": "patient_request", "role": "other",
            "passage_id": "doc_02:1", "automatic_discharge_evidence": _auto_ev("", "", "doc_02:1"),
            "automatic_discharge_event_id": "evt_same", "automatic_discharge_event_status": "active",
        },
    )
    c_rec, ex_rec = await _run_068_formal_pipeline(rows, _ScriptedLLM([p_unlinked, p_confirmed]), mode="pdf_verified")
    assert c_rec["status"] == "compliant" and ex_rec.llm_call_count == 2

    # 5) 显式 uncertain 状态 -> data_gap(association_failed)
    p_unc = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", ""),
            "automatic_discharge_event_id": "", "automatic_discharge_event_status": "uncertain",
        },
        {
            "local_doc_id": "doc_02", "discharge_context": "automatic", "opinion": "patient_request", "role": "other",
            "passage_id": "doc_02:1", "automatic_discharge_evidence": _auto_ev("", "", "doc_02:1"),
            "automatic_discharge_event_id": "", "automatic_discharge_event_status": "uncertain",
        },
    )
    c_unc, _ = await _run_068_formal_pipeline(rows, _ScriptedLLM([p_unc, p_unc]), mode="pdf_verified")
    assert c_unc["status"] == "data_gap" and c_unc["reason_code"] == "association_failed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_1_group_b_out_of_window_transfer_mix_and_invalid_event_fields() -> None:
    """窗外病程不得参与拼接、自动出院与转院混合禁止拼接、非法 event_id/event_status 严格技术错误。"""
    # 1) 窗外（6月28日）有请示+告知，窗内（7月3日）仅签字 -> 窗外自动剔除 -> non_compliant
    rows_oow = {
        "daily_course_record": [
            {"document_id": "oow-1", "record_time": "2026-06-28 09:00:00", "record_content": "既往曾请示主任医师并告知风险。"},
            {"document_id": "oow-2", "record_time": "2026-07-03 09:00:00", "record_content": "今日签《自动出院书》离院。"},
        ]
    }
    p_oow = _r4_payload({
        "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "patient_request", "role": "other",
        "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev(signed="doc_01:1"),
        "automatic_discharge_event_id": "evt_1", "automatic_discharge_event_status": "active",
    })
    c_oow, _ = await _run_068_formal_pipeline(rows_oow, _ScriptedLLM([p_oow]), mode="pdf_verified")
    assert c_oow["status"] == "non_compliant"

    # 2) 自动出院与普通转院混合 -> 不得拼接
    rows_tr = {
        "daily_course_record": [
            {"document_id": "tr-1", "record_time": "2026-07-02 15:00:00", "record_content": "请示主任医师并告知风险。"},
            {"document_id": "tr-2", "record_time": "2026-07-03 09:00:00", "record_content": "家属要求转上级医院并签署转院同意书。"},
        ]
    }
    p_tr = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", ""),
            "automatic_discharge_event_id": "evt_1", "automatic_discharge_event_status": "active",
        },
        {
            "local_doc_id": "doc_02", "discharge_context": "transfer", "opinion": "not_found", "role": "unknown",
            "passage_id": "", "automatic_discharge_evidence": _auto_ev(),
            "automatic_discharge_event_id": "", "automatic_discharge_event_status": "none",
        },
    )
    c_tr, _ = await _run_068_formal_pipeline(rows_tr, _ScriptedLLM([p_tr]), mode="pdf_verified")
    assert c_tr["status"] == "non_compliant"

    # 3) 非法 event_id 或 event_status -> technical_error
    p_bad_eid = _r4_payload({
        "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
        "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev(consult="doc_01:1"),
        "automatic_discharge_event_id": "bad event id with spaces", "automatic_discharge_event_status": "active",
    })
    c_bad, _ = await _run_068_formal_pipeline(
        {"daily_course_record": [rows_oow["daily_course_record"][1]]},
        _ScriptedLLM([p_bad_eid]),
        mode="pdf_verified",
    )
    assert c_bad["status"] == "technical_error" and c_bad["reason_code"] == "model_invalid_output"


# =============================================================================
# C组：P0-3 语义未决状态保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ops", "mode", "expected_status", "expected_reason"),
    [
        (("unknown", "unknown"), "pdf_verified", "data_gap", "positive_assertion_not_explicit"),
        (("unknown", "not_found"), "pdf_verified", "data_gap", "positive_assertion_not_explicit"),
        (("not_found", "unknown"), "pdf_verified", "data_gap", "positive_assertion_not_explicit"),
        (("not_found", "not_found"), "pdf_verified", "non_compliant", "requirement_violated"),
        (("not_found", "not_found"), "cdm_verified", "non_compliant", "requirement_violated"),
        (("not_found", "not_found"), "cdm_unproven", "data_gap", "source_readiness_unproven"),
        (("unknown", "not_found"), "cdm_verified", "data_gap", "positive_assertion_not_explicit"),
        (("unknown", "conditional"), "pdf_verified", "data_gap", "positive_assertion_not_explicit"),
        (("unknown", "patient_request"), "pdf_verified", "data_gap", "positive_assertion_not_explicit"),
        (("conflicting", "not_found"), "pdf_verified", "data_gap", "association_failed"),
        (("not_found", "not_found", "unknown"), "pdf_verified", "data_gap", "positive_assertion_not_explicit"),
        (("unknown", "not_found", "not_found"), "pdf_verified", "data_gap", "positive_assertion_not_explicit"),
        (("not_found", "unknown", "not_found"), "pdf_verified", "data_gap", "positive_assertion_not_explicit"),
    ],
)
async def test_r4_1_group_c_mixed_unknown_never_triggers_false_non_compliant(
    ops: tuple[str, ...], mode: str, expected_status: str, expected_reason: str
) -> None:
    """只要窗内存在任意未决 unknown 或冲突，无论组合/数量/顺序，均不得误判 non_compliant；全量明确 not_found 仍准确检出不合规。"""
    rows = {
        "senior_course_record": [
            {
                "document_id": f"c-mix-{i}",
                "record_time": f"2026-07-03 {8 + i:02d}:00:00",
                "record_content": f"主任医师查房第{i+1}篇：病情平稳，继续观察。",
            }
            for i in range(len(ops))
        ]
    }
    items = []
    for idx, op in enumerate(ops, start=1):
        did = f"doc_{idx:02d}"
        if op in {"unknown", "not_found"}:
            items.append({"local_doc_id": did, "opinion": op, "role": "unknown", "passage_id": ""})
        elif op == "conflicting":
            items.append({"local_doc_id": did, "opinion": "conflicting", "role": "senior", "passage_id": f"{did}:1", "conflicting_passage_id": f"{did}:1"})
        elif op == "patient_request":
            items.append({"local_doc_id": did, "opinion": "patient_request", "role": "other", "passage_id": f"{did}:1"})
        else:
            items.append({"local_doc_id": did, "opinion": op, "role": "senior", "passage_id": f"{did}:1"})
    canonical, _ = await _run_068_formal_pipeline(rows, _ScriptedLLM([_r4_payload(*items)]), mode=mode)
    assert canonical["status"] == expected_status
    assert canonical["reason_code"] == expected_reason


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_1_group_c_positive_approval_preserved_and_edge_cases() -> None:
    """有效 approved 与无关 not_found/unknown 保持合规；approved + conflicting 保守待核；自动出院部分证据 + unknown 保守待核；漏返回 -> technical_error。"""
    # 1) approved + not_found -> compliant（顺序颠倒亦一致）
    rows_pos = {
        "senior_course_record": [
            {"document_id": "p1", "record_time": "2026-07-02 09:00:00", "record_content": "主任医师查房：继续观察。"},
            {"document_id": "p2", "record_time": "2026-07-03 09:00:00", "record_content": "主任医师查房：病情明显好转，同意今日办理出院。"},
        ]
    }
    p_ap_nf = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown", "passage_id": ""},
        {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
    )
    c1, _ = await _run_068_formal_pipeline(rows_pos, _ScriptedLLM([p_ap_nf]), mode="pdf_verified")
    assert c1["status"] == "compliant"

    # 2) approved + earlier unknown -> 正向有效批准不受无关 unknown 破坏
    p_ap_unk = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
        {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
    )
    c2, _ = await _run_068_formal_pipeline(rows_pos, _ScriptedLLM([p_ap_unk]), mode="pdf_verified")
    assert c2["status"] == "compliant"

    # 3) approved + conflicting（更晚或同日矛盾） -> data_gap(association_failed)
    p_ap_conf = _r4_payload(
        {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
        {"local_doc_id": "doc_02", "opinion": "conflicting", "role": "senior", "passage_id": "doc_02:1", "conflicting_passage_id": "doc_02:1"},
    )
    rows_conf = {
        "senior_course_record": [
            {"document_id": "cf1", "record_time": "2026-07-02 09:00:00", "record_content": "主任医师查房：同意明日办理出院。"},
            {"document_id": "cf2", "record_time": "2026-07-03 09:00:00", "record_content": "主任医师查房：病情波动，出院意见矛盾。"},
        ]
    }
    c3, _ = await _run_068_formal_pipeline(rows_conf, _ScriptedLLM([p_ap_conf]), mode="pdf_verified")
    assert c3["status"] == "data_gap" and c3["reason_code"] == "association_failed"

    # 4) 自动出院部分证据 + unknown -> data_gap(positive_assertion_not_explicit)
    rows_auto_unk = {
        "daily_course_record": [
            {"document_id": "au1", "record_time": "2026-07-02 09:00:00", "record_content": "家属要求自动出院，已请示主任医师。"},
            {"document_id": "au2", "record_time": "2026-07-03 09:00:00", "record_content": "记录残缺语义不明。"},
        ]
    }
    p_auto_unk = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev(consult="doc_01:1"),
            "automatic_discharge_event_id": "evt_1", "automatic_discharge_event_status": "active",
        },
        {"local_doc_id": "doc_02", "opinion": "unknown", "role": "unknown", "passage_id": ""},
    )
    c4, _ = await _run_068_formal_pipeline(rows_auto_unk, _ScriptedLLM([p_auto_unk]), mode="pdf_verified")
    assert c4["status"] == "data_gap" and c4["reason_code"] == "positive_assertion_not_explicit"

    # 5) 模型漏返回文书（补核仍失败） -> technical_error（绝不误判 non_compliant）
    p_missing_doc = _r4_payload({"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown", "passage_id": ""})
    empty_reply = {"schema_version": "lx0609_discharge_approval_passages_v1", "items": []}
    c5, _ = await _run_068_formal_pipeline(rows_pos, _ScriptedLLM([p_missing_doc, empty_reply]), mode="pdf_verified")
    assert c5["status"] == "technical_error" and c5["reason_code"] == "model_invalid_output"


# =============================================================================
# D组：Codex probe_r4.py 原始七组正式链路永久固化
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_1_group_d_codex_probe_r4_seven_scenarios_locked() -> None:
    """将 Codex 独立复审脚本 probe_r4.py 的全部 7 组正式链路永久固化为回归门禁。"""
    # 1-2) P0-1: missing=False vs missing=True
    rows_p01 = {
        "senior_course_record": [{
            "document_id": "synthetic-0",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "患者要求自动出院，家属签字。",
        }]
    }
    p_present = _r4_payload({
        "local_doc_id": "doc_01", "discharge_context": "automatic",
        "opinion": "automatic_discharge", "role": "senior", "passage_id": "doc_01:1",
    })
    c_false, _ = await _run_068_formal_pipeline(rows_p01, _ScriptedLLM([p_present, p_present]), mode="pdf_verified")
    assert (c_false["status"], c_false["reason_code"]) == ("non_compliant", "requirement_violated")

    p_missing = _r4_payload({
        "local_doc_id": "doc_01", "discharge_context": "automatic",
        "opinion": "automatic_discharge", "role": "senior", "passage_id": "doc_01:1",
    })
    del p_missing["items"][0]["automatic_discharge_evidence"]
    c_true, _ = await _run_068_formal_pipeline(rows_p01, _ScriptedLLM([p_missing, p_missing]), mode="pdf_verified")
    assert (c_true["status"], c_true["reason_code"]) == ("technical_error", "model_invalid_output")

    # 3-6) P0-3: unknown/not_found 四种组合
    rows_p03 = {
        "senior_course_record": [
            {"document_id": "synthetic-0", "record_time": "2026-07-03 08:30:00", "record_content": "主任医师查房：关于出院意见前后表述模糊。"},
            {"document_id": "synthetic-1", "record_time": "2026-07-03 09:30:00", "record_content": "主任医师查房：一般情况平稳。"},
        ]
    }
    expected_map = {
        ("unknown", "unknown"): ("data_gap", "positive_assertion_not_explicit"),
        ("unknown", "not_found"): ("data_gap", "positive_assertion_not_explicit"),
        ("not_found", "unknown"): ("data_gap", "positive_assertion_not_explicit"),
        ("not_found", "not_found"): ("non_compliant", "requirement_violated"),
    }
    for ops, expected in expected_map.items():
        payload = _r4_payload(*[
            {"local_doc_id": f"doc_0{i + 1}", "opinion": op, "role": "unknown", "passage_id": ""}
            for i, op in enumerate(ops)
        ])
        c, _ = await _run_068_formal_pipeline(rows_p03, _ScriptedLLM([payload, payload]), mode="pdf_verified")
        assert (c["status"], c["reason_code"]) == expected, f"ops={ops} got {(c['status'], c['reason_code'])}"

    # 7) P0-2: different_events
    rows_p02 = {
        "senior_course_record": [
            {"document_id": "synthetic-0", "record_time": "2026-07-03 08:30:00", "record_content": "早晨第一次提出自动出院，已请示上级医师并告知风险，家属随后撤回申请。"},
            {"document_id": "synthetic-1", "record_time": "2026-07-03 09:30:00", "record_content": "家属重新提出第二次自动出院申请，现签署自动出院书。"},
        ]
    }
    p_diff = _r4_payload(
        {
            "local_doc_id": "doc_01", "discharge_context": "automatic", "opinion": "conditional", "role": "other",
            "passage_id": "doc_01:1", "automatic_discharge_evidence": _auto_ev("doc_01:1", "doc_01:1", ""),
        },
        {
            "local_doc_id": "doc_02", "discharge_context": "automatic", "opinion": "patient_request", "role": "other",
            "passage_id": "doc_02:1", "automatic_discharge_evidence": _auto_ev("", "", "doc_02:1"),
        },
    )
    c_diff, _ = await _run_068_formal_pipeline(rows_p02, _ScriptedLLM([p_diff, p_diff]), mode="pdf_verified")
    assert (c_diff["status"], c_diff["reason_code"]) == ("data_gap", "association_failed")
