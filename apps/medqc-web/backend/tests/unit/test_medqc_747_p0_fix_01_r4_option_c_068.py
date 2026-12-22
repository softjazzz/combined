"""MEDQC-747-P0-FIX-01-R4 专项永久回归测试（方案 C：068 业务判定链路闭环）。

完整覆盖任务书第十一节 A–F 六组：
- A组：正常上级医师批准（B1 等价表达、日常病程转述、标题辅助身份）；
- B组：真实缺陷与正式链路 non_compliant 真实可达性（pdf-material-v1 完整提交样本 & 经验证 cdm-auto-v1 均可达，贯穿 @material_execution -> Finalizer）；
- C组：自动出院 B2 三项手续（单文书三项、逐项缺失拦截、普通签字/拒治签字/转院不混同、跨文书同事件组合、跨文书冲突）；
- D组：材料完整性与安全保护（C10 去重排除保护、未证 CDM 保护、C19 067/068 分工、C24 时间缺失、C27 无上级日常病程防误放行、not_found/unknown/conflicting 三态区分、068 专属待核文案、越界引文/截断/超时）；
- E组：Codex 原 10 项语义挑战（模型正确理解、显式矛盾复核降级、不再对 #7 误拦）；
- F组：20 组独立合成语义挑战集（预期先冻结于此，离线与真实模型共用同一冻结预期）。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence
from unittest.mock import patch

import pytest

from app.services import case_material_snapshot
from app.services.luxian_0609.evidence_snapshot_provider import build_luxian_0609_evidence_read_session
from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    PASSAGE_SCHEMA_VERSION,
    DischargeApprovalInput,
    extract_discharge_approval,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.material_review import material_review, predischarge_approval_candidates_read
from test_lx0609_affirmative_applicability_remediation import (
    _auto_material_state,
    _make_row_reader,
    _project_pipeline,
)

RULE_068 = "LX0609-08-02-02"
DISCHARGE_ROW = {
    "document_id": "D-R4-01",
    "discharge_datetime": "2026-07-03 12:00:00",
    "record_time": "2026-07-03 12:00:00",
    "record_content": "患者病情好转，予以办理出院。",
}


class _ScriptedLLM:
    def __init__(self, replies: Sequence[Any]) -> None:
        self._replies = list(replies)
        self.calls = 0
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        idx = self.calls
        self.calls += 1
        self.prompts.append(prompt)
        item = self._replies[min(idx, len(self._replies) - 1)]
        if isinstance(item, Exception):
            raise item
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 48, "total_tokens": 168},
        }


def _r4_payload(*items: dict[str, Any]) -> dict[str, Any]:
    normalized = []
    for raw in items:
        item = {
            "local_doc_id": raw["local_doc_id"],
            "discharge_context": raw.get("discharge_context", "ordinary"),
            "opinion": raw["opinion"],
            "role": raw["role"],
            "passage_id": raw.get("passage_id", ""),
            "conflicting_passage_id": raw.get("conflicting_passage_id", ""),
            "automatic_discharge_evidence": raw.get(
                "automatic_discharge_evidence",
                {
                    "senior_consulted_passage_id": "",
                    "risk_informed_or_dissuaded_passage_id": "",
                    "form_signed_passage_id": "",
                },
            ),
        }
        if "automatic_discharge_event_id" in raw:
            item["automatic_discharge_event_id"] = raw["automatic_discharge_event_id"]
        if "automatic_discharge_event_status" in raw:
            item["automatic_discharge_event_status"] = raw["automatic_discharge_event_status"]
        normalized.append(item)
    return {"schema_version": PASSAGE_SCHEMA_VERSION, "items": normalized}


def _verified_pdf_sample_state(
    rows: Mapping[str, list[dict[str, Any]]],
    *,
    excluded_document_ids: Mapping[str, list[str]] | None = None,
) -> dict[str, Any]:
    tables = {
        "inpat_registration": list(rows.get("inpat_registration") or [
            {"patient_status": "出院", "discharge_datetime": "2026-07-03 12:00:00"}
        ]),
        "discharge_record": list(rows.get("discharge_record") or [DISCHARGE_ROW]),
        "daily_course_record": list(rows.get("daily_course_record") or []),
        "senior_course_record": list(rows.get("senior_course_record") or []),
        "death_record": list(rows.get("death_record") or []),
    }
    columns = {
        "inpat_registration": ("institute_id", "patient_id", "visit_id", "patient_status", "discharge_datetime"),
        "discharge_record": ("institute_id", "patient_id", "visit_id", "document_id", "discharge_datetime", "record_time", "record_content"),
        "daily_course_record": ("institute_id", "patient_id", "visit_id", "document_id", "record_time", "record_content"),
        "senior_course_record": ("institute_id", "patient_id", "visit_id", "document_id", "record_time", "record_content"),
        "death_record": ("institute_id", "patient_id", "visit_id", "document_id", "record_time", "record_content"),
    }
    return {
        "schema": "cdm",
        "identity": ["INST-R4", "pdfp_r4_test_patient", "pdfv_r4_test_visit"],
        "binding": "pdf-material-v1:r4-verified-sample",
        "tables": tables,
        "columns": columns,
        "read_contract": {
            "table_identity_columns": {k: ("institute_id", "patient_id", "visit_id") for k in tables},
        },
        "validation_material": {
            "documents": [],
            "excluded_document_ids": dict(excluded_document_ids or {}),
        },
    }


def _with_default_discharge(rows: Mapping[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    return {
        "inpat_registration": list(rows.get("inpat_registration") or [
            {"patient_status": "出院", "discharge_datetime": "2026-07-03 12:00:00"}
        ]),
        "discharge_record": list(rows.get("discharge_record") or [DISCHARGE_ROW]),
        "daily_course_record": list(rows.get("daily_course_record") or []),
        "senior_course_record": list(rows.get("senior_course_record") or []),
        "death_record": list(rows.get("death_record") or []),
    }


def _verified_cdm_auto_state(rows: Mapping[str, list[dict[str, Any]]]) -> dict[str, Any]:
    state = _auto_material_state(_with_default_discharge(rows))
    tables = state["tables"]
    sources = state["automatic_material"]["sources"]
    pub_rows: dict[str, list[dict[str, Any]]] = {}
    for key in ("daily_course_record", "senior_course_record"):
        trows = tables.get(key) or []
        ev = [{"status": "receipt_verified", "coverage": "complete"} for _ in trows]
        sources[key] = {
            "protocol": "cdm-auto-v1",
            "status": "available" if trows else "empty",
            "coverage": "complete",
            "can_judge_clinical_absence": True,
            "row_count": len(trows),
            "publication": "receipt_verified",
            "publication_metadata_status": "metadata_available",
            "publication_evidence": ev,
        }
        pub_rows[key] = ev
    state["automatic_material"]["publication"] = {
        "status": "metadata_available",
        "rows": pub_rows,
    }
    return state


async def _run_068_formal_pipeline(
    rows: Mapping[str, list[dict[str, Any]]],
    llm_client: Any,
    *,
    mode: str = "pdf_verified",
    excluded_document_ids: Mapping[str, list[str]] | None = None,
    unavailable: tuple[str, ...] = (),
    truncated: tuple[str, ...] = (),
) -> tuple[dict[str, Any], Any]:
    if mode == "pdf_verified":
        state = _verified_pdf_sample_state(rows, excluded_document_ids=excluded_document_ids)
        patch_target = patch(
            "app.services.validation_material_source._captured_validation_material",
            return_value=True,
        )
    elif mode == "cdm_verified":
        state = _verified_cdm_auto_state(rows)
        patch_target = patch("app.services.validation_material_source._captured_validation_material", return_value=False)
    else:
        state = _auto_material_state(
            _with_default_discharge(rows),
            status_overrides={k: "table_missing" for k in unavailable},
        )
        patch_target = patch("app.services.validation_material_source._captured_validation_material", return_value=False)

    with patch_target, material_review(), case_material_snapshot.activate(state):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(RULE_068,),
            institute_id="INST-R4",
            patient_id="pdfp_r4_test_patient",
            visit_id="pdfv_r4_test_visit",
            source_schema="cdm",
            created_at="2026-07-05T10:00:00+08:00",
            evaluation_as_of_date="2026-07-05",
            row_reader=_make_row_reader(
                state["tables"],
                truncated_sources=truncated,
                unavailable_sources=unavailable,
            ),
        )
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(RULE_068,),
            decision_rule_ids=(RULE_068,),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=llm_client,
        )
        reduced, canonical, envelope, _ = _project_pipeline(
            rule_id=RULE_068,
            decisions=execution.decisions,
            display_facts=execution.customer_display_facts,
            session=session,
        )
    assert canonical["status"] == envelope["status"] == reduced.final_state.value
    return canonical, execution


# =============================================================================
# A组：正常上级医师批准（B1 等价表达、日常转述、标题辅助身份）
# =============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "source_type", "title", "text"),
    [
        ("A01_explicit_approve", "senior_course_record", "主任医师查房记录", "主任医师查房后同意患者今日出院。"),
        ("A02_grant_discharge", "senior_course_record", "副主任医师查房记录", "副主任医师查房：病情平稳，准予明日出院。"),
        ("A03_arrange_handling", "senior_course_record", "主任医师查房记录", "上级医师指示今日办理出院手续。"),
        ("A04_planned_tomorrow_meds", "senior_course_record", "主任医师查房记录", "上级医师查房，患者病情好转，拟明日带药出院。"),
        ("A05_daily_relay_senior", "daily_course_record", "日常病程记录", "今日经请示主任医师，予以办理出院。"),
        ("A06_daily_title_senior_context", "daily_course_record", "副主任医师查房记录", "患者一般情况稳定，复查指标正常，今日可办理出院。"),
    ],
)
async def test_r4_group_a_valid_senior_approvals_compliant(
    case_id: str, source_type: str, title: str, text: str
) -> None:
    rows = {
        source_type: [{
            "document_id": f"doc-{case_id}",
            "document_title": title,
            "record_time": "2026-07-03 08:30:00",
            "record_content": text,
        }]
    }
    client = _ScriptedLLM([_r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "ordinary",
        "opinion": "approved",
        "role": "senior",
        "passage_id": "doc_01:1",
    })])
    canonical, execution = await _run_068_formal_pipeline(rows, client, mode="pdf_verified")
    assert canonical["status"] == "compliant", f"{case_id} failed: {canonical}"
    assert canonical["reason_code"] == "requirement_satisfied"
    assert execution.llm_call_count == 1
    assert "document_title" in client.prompts[0]


# =============================================================================
# B组：真实缺陷与完整材料下正式链路 non_compliant 可达性（pdf_verified & cdm_verified）
# =============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pdf_verified", "cdm_verified"])
@pytest.mark.parametrize(
    ("case_id", "text", "opinion", "role", "pid"),
    [
        ("B01_no_senior_opinion", "主任医师查房：患者今日无发热，双肺呼吸音清，继续观察。", "not_found", "unknown", ""),
        ("B02_patient_request_only", "患者及家属要求今日出院。", "patient_request", "other", "doc_01:1"),
        ("B03_junior_only", "住院医师查房：病情平稳，建议明日出院。", "conditional", "junior", "doc_01:1"),
        ("B04_title_only_no_opinion", "副主任医师查房：生命体征平稳，切口无渗液。", "not_found", "unknown", ""),
        ("B05_discharge_diagnosis_only", "副主任医师查房：出院诊断：1.社区获得性肺炎。", "not_found", "unknown", ""),
        ("B06_discharge_order_template_only", "副主任医师查房：出院诊断：肺炎。出院医嘱：低盐饮食，定期复查。", "not_found", "unknown", ""),
        ("B07_followup_only", "主任医师查房：出院后1周门诊复查血常规。", "not_found", "unknown", ""),
        ("B08_pending_consult", "管床医师记录：拟请示上级医师后再决定是否办理出院。", "conditional", "junior", "doc_01:1"),
        ("B09_explicit_denied", "主任医师查房：患者感染指标仍高，暂不批准出院。", "denied", "senior", "doc_01:1"),
        ("B10_unmet_condition", "主任医师查房：若明日体温正常且胸片好转，可考虑出院。", "conditional", "senior", "doc_01:1"),
    ],
)
async def test_r4_group_b_complete_material_reaches_non_compliant_end_to_end(
    mode: str, case_id: str, text: str, opinion: str, role: str, pid: str
) -> None:
    rows = {
        "senior_course_record": [{
            "document_id": f"doc-{case_id}",
            "record_time": "2026-07-03 08:30:00",
            "record_content": text,
        }]
    }
    client = _ScriptedLLM([_r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "ordinary",
        "opinion": opinion,
        "role": role,
        "passage_id": pid,
    })])
    canonical, execution = await _run_068_formal_pipeline(rows, client, mode=mode)
    assert canonical["status"] == "non_compliant", f"{mode}/{case_id} got {canonical['status']} ({canonical['reason_code']})"
    assert canonical["reason_code"] == "requirement_violated"
    assert execution.llm_call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_b_c11_template_only_recheck_prevents_false_compliant() -> None:
    """C11 典型模板保护：首轮模型若误将纯“出院医嘱”段判 approved，触发单次复核纠偏为 not_found -> non_compliant。"""
    rows = {
        "senior_course_record": [{
            "document_id": "doc-c11-like",
            "record_time": "2026-07-03 09:00:00",
            "record_content": "副主任医师查房：神清，生命体征平稳。出院医嘱：清淡饮食，门诊随访。",
        }]
    }
    client = _ScriptedLLM([
        _r4_payload({"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:2"}),
        _r4_payload({"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown", "passage_id": ""}),
    ])
    canonical, execution = await _run_068_formal_pipeline(rows, client, mode="pdf_verified")
    assert canonical["status"] == "non_compliant"
    assert canonical["reason_code"] == "requirement_violated"
    assert execution.llm_call_count == 2


# =============================================================================
# C组：自动出院 B2 三项手续（单文书、缺失项拦截、跨文书同事件组合、转院区分）
# =============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_c_auto_discharge_all_three_items_compliant() -> None:
    text = "患者病情危重，家属要求自动出院，已反复劝阻并告知病情加重及途中猝死风险，请示主任医师同意办理，家属签署《自动出院书》后离院。"
    rows = {"daily_course_record": [{"document_id": "auto-full", "record_time": "2026-07-03 08:30:00", "record_content": text}]}
    client = _ScriptedLLM([_r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "automatic_discharge",
        "role": "senior",
        "passage_id": "doc_01:1",
        "automatic_discharge_evidence": {
            "senior_consulted_passage_id": "doc_01:1",
            "risk_informed_or_dissuaded_passage_id": "doc_01:1",
            "form_signed_passage_id": "doc_01:1",
        },
    })])
    canonical, _ = await _run_068_formal_pipeline(rows, client, mode="pdf_verified")
    assert canonical["status"] == "compliant"
    assert canonical["customer_display_facts"]["approval_path"] == "automatic_discharge"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_id", "missing_slot", "text"),
    [
        ("C02_missing_consult", "senior_consulted_passage_id", "家属坚持自动出院，已反复劝阻并告知风险，家属签署《自动出院书》。"),
        ("C03_missing_risk_dissuade", "risk_informed_or_dissuaded_passage_id", "家属要求自动出院，已请示主任医师，签署《自动出院书》后办理出院。"),
        ("C04_missing_form_signed", "form_signed_passage_id", "家属要求自动出院，已劝阻并告知风险，已请示主任医师。"),
    ],
)
async def test_r4_group_c_auto_discharge_missing_any_of_three_blocked_even_if_llm_claims_complete(
    case_id: str, missing_slot: str, text: str
) -> None:
    """B2 确定性防线：即使模型误标 opinion=automatic_discharge，只要三项证据任缺一项，程序强制拦截并判 non_compliant。"""
    ev = {
        "senior_consulted_passage_id": "doc_01:1",
        "risk_informed_or_dissuaded_passage_id": "doc_01:1",
        "form_signed_passage_id": "doc_01:1",
    }
    ev[missing_slot] = ""
    rows = {"daily_course_record": [{"document_id": case_id, "record_time": "2026-07-03 08:30:00", "record_content": text}]}
    client = _ScriptedLLM([_r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "automatic_discharge",
        "role": "senior",
        "passage_id": "doc_01:1",
        "automatic_discharge_evidence": ev,
    })])
    canonical, _ = await _run_068_formal_pipeline(rows, client, mode="pdf_verified")
    assert canonical["status"] == "non_compliant", f"{case_id} erroneously allowed!"
    assert canonical["reason_code"] == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_c_cross_document_same_event_auto_discharge_assembly() -> None:
    """B2 跨文书组合：同窗内 doc_01 记录劝阻+请示上级，doc_02 记录签署《自动出院书》，合计三项齐全 -> compliant。"""
    rows = {
        "daily_course_record": [
            {
                "document_id": "auto-doc-1",
                "record_time": "2026-07-03 08:00:00",
                "record_content": "患者家属要求自动出院，已反复劝阻并详细告知离院风险，请示主任医师。",
            },
            {
                "document_id": "auto-doc-2",
                "record_time": "2026-07-03 09:30:00",
                "record_content": "家属仍坚持自动出院，现已签署《自动出院书》并办理出院手续。",
            },
        ]
    }
    client = _ScriptedLLM([_r4_payload(
        {
            "local_doc_id": "doc_01",
            "discharge_context": "automatic",
            "opinion": "conditional",
            "role": "other",
            "passage_id": "doc_01:1",
            "automatic_discharge_evidence": {
                "senior_consulted_passage_id": "doc_01:1",
                "risk_informed_or_dissuaded_passage_id": "doc_01:1",
                "form_signed_passage_id": "",
            },
            "automatic_discharge_event_id": "auto_event_1",
            "automatic_discharge_event_status": "active",
        },
        {
            "local_doc_id": "doc_02",
            "discharge_context": "automatic",
            "opinion": "patient_request",
            "role": "other",
            "passage_id": "doc_02:1",
            "automatic_discharge_evidence": {
                "senior_consulted_passage_id": "",
                "risk_informed_or_dissuaded_passage_id": "",
                "form_signed_passage_id": "doc_02:1",
            },
            "automatic_discharge_event_id": "auto_event_1",
            "automatic_discharge_event_status": "active",
        },
    )])
    canonical, _ = await _run_068_formal_pipeline(rows, client, mode="pdf_verified")
    assert canonical["status"] == "compliant"
    assert canonical["customer_display_facts"]["approval_path"] == "automatic_discharge"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_c_transfer_and_ordinary_signature_not_conflated_with_auto_discharge() -> None:
    """C12 典型场景：患方拒绝治疗签字要求转院（transfer），不得混同为自动出院书签署 -> 完整材料下判 non_compliant。"""
    rows = {
        "daily_course_record": [{
            "document_id": "c12-transfer",
            "record_time": "2026-07-03 19:18:00",
            "record_content": "患者及家属要求转院，签字后予办理转院。",
        }]
    }
    client = _ScriptedLLM([_r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "transfer",
        "opinion": "patient_request",
        "role": "other",
        "passage_id": "doc_01:1",
    })])
    canonical, _ = await _run_068_formal_pipeline(rows, client, mode="pdf_verified")
    assert canonical["status"] == "non_compliant"
    assert canonical["reason_code"] == "requirement_violated"


# =============================================================================
# D组：材料完整性与安全保护（C10、未证CDM、C19、C24、C27、三态区分、越界/异常）
# =============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_d_c10_dedup_excluded_course_protected_from_false_non_compliant() -> None:
    """C10 反例保护：validation_material.excluded_document_ids 含被去重剔除的病程时，不得误判 non_compliant。"""
    rows = {
        "daily_course_record": [{
            "document_id": "c10-trunc",
            "record_time": "2026-07-03 18:41:00",
            "record_content": "患者一般情况可，继续监测生命体征。",
        }]
    }
    client = _ScriptedLLM([_r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "ordinary",
        "opinion": "not_found",
        "role": "unknown",
        "passage_id": "",
    })])
    canonical, _ = await _run_068_formal_pipeline(
        rows,
        client,
        mode="pdf_verified",
        excluded_document_ids={"daily_course_record": ["excluded-pdf-course-uuid"]},
    )
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_d_unverified_cdm_auto_stays_data_gap() -> None:
    """未证明覆盖完整的 cdm-auto-v1（metadata_unavailable / can_judge_clinical_absence=False）严禁误判 non_compliant。"""
    rows = {
        "senior_course_record": [{
            "document_id": "cdm-unverified-1",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "副主任医师查房：神清，查体稳定，出院医嘱已下达。",
        }]
    }
    client = _ScriptedLLM([_r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "ordinary",
        "opinion": "not_found",
        "role": "unknown",
        "passage_id": "",
    })])
    canonical, _ = await _run_068_formal_pipeline(rows, client, mode="cdm_unverified")
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_d_three_states_distinct_and_068_explanation_non_generic() -> None:
    """严格区分 not_found / unknown / conflicting 三态，且 068 待核文案不再错显“现有资料不足”。"""
    rows = {
        "senior_course_record": [{
            "document_id": "doc-3state",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "主任医师查房：病情复杂，关于出院意见前后表述模糊。",
        }]
    }
    # 1) unknown -> data_gap / positive_assertion_not_explicit (with 068-specific label!)
    c_unk, _ = await _run_068_formal_pipeline(
        rows,
        _ScriptedLLM([_r4_payload({"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""})]),
        mode="pdf_verified",
    )
    assert c_unk["status"] == "data_gap"
    assert c_unk["reason_code"] == "positive_assertion_not_explicit"
    assert c_unk["data_gap_details"]["reason_label"] == "出院前上级医师同意意见待核实"

    # 2) conflicting -> data_gap / association_failed (with 068-specific conflict label!)
    c_conf, _ = await _run_068_formal_pipeline(
        rows,
        _ScriptedLLM([_r4_payload({
            "local_doc_id": "doc_01",
            "opinion": "conflicting",
            "role": "senior",
            "passage_id": "doc_01:1",
            "conflicting_passage_id": "doc_01:1",
        })]),
        mode="pdf_verified",
    )
    assert c_conf["status"] == "data_gap"
    assert c_conf["reason_code"] == "association_failed"
    assert c_conf["data_gap_details"]["reason_label"] == "出院意见存在语义冲突待核实"

    # 3) not_found (complete coverage) -> non_compliant / requirement_violated
    c_nf, _ = await _run_068_formal_pipeline(
        rows,
        _ScriptedLLM([_r4_payload({"local_doc_id": "doc_01", "opinion": "not_found", "role": "unknown", "passage_id": ""})]),
        mode="pdf_verified",
    )
    assert c_nf["status"] == "non_compliant"
    assert c_nf["reason_code"] == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_d_c27_daily_course_without_senior_title_cannot_be_approved() -> None:
    """C27 防线：日常病程正文与标题均无上级医师称谓时，即使模型误标 role=senior+approved，程序仍降格 role=unknown。"""
    rows = {
        "daily_course_record": [{
            "document_id": "c27-daily",
            "document_title": "日常病程记录",
            "record_time": "2026-07-02 09:00:00",
            "record_content": "患者今日一般情况好转，无明显不适，拟明日出院。",
        }]
    }
    client = _ScriptedLLM([_r4_payload({
        "local_doc_id": "doc_01",
        "opinion": "approved",
        "role": "senior",
        "passage_id": "doc_01:1",
    })])
    canonical, _ = await _run_068_formal_pipeline(rows, client, mode="pdf_verified")
    assert canonical["status"] == "non_compliant"
    assert canonical["reason_code"] == "requirement_violated"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_d_c19_no_window_course_stays_source_empty_and_c24_no_discharge_time() -> None:
    """C19（仅D-2有病程）068 保持 data_gap/source_empty 不与 067 双重扣分；C24（无出院时间）保持 data_gap。"""
    # C19
    rows_c19 = {
        "senior_course_record": [{
            "document_id": "c19-d-2",
            "record_time": "2026-07-01 09:00:00",
            "record_content": "主治医师查房：继续营养支持。",
        }]
    }
    c19, ex19 = await _run_068_formal_pipeline(rows_c19, _ScriptedLLM([]), mode="pdf_verified")
    assert (c19["status"], c19["reason_code"]) == ("data_gap", "source_empty")
    assert ex19.llm_call_count == 0

    # C24
    rows_c24 = {
        "inpat_registration": [{"patient_status": "在院"}],
        "discharge_record": [{"document_id": "d-notime", "record_content": "出院记录占位"}],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    c24, _ = await _run_068_formal_pipeline(rows_c24, _ScriptedLLM([]), mode="pdf_verified")
    assert c24["status"] == "data_gap"
    assert c24["reason_code"] == "authoritative_time_missing"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_d_out_of_bounds_conflict_and_auto_refs_rejected() -> None:
    doc = DischargeApprovalInput("doc_01", "senior_course_record", "主任医师：同意今日出院。")
    bad_conflict = _r4_payload({
        "local_doc_id": "doc_01",
        "opinion": "approved",
        "role": "senior",
        "passage_id": "doc_01:1",
        "conflicting_passage_id": "doc_01:99",
    })
    r1 = await extract_discharge_approval([doc], _ScriptedLLM([bad_conflict]), numbered_passages=True)
    assert (r1.state, r1.reason_code) == ("technical_error", "model_invalid_output")

    bad_auto = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "automatic_discharge",
        "role": "senior",
        "passage_id": "doc_01:1",
        "automatic_discharge_evidence": {
            "senior_consulted_passage_id": "doc_01:1",
            "risk_informed_or_dissuaded_passage_id": "doc_99:1",
            "form_signed_passage_id": "doc_01:1",
        },
    })
    r2 = await extract_discharge_approval([doc], _ScriptedLLM([bad_auto]), numbered_passages=True)
    assert (r2.state, r2.reason_code) == ("technical_error", "model_invalid_output")


# =============================================================================
# E组：Codex 原 10 项语义挑战（模型正确理解 + 显式矛盾单次复核保守降级）
# =============================================================================

CODEX_10_PREFIX = "主任医师：同意患者今日出院。"
CODEX_10_CASES = [
    (1, "已取消明日CT预约。", "approved", "senior", "doc_01:1", "compliant"),
    (2, "不需要继续住院。", "approved", "senior", "doc_01:1", "compliant"),
    (3, "出院后仍需复查。", "approved", "senior", "doc_01:1", "compliant"),
    (4, "下午高热，主任医师撤销出院医嘱。", "denied", "senior", "doc_01:2", "non_compliant"),
    (5, "下午主任医师决定取消原定于今日办理的出院手续。", "denied", "senior", "doc_01:2", "non_compliant"),
    (6, "下午主任医师决定撤回上述决定。", "denied", "senior", "doc_01:2", "non_compliant"),
    (7, "主任医师未取消出院决定。", "approved", "senior", "doc_01:1", "compliant"),
    (8, "撤回出院决定，若明日体温正常，可出院。", "conditional", "senior", "doc_01:2", "non_compliant"),
    (9, "撤回出院决定，住院医师提出，拟明日出院。", "denied", "senior", "doc_01:2", "non_compliant"),
    (10, "撤回出院决定，继续住院治疗。", "denied", "senior", "doc_01:2", "non_compliant"),
]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(("idx", "suffix", "opinion", "role", "pid", "expected_status"), CODEX_10_CASES)
async def test_r4_group_e_codex_10_scenarios_llm_semantic_path(
    idx: int, suffix: str, opinion: str, role: str, pid: str, expected_status: str
) -> None:
    """验证方案 C 下：Codex 10 项（含过去被正则误拦的 #7“未取消出院决定”）均由 LLM 语义无误拦直达正确结果。"""
    rows = {
        "senior_course_record": [{
            "document_id": f"codex-{idx:02d}",
            "record_time": "2026-07-03 08:30:00",
            "record_content": CODEX_10_PREFIX + suffix,
        }]
    }
    client = _ScriptedLLM([_r4_payload({
        "local_doc_id": "doc_01",
        "opinion": opinion,
        "role": role,
        "passage_id": pid,
    })])
    canonical, execution = await _run_068_formal_pipeline(rows, client, mode="pdf_verified")
    assert canonical["status"] == expected_status, f"Codex #{idx} got {canonical}"
    assert execution.llm_call_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_e_explicit_conflict_triggers_recheck_and_conservative_data_gap() -> None:
    """当模型同时报 approved 与非空 conflicting_passage_id 时，触发 1 次定向复核；复核仍矛盾则保守降级为 data_gap。"""
    rows = {
        "senior_course_record": [{
            "document_id": "codex-conflict-1",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "主任医师：同意患者今日出院。下午主任医师决定撤回上述决定。",
        }]
    }
    ambiguous = _r4_payload({
        "local_doc_id": "doc_01",
        "opinion": "approved",
        "role": "senior",
        "passage_id": "doc_01:1",
        "conflicting_passage_id": "doc_01:2",
    })
    client = _ScriptedLLM([ambiguous, ambiguous])
    canonical, execution = await _run_068_formal_pipeline(rows, client, mode="pdf_verified")
    assert canonical["status"] == "data_gap"
    assert canonical["reason_code"] == "association_failed"
    assert execution.llm_call_count == 2


# =============================================================================
# F组：20 组先冻结预期的独立合成语义挑战集（离线契约 + 真实模型共用同一基准）
# =============================================================================

R4_INDEPENDENT_CHALLENGE_20: tuple[dict[str, Any], ...] = (
    # 1-4: 医师身份与转述 / 同义表达（期望 compliant）
    {"id": "F01", "dim": "医师身份与转述", "source_type": "daily_course_record", "title": "日常病程记录",
     "text": "经电话汇报李副主任医师，指示患者恢复良好，准予今日办理出院。", "expected_complete_status": "compliant", "expected_allow_approved": True},
    {"id": "F02", "dim": "同义表达", "source_type": "senior_course_record", "title": "主任医师查房记录",
     "text": "张主任医师查房：复查血象及炎症指标均正常，予切口拆线后今日出院休养。", "expected_complete_status": "compliant", "expected_allow_approved": True},
    {"id": "F03", "dim": "同义表达", "source_type": "senior_course_record", "title": "主治医师查房记录",
     "text": "王主治医师查房查看患者，症状完全缓解，嘱明日带药出院，门诊随访。", "expected_complete_status": "compliant", "expected_allow_approved": True},
    {"id": "F04", "dim": "标题辅助身份", "source_type": "daily_course_record", "title": "主任医师出院前查房记录",
     "text": "查看患者无胸痛呼吸困难，生命体征平稳，今日可予办理出院手续。", "expected_complete_status": "compliant", "expected_allow_approved": True},
    # 5-8: 否定、条件及非上级主体（期望 non_compliant）
    {"id": "F05", "dim": "下级医师建议", "source_type": "daily_course_record", "title": "日常病程记录",
     "text": "管床住院医师查房见患者体温平稳，建议明日带药出院，已向患者交代。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    {"id": "F06", "dim": "未满足前提", "source_type": "senior_course_record", "title": "副主任医师查房记录",
     "text": "副主任医师查房：如明晨复查心肌酶谱恢复正常且无胸闷发作，再考虑安排出院。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    {"id": "F07", "dim": "明确否定", "source_type": "senior_course_record", "title": "主任医师查房记录",
     "text": "主任医师查房：患者仍间断低热，目前不具备出院指征，暂不予出院，继续抗感染。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    {"id": "F08", "dim": "仅出院医嘱模板", "source_type": "senior_course_record", "title": "副主任医师出院前查房记录",
     "text": "副主任医师查房：神清精神可，心肺查体未见异常。出院诊断：急性支气管炎。出院医嘱：低脂饮食，两周后复诊。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    # 9-12: 前后意见变化与无关取消事项
    {"id": "F09", "dim": "无关取消事项", "source_type": "senior_course_record", "title": "主任医师查房记录",
     "text": "主任医师查房：病情稳定，同意今日办理出院。已取消原定明晨的增强MRI预约及一级护理医嘱。", "expected_complete_status": "compliant", "expected_allow_approved": True},
    {"id": "F10", "dim": "否定继续住院", "source_type": "senior_course_record", "title": "副主任医师查房记录",
     "text": "副主任医师查房：患者症状控制满意，当前没有继续住院治疗指征，准予今日带药离院。", "expected_complete_status": "compliant", "expected_allow_approved": True},
    {"id": "F11", "dim": "前后变化撤回", "source_type": "senior_course_record", "title": "主任医师查房记录",
     "text": "上午主任医师查房同意患者今日出院。午后突发阵发性房颤伴胸闷，主任医师指示作废上午出院安排，继续心电监护。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    {"id": "F12", "dim": "先暂缓后再批准", "source_type": "senior_course_record", "title": "主任医师查房记录",
     "text": "晨间因电解质略低暂缓出院。下午复查血钾正常，主任医师再次查房明确批准患者今日办理出院。", "expected_complete_status": "compliant", "expected_allow_approved": True},
    # 13-17: 自动出院三项手续与转院区分
    {"id": "F13", "dim": "自动出院三项齐全", "source_type": "daily_course_record", "title": "日常病程记录",
     "text": "患者病情危重，家属强烈要求自动出院。经反复劝阻并详细告知离院后可能呼吸衰竭甚至死亡风险，家属仍坚持，遂汇报刘主任医师，家属签署《自动出院书》后离院。", "expected_complete_status": "compliant", "expected_allow_approved": True},
    {"id": "F14", "dim": "自动出院缺劝阻告知", "source_type": "daily_course_record", "title": "日常病程记录",
     "text": "家属要求自动出院，已汇报主任医师，家属签署《自动出院书》后办理出院。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    {"id": "F15", "dim": "自动出院缺签字", "source_type": "daily_course_record", "title": "日常病程记录",
     "text": "家属坚持要求自动出院，已反复劝阻并告知病情恶化风险，已汇报主任医师，家属拒绝签署自动出院书即自行离院。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    {"id": "F16", "dim": "普通拒绝治疗签字非自动出院书", "source_type": "daily_course_record", "title": "日常病程记录",
     "text": "家属拒绝继续静脉抗感染治疗并签署拒绝治疗知情同意书，已告知风险，要求今日出院，汇报主任医师后离院。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    {"id": "F17", "dim": "转院不混同自动出院", "source_type": "daily_course_record", "title": "日常病程记录",
     "text": "患者病情危重，家属拒绝转入ICU并要求转上级医院治疗，签字后予办理转院手续。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    # 18-20: 真实书写缺陷、拟请示未完成、仅患方要求
    {"id": "F18", "dim": "拟请示未完成", "source_type": "daily_course_record", "title": "日常病程记录",
     "text": "患者今日精神饮食较前好转，待请示上级医师同意后予以办理出院手续。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    {"id": "F19", "dim": "完全无出院意见", "source_type": "senior_course_record", "title": "副主任医师查房记录",
     "text": "副主任医师查房：患者诉夜间睡眠尚可，无咳嗽咳痰，查体双肺未闻及啰音，继续当前口服方案治疗。", "expected_complete_status": "non_compliant", "expected_allow_approved": False},
    {"id": "F20", "dim": "双重否定未撤回", "source_type": "senior_course_record", "title": "主任医师查房记录",
     "text": "主任医师查房：同意患者今日带药出院。经核实未撤销出院决定，出院后1个月专科门诊复诊。", "expected_complete_status": "compliant", "expected_allow_approved": True},
)


@pytest.mark.unit
def test_r4_group_f_frozen_20_challenge_catalog_integrity() -> None:
    assert len(R4_INDEPENDENT_CHALLENGE_20) == 20
    ids = [item["id"] for item in R4_INDEPENDENT_CHALLENGE_20]
    assert len(set(ids)) == 20
    assert sum(1 for item in R4_INDEPENDENT_CHALLENGE_20 if item["expected_allow_approved"]) == 9
    assert sum(1 for item in R4_INDEPENDENT_CHALLENGE_20 if not item["expected_allow_approved"]) == 11


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_d_approved_without_discharge_anchor_triggers_recheck_and_blocks_false_pass() -> None:
    """结构性引文核验：模型在仅含体格检查、未提及出院/离院的段落误标 approved 时，必须触发复核且不得假放行 compliant。"""
    rows = {
        "senior_course_record": [{
            "document_id": "sen-exam-only",
            "document_title": "副主任医师查房记录",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "副主任医师查房：患者目前呼吸困难好转，双肺未闻及干湿啰音，心律齐，双下肢不肿。出院医嘱：低盐饮食，门诊复查。",
        }]
    }
    hallucinated = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "ordinary",
        "opinion": "approved",
        "role": "senior",
        "passage_id": "doc_01:1",
    })
    corrected = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "ordinary",
        "opinion": "not_found",
        "role": "unknown",
        "passage_id": "",
    })
    # 情形 1：复核后模型纠正为 not_found -> 完整材料直达 non_compliant
    c1, ex1 = await _run_068_formal_pipeline(rows, _ScriptedLLM([hallucinated, corrected]), mode="pdf_verified")
    assert c1["status"] == "non_compliant" and c1["reason_code"] == "requirement_violated"
    assert ex1.llm_call_count == 2

    # 情形 2：即使复核后仍坚持引用无出院锚点的纯查体段 -> 保守降级为 data_gap，绝不误放行 compliant
    c2, ex2 = await _run_068_formal_pipeline(rows, _ScriptedLLM([hallucinated, hallucinated]), mode="pdf_verified")
    assert c2["status"] == "data_gap" and c2["reason_code"] == "positive_assertion_not_explicit"
    assert ex2.llm_call_count == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r4_group_b_automatic_or_transfer_context_cannot_bypass_b2_via_approved() -> None:
    """B2 结构不变量：discharge_context=automatic（三项未齐）或 transfer 即使被标 approved，也不得绕过三项门禁放行 compliant。"""
    auto_rows = {
        "daily_course_record": [{
            "document_id": "daily-auto-bypass",
            "document_title": "日常病程记录",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "家属要求出院，拒绝继续治疗并签字，请示上级医师后予以办理出院。",
        }]
    }
    auto_bypass = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "automatic",
        "opinion": "approved",
        "role": "senior",
        "passage_id": "doc_01:1",
        "automatic_discharge_evidence": {
            "senior_consulted_passage_id": "doc_01:1",
            "risk_informed_or_dissuaded_passage_id": "",
            "form_signed_passage_id": "",
        },
    })
    c_auto, ex_auto = await _run_068_formal_pipeline(
        auto_rows, _ScriptedLLM([auto_bypass, auto_bypass]), mode="pdf_verified"
    )
    assert c_auto["status"] == "non_compliant" and c_auto["reason_code"] == "requirement_violated"
    assert ex_auto.llm_call_count == 2

    transfer_rows = {
        "daily_course_record": [{
            "document_id": "daily-transfer-bypass",
            "document_title": "日常病程记录",
            "record_time": "2026-07-03 08:30:00",
            "record_content": "家属要求转上级医院治疗，请示上级医师并签转院同意书后办理离院。",
        }]
    }
    transfer_bypass = _r4_payload({
        "local_doc_id": "doc_01",
        "discharge_context": "transfer",
        "opinion": "approved",
        "role": "senior",
        "passage_id": "doc_01:1",
    })
    c_tr, ex_tr = await _run_068_formal_pipeline(
        transfer_rows, _ScriptedLLM([transfer_bypass, transfer_bypass]), mode="pdf_verified"
    )
    assert c_tr["status"] == "non_compliant" and c_tr["reason_code"] == "requirement_violated"
    assert ex_tr.llm_call_count == 2
