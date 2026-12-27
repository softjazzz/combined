"""纯合成单测与反例回归：覆盖 05-01-03 / 03-01-05 / 04-05-03 / 10-03-01 四组通用根因修复。"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

import pytest

from app.services.luxian_0609 import consultation_disposition_record as disp_mod
from app.services.luxian_0609 import consultation_measure_check as measure_mod
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.decision_reducer import CustomerFinalState
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document import (
    antimicrobial_effect_extraction as eff_mod,
    invasive_procedure_record as inv_mod,
)
from app.services.luxian_0609.extended_document.antimicrobial_family import (
    execute_antimicrobial_family,
)
from app.services.luxian_0609.extended_document.postoperative_family import (
    execute_postoperative_family,
)
from app.services.luxian_0609.native_consultation_episode_execution import (
    execute_luxian_0609_native_consultation_episode_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)


def _ok_usage(content: str) -> dict[str, Any]:
    return {
        "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _build_session(rule_ids: tuple[str, ...], tables: dict[str, list[dict[str, Any]]], *, created_at: str = "2026-09-25T10:00:00+08:00"):
    horizon_dt = created_at.replace("T", " ").split("+")[0]

    def reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        if source_key == "evaluation_context.horizon" and source_key not in tables:
            rows = [{"horizon_datetime": horizon_dt, "horizon_date": horizon_dt[:10]}]
        else:
            rows = tables.get(source_key, [])
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=200,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VISIT",
        source_schema=None,
        created_at=created_at,
        evaluation_as_of_date=created_at[:10],
        row_reader=reader,
    )


# ---------------------------------------------------------------------------
# 1. LX0609-05-01-03: ambiguous-route temporary local order + regimen window
# ---------------------------------------------------------------------------


class _AntimicrobialRouterClient:
    """按输入 schema 路由局部途径核验与疗效评价抽取，记录调用次数。"""

    def __init__(self, *, local_decisions: dict[str, tuple[str, str, str]], effect_decisions: dict[tuple[int, int], tuple[str, str, str, str]]) -> None:
        self.local_decisions = local_decisions
        self.effect_decisions = effect_decisions
        self.local_calls = 0
        self.effect_calls = 0

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        payload = json.loads(prompt.split("\nINPUT_JSON=", 1)[1])
        if "orders" in payload and "documents" in payload:
            self.local_calls += 1
            items = []
            for order in payload["orders"]:
                mode, doc_ref, quote = self.local_decisions.get(order["order_ref"], ("unknown", "", ""))
                items.append({
                    "order_ref": order["order_ref"],
                    "usage_mode": mode,
                    "doc_ref": doc_ref,
                    "quote": quote,
                })
            return _ok_usage(json.dumps({
                "schema_version": eff_mod.LOCAL_ROUTE_SCHEMA_VERSION,
                "items": items,
            }, ensure_ascii=False))
        self.effect_calls += 1
        assertions = []
        for pair in payload["requested_pairs"]:
            key = (pair["row_index"], pair["target_index"])
            estate, sstate, quote, tquote = self.effect_decisions.get(key, ("absent", "absent", "", ""))
            assertions.append({
                "row_index": pair["row_index"],
                "target_index": pair["target_index"],
                "effect_state": estate,
                "safety_state": sstate,
                "quote": quote,
                "target_quote": tquote,
            })
        return _ok_usage(json.dumps({
            "schema_version": eff_mod.SCHEMA_VERSION,
            "assertions": assertions,
        }, ensure_ascii=False))


@pytest.mark.asyncio
async def test_055_ambiguous_route_temp_local_order_excluded_and_regimen_attributed_in_window() -> None:
    """模拟 S08/S03 根因：临时“其它”途径甲硝唑确认为局部灌洗被排除；多药住院中窗内整体方案评价归属当前在用药。"""
    tables = {
        "inpat_registration": [{"admission_datetime": "2026-07-01 08:00:00", "discharge_datetime": "2026-07-12 09:00:00"}],
        "inpat_drug_order": [
            {
                "order_id": "O-IMI",
                "generic_name": "注射用亚胺培南西司他丁钠",
                "drug_apply_method": "静脉滴注",
                "repeat_indicator": "长期",
                "planned_start_datetime": "2026-07-01 10:00:00",
            },
            {
                "order_id": "O-MTZ-1",
                "generic_name": "甲硝唑氯化钠注射液",
                "drug_apply_method": "其它",
                "repeat_indicator": "临时",
                "planned_start_datetime": "2026-07-05 09:00:00",
            },
            {
                "order_id": "O-MTZ-2",
                "generic_name": "甲硝唑氯化钠注射液",
                "drug_apply_method": "其它",
                "repeat_indicator": "临时",
                "planned_start_datetime": "2026-07-07 09:00:00",
            },
            {
                "order_id": "O-VAN",
                "generic_name": "注射用盐酸万古霉素",
                "drug_apply_method": "静脉滴注",
                "repeat_indicator": "长期",
                "planned_start_datetime": "2026-07-05 09:30:00",
            },
        ],
        "senior_course_record": [
            {
                "document_id": "S-0703",
                "record_time": "2026-07-03 11:00:00",
                "record_content": "复查感染指标下降，亚胺培南抗感染有效，继续当前治疗。",
            },
            {
                "document_id": "S-0705",
                "record_time": "2026-07-05 10:15:00",
                "record_content": "拟加用万古霉素联合抗感染，甲硝唑经引流管注入行腹腔灌洗。",
            },
            {
                "document_id": "S-0707",
                "record_time": "2026-07-07 10:10:00",
                "record_content": "患者仍间断发热，复查感染指标仍高，感染控制不佳，继续积极抗感染；再次予以甲硝唑腹腔冲洗。",
            },
        ],
    }
    session = _build_session(("LX0609-05-01-03",), tables, created_at="2026-07-12T09:00:00+08:00")
    client = _AntimicrobialRouterClient(
        local_decisions={
            "O1": ("local_only", "D1", "甲硝唑经引流管注入行腹腔灌洗"),
            "O2": ("local_only", "D2", "再次予以甲硝唑腹腔冲洗"),
        },
        effect_decisions={
            # row 0 = S-0703 (in 亚胺培南 window), target 0 = 亚胺培南
            (0, 0): ("present", "absent", "复查感染指标下降，亚胺培南抗感染有效", "亚胺培南"),
            # row 1 = S-0707 (in 万古霉素 window), target 1 = 万古霉素
            (1, 1): ("regimen", "absent", "患者仍间断发热，复查感染指标仍高，感染控制不佳，继续积极抗感染", ""),
        },
    )
    outcome = await execute_antimicrobial_family(
        rule_ids=("LX0609-05-01-03",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=("LX0609-05-01-03",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert client.local_calls == 1
    assert client.effect_calls == 1
    assert reduced.final_state is CustomerFinalState.COMPLIANT
    assert reduced.reason_code == "requirement_within_threshold"
    facts = dict(outcome.display_facts)["LX0609-05-01-03"]
    assert "甲硝唑" not in facts["antimicrobials"]


@pytest.mark.asyncio
async def test_055_long_term_ambiguous_route_and_bare_continue_stay_non_compliant() -> None:
    """反例：长期医嘱即使途径写“其它”也不触发局部排除（0 局部调用）；窗内仅写继续原方案无疗效评价仍判违规。"""
    tables = {
        "inpat_registration": [{"admission_datetime": "2026-07-01 08:00:00", "discharge_datetime": "2026-07-10 09:00:00"}],
        "inpat_drug_order": [
            {
                "order_id": "O-MTZ-LT",
                "generic_name": "甲硝唑氯化钠注射液",
                "drug_apply_method": "其它",
                "repeat_indicator": "长期",
                "planned_start_datetime": "2026-07-01 09:00:00",
            },
        ],
        "daily_course_record": [
            {
                "document_id": "D-0703",
                "record_time": "2026-07-03 10:00:00",
                "record_content": "治疗上暂无调整，继续当前抗感染方案，甲硝唑继续用。",
            },
        ],
    }
    session = _build_session(("LX0609-05-01-03",), tables, created_at="2026-07-10T09:00:00+08:00")
    client = _AntimicrobialRouterClient(local_decisions={}, effect_decisions={})
    outcome = await execute_antimicrobial_family(
        rule_ids=("LX0609-05-01-03",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=("LX0609-05-01-03",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert client.local_calls == 0
    assert reduced.final_state is CustomerFinalState.NON_COMPLIANT
    assert reduced.reason_code == "threshold_exceeded"


@pytest.mark.asyncio
async def test_055_ungrounded_local_route_quote_fails_closed() -> None:
    """反例：模型返回未落地的局部冲洗引文时，Python 守门拒绝排除该医嘱。"""
    result = await eff_mod.classify_ambiguous_route_local_orders(
        orders=[{
            "order_id": "O1",
            "generic_name": "甲硝唑氯化钠注射液",
            "drug_apply_method": "其它",
            "repeat_indicator": "临时",
            "planned_start_datetime": "2026-07-05 09:00:00",
        }],
        course_rows=[{
            "record_time": "2026-07-05 10:00:00",
            "record_content": "今日加用甲硝唑抗感染治疗。",
        }],
        names_in=lambda r: ("甲硝唑",),
        start_time_of=lambda r: datetime(2026, 7, 5, 9, 0),
        text_of=lambda r: r["record_content"],
        llm_client=_AntimicrobialRouterClient(
            local_decisions={"O1": ("local_only", "D1", "甲硝唑经引流管腹腔冲洗")},
            effect_decisions={},
        ),
    )
    assert result.state == "ready"
    assert result.local_only_order_indexes == ()


# ---------------------------------------------------------------------------
# 2. LX0609-03-01-05: follow-up patient refusal & dependent conditional waiver
# ---------------------------------------------------------------------------


class _DispositionSequenceClient:
    def __init__(self, *payloads: dict[str, Any]) -> None:
        self._payloads = list(payloads)
        self.calls = 0

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        assert self._payloads, "unexpected extra LLM call"
        return _ok_usage(json.dumps(self._payloads.pop(0), ensure_ascii=False))


@pytest.mark.asyncio
async def test_03_01_05_followup_patient_refusal_clears_exam_and_dependent_conditional() -> None:
    """模拟 S22：会诊反馈写进一步沟通胃肠镜，次日上级查房明载患方暂拒绝，主检查与依附条件性疼痛科会诊均免除。"""
    tables = {
        "consultation_record": [
            {
                "document_id": "C-GI",
                "document_title": "请会诊执行记录",
                "record_time": "2026-09-18 18:24:00",
                "record_content": (
                    "消化内科会诊意见：建议行结肠镜检查排除结肠癌可能。"
                    "（患者可请疼痛科会诊，若能耐受无痛，可建议行无痛胃肠镜检查）。"
                    "尊会诊意见执行，与患者及家属进一步沟通胃肠镜检查。医生签名："
                ),
            },
        ],
        "senior_course_record": [
            {
                "document_id": "SR-0919",
                "document_title": "副主任医师查房记录",
                "record_time": "2026-09-19 11:32:00",
                "record_content": "诊疗计划：建议患者进一步完善胃肠镜明确诊断，患者及家属暂拒绝完善胃肠镜。",
            },
        ],
    }
    session = _build_session(("LX0609-03-01-05",), tables, created_at="2026-09-23T16:20:00+08:00")
    client = _DispositionSequenceClient(
        {
            "schema_version": disp_mod.SCHEMA_VERSION + "-opinions",
            "documents": [{
                "ref": "consultation_record-1",
                "scope": "ordinary",
                "suggestion_state": "present",
                "opinion_quotes": [
                    "建议行结肠镜检查排除结肠癌可能。（患者可请疼痛科会诊，若能耐受无痛，可建议行无痛胃肠镜检查）"
                ],
                "feedback_quotes": ["尊会诊意见执行，与患者及家属进一步沟通胃肠镜检查"],
            }],
        },
        {
            "schema_version": disp_mod.SCHEMA_VERSION,
            "documents": [{
                "ref": "consultation_record-1",
                "medications": [],
                "examinations": [{
                    "action_quote": "建议行结肠镜检查排除结肠癌可能",
                    "feedback_quote": "与患者及家属进一步沟通胃肠镜检查",
                    "feedback_kind": "generic",
                    "referent_quote": "",
                }],
                "therapies": [],
                "other_actions": [{
                    "action_quote": "患者可请疼痛科会诊，若能耐受无痛，可建议行无痛胃肠镜检查",
                    "feedback_quote": "",
                    "feedback_kind": "missing",
                    "referent_quote": "",
                }],
            }],
        },
        {
            "schema_version": disp_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
            "items": [
                {
                    "ref": "consultation_record-1",
                    "action_index": 1,
                    "resolution": "patient_refused",
                    "consultation_comm_quote": "与患者及家属进一步沟通胃肠镜检查",
                    "followup_ref": "followup-senior_course_record-1",
                    "refusal_quote": "建议患者进一步完善胃肠镜明确诊断，患者及家属暂拒绝完善胃肠镜",
                },
                {
                    "ref": "consultation_record-1",
                    "action_index": 2,
                    "resolution": "dependent_on_refused",
                    "consultation_comm_quote": "与患者及家属进一步沟通胃肠镜检查",
                    "followup_ref": "followup-senior_course_record-1",
                    "refusal_quote": "患者及家属暂拒绝完善胃肠镜",
                },
            ],
        },
    )
    execution = await execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=("LX0609-03-01-05",),
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VISIT",
        source_schema=None,
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=("LX0609-03-01-05",),
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-03-01-05",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert client.calls == 3
    assert reduced.final_state is CustomerFinalState.COMPLIANT
    assert reduced.reason_code == "requirement_satisfied"
    # 同时绑定会诊执行记录与次日上级查房拒检文书
    assert len(reduced.fact_refs) == 2


@pytest.mark.asyncio
async def test_03_01_05_pure_boilerplate_feedback_skips_followup_and_stays_non_compliant() -> None:
    """反例（保护 S10/S25）：会诊仅写“遵执/遵会诊意见执行”，即使次日病程有拒检也不触发豁免（0 次后续调用）。"""
    tables = {
        "consultation_record": [
            {
                "document_id": "C-1",
                "document_title": "请会诊执行记录",
                "record_time": "2026-09-18 18:24:00",
                "record_content": "消化内科意见：建议行胃肠镜检查。遵会诊意见执行。医生签名：",
            },
        ],
        "senior_course_record": [
            {
                "document_id": "SR-1",
                "document_title": "副主任医师查房记录",
                "record_time": "2026-09-19 11:32:00",
                "record_content": "患者及家属暂拒绝完善胃肠镜。",
            },
        ],
    }
    session = _build_session(("LX0609-03-01-05",), tables)
    client = _DispositionSequenceClient(
        {
            "schema_version": disp_mod.SCHEMA_VERSION + "-opinions",
            "documents": [{
                "ref": "consultation_record-1",
                "scope": "ordinary",
                "suggestion_state": "present",
                "opinion_quotes": ["建议行胃肠镜检查"],
                "feedback_quotes": ["遵会诊意见执行"],
            }],
        },
        {
            "schema_version": disp_mod.SCHEMA_VERSION,
            "documents": [{
                "ref": "consultation_record-1",
                "medications": [],
                "examinations": [{
                    "action_quote": "建议行胃肠镜检查",
                    "feedback_quote": "遵会诊意见执行",
                    "feedback_kind": "generic",
                    "referent_quote": "",
                }],
                "therapies": [],
                "other_actions": [],
            }],
        },
        {
            "schema_version": disp_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
            "items": [{
                "ref": "consultation_record-1",
                "action_index": 1,
                "resolution": "unresolved",
                "consultation_comm_quote": "",
                "followup_ref": "",
                "refusal_quote": "",
            }],
        },
    )
    execution = await execute_luxian_0609_native_consultation_episode_rules(
        rule_ids=("LX0609-03-01-05",),
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VISIT",
        source_schema=None,
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=("LX0609-03-01-05",),
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-03-01-05",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    # #14 B（MEDQC-611 确认口径）：会诊记录仅写“遵会诊意见执行”时仍须核实至出院前后续病程/查房有无具体书面落实
    # （触发第 3 次后续核实调用），无合法具体书面落实时仍判 NON_COMPLIANT。
    assert client.calls == 3
    assert reduced.final_state is CustomerFinalState.NON_COMPLIANT


@pytest.mark.asyncio
async def test_03_01_05_ungrounded_followup_refusal_or_missing_independent_item_stays_non_compliant() -> None:
    """反例：存在其他独立遗漏建议时，即使一项被患方拒绝，整篇会诊仍保持 non_compliant。"""
    doc = {
        "ref": "consultation_record-1",
        "time": "2026-09-18 18:24:00",
        "text": "建议行胃肠镜检查并加用甲药。与患者及家属进一步沟通胃肠镜检查。",
    }
    followup = {
        "ref": "followup-senior_course_record-1",
        "source": "senior_course_record",
        "time": "2026-09-19 11:00:00",
        "text": "患者及家属暂拒绝完善胃肠镜。",
    }
    client = _DispositionSequenceClient(
        {
            "schema_version": disp_mod.SCHEMA_VERSION + "-opinions",
            "documents": [{
                "ref": "consultation_record-1",
                "scope": "ordinary",
                "suggestion_state": "present",
                "opinion_quotes": ["建议行胃肠镜检查并加用甲药"],
                "feedback_quotes": ["与患者及家属进一步沟通胃肠镜检查"],
            }],
        },
        {
            "schema_version": disp_mod.SCHEMA_VERSION,
            "documents": [{
                "ref": "consultation_record-1",
                "medications": [{
                    "action_quote": "加用甲药",
                    "feedback_quote": "",
                    "feedback_kind": "missing",
                    "referent_quote": "",
                }],
                "examinations": [{
                    "action_quote": "建议行胃肠镜检查",
                    "feedback_quote": "与患者及家属进一步沟通胃肠镜检查",
                    "feedback_kind": "generic",
                    "referent_quote": "",
                }],
                "therapies": [],
                "other_actions": [],
            }],
        },
        {
            "schema_version": disp_mod.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
            "items": [
                {
                    "ref": "consultation_record-1",
                    "action_index": 1,
                    "resolution": "unresolved",
                    "consultation_comm_quote": "",
                    "followup_ref": "",
                    "refusal_quote": "",
                },
                {
                    "ref": "consultation_record-1",
                    "action_index": 2,
                    "resolution": "patient_refused",
                    "consultation_comm_quote": "与患者及家属进一步沟通胃肠镜检查",
                    "followup_ref": "followup-senior_course_record-1",
                    "refusal_quote": "患者及家属暂拒绝完善胃肠镜",
                },
            ],
        },
    )
    outcome = await disp_mod.check_disposition_record(
        documents=(doc,),
        llm_client=client,
        followup_documents=(followup,),
    )
    assert outcome.status == "non_compliant"


def test_consultation_measure_check_prompt_covers_invasive_exam_refusal() -> None:
    prompt = measure_mod._prompt(completed=(), candidates_by_ref={}, allowed_refs={}, alias_by_ref={})
    assert "侵入性检查" in prompt
    assert "依附于该主检查的条件性前置建议" in prompt


# ---------------------------------------------------------------------------
# 3. LX0609-04-05-03: deterministic multi-source single surgery without record
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_04_05_03_single_surgery_confirmed_without_surgery_record_is_compliant(monkeypatch) -> None:
    """模拟 S23：缺 surgery_record，但单一麻醉记录 + 安全核查表 + 完整术后首程确定性唯一确证单台手术 -> compliant。"""
    from app.services import material_review as mr_mod

    tables = {
        "surgery_record": [],
        "anesthesia_record": [{
            "document_id": "SURG-APP-1",
            "document_status": "保存",
            "document_title": "麻醉记录",
            "record_content": (
                "手术名称：腹腔镜下阑尾切除术\n手术编码：47.0100\n"
                "手术开始时间：2026-09-10 09:02:00+00:00\n手术结束时间：2026-09-10 09:50:00+00:00"
            ),
        }],
        "surgery_safecheck_record": [{
            "document_id": "SURG-APP-1",
            "document_status": "保存",
            "document_title": "手术安全核查记录",
            "record_content": "手术时间：2026-09-10 09:02:00+00:00\n手术方式：腹腔镜下阑尾切除术",
        }],
        "postsurg_firstcourse_record": [{
            "document_id": "POST-1",
            "document_status": "Save",
            "document_title": "术后首次病程记录",
            "record_time": "2026-09-10 18:12:00",
            "record_content": "手术时间：2026年09月10日 17:02；手术方式：腹腔镜下阑尾切除术；手术经过顺利。",
        }],
    }
    session = _build_session(("LX0609-04-05-03",), tables)
    with mr_mod.material_review():
        outcome = await execute_postoperative_family(
            rule_ids=("LX0609-04-05-03",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=("LX0609-04-05-03",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state is CustomerFinalState.COMPLIANT
    assert reduced.reason_code == "requirement_satisfied"
    assert len(reduced.fact_refs) == 3


@pytest.mark.asyncio
async def test_04_05_03_multi_anesthesia_or_missing_postop_stays_data_gap() -> None:
    """反例（保护 S24/S25）：多台麻醉记录仅 1 份术后首程，或缺术后首程，均严格 fail-closed 保留 data_gap。"""
    from app.services import material_review as mr_mod

    tables_multi = {
        "surgery_record": [],
        "anesthesia_record": [
            {
                "document_id": "A-1",
                "document_status": "保存",
                "record_content": "手术名称：术式甲\n手术开始时间：2026-09-10 08:00:00\n手术结束时间：2026-09-10 09:00:00",
            },
            {
                "document_id": "A-2",
                "document_status": "保存",
                "record_content": "手术名称：术式乙\n手术开始时间：2026-09-12 08:00:00\n手术结束时间：2026-09-12 09:00:00",
            },
        ],
        "surgery_safecheck_record": [
            {"document_id": "A-1", "document_status": "保存", "record_content": "手术方式：术式甲"},
            {"document_id": "A-2", "document_status": "保存", "record_content": "手术方式：术式乙"},
        ],
        "postsurg_firstcourse_record": [{
            "document_id": "P-1",
            "document_status": "Save",
            "record_time": "2026-09-10 10:00:00",
            "record_content": "手术方式：术式甲；术后恢复平稳。",
        }],
    }
    session = _build_session(("LX0609-04-05-03",), tables_multi)
    with mr_mod.material_review():
        outcome = await execute_postoperative_family(
            rule_ids=("LX0609-04-05-03",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=("LX0609-04-05-03",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state is CustomerFinalState.DATA_GAP
    assert reduced.reason_code == "source_empty"


# ---------------------------------------------------------------------------
# 4. LX0609-10-03-01: fast path + LLM modality mapping + death/rescue record
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_10_03_01_exact_catalog_name_fast_path_uses_zero_llm_calls() -> None:
    """结构化快路径：精确命中 92 项目录项时 0 次 LLM 调用。"""
    result = await inv_mod.map_orders_to_invasive_catalog(["血液滤过", "血液透析"], llm_client=None)
    assert result.state == "ready"
    assert result.llm_call_count == 0
    assert [proc.name for _order, proc in result.mapped] == ["血液滤过", "血液透析"]


@pytest.mark.asyncio
async def test_10_03_01_crrt_mapped_and_documented_in_death_record_is_compliant() -> None:
    """模拟 S09：CRRT 医嘱经兜底 LLM 映射至 92 项目录血液滤过，并在死亡/抢救记录中逐字证实已实施 -> compliant。"""
    tables = {
        "inpat_registration": [{"admission_datetime": "2026-07-02 08:00:00", "discharge_datetime": "2026-07-29 14:34:00"}],
        "inpat_nondrug_order": [{
            "order_id": "N-CRRT",
            "order_name": "连续性肾脏替代治疗(hour)",
            "order_type": "治疗",
            "order_status": "新开",
            "planned_start_datetime": "2026-07-29 13:53:10",
        }],
        "death_record": [{
            "document_id": "DEATH-1",
            "record_time": "2026-07-29 17:03:49",
            "record_content": "于13:39患者心率恢复，持续床旁连续性肾脏替代治疗。于13:55暂停连续性肾脏替代治疗。",
        }],
    }
    session = _build_session(("LX0609-10-03-01",), tables, created_at="2026-07-29T17:10:00+08:00")

    class _InvClient:
        def supports_strict_json_schema(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            payload = json.loads(prompt.split("\nINPUT_JSON=", 1)[1])
            if "catalog" in payload:
                c_id = next(c["id"] for c in payload["catalog"] if c["name"] == "血液滤过")
                return _ok_usage(json.dumps({
                    "schema_version": inv_mod.MAPPING_SCHEMA_VERSION,
                    "matches": [{"id": "O001", "catalog": c_id}],
                }, ensure_ascii=False))
            return _ok_usage(json.dumps({
                "schema_version": inv_mod.RECORD_SCHEMA_VERSION,
                "items": [{
                    "id": "P01",
                    "state": "documented",
                    "record": "R01",
                    "quote": "持续床旁连续性肾脏替代治疗",
                }],
            }, ensure_ascii=False))

    outcome = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-10-03-01",),
        decision_rule_ids=("LX0609-10-03-01",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=_InvClient(),
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=("LX0609-10-03-01",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state is CustomerFinalState.COMPLIANT
    assert reduced.reason_code == "requirement_satisfied"
    assert len(reduced.fact_refs) == 2


@pytest.mark.asyncio
async def test_10_03_01_out_of_catalog_procedures_stay_not_applicable_and_over_20_records_supported() -> None:
    """反例（保护 S11/S15）+ S06 容量边界：目录外置管/插管保持 not_applicable；>20 条短记录窗内正常核验。"""
    tables = {
        "inpat_nondrug_order": [
            {"order_id": "N1", "order_name": "超声引导下深静脉置管术(临床)", "order_type": "治疗", "order_status": "新开", "planned_start_datetime": "2026-06-07 16:22:00"},
            {"order_id": "N2", "order_name": "气管插管术", "order_type": "治疗", "order_status": "新开", "planned_start_datetime": "2026-06-07 16:30:00"},
        ],
    }
    session = _build_session(("LX0609-10-03-01",), tables, created_at="2026-06-12T10:00:00+08:00")

    class _EmptyMapClient:
        def supports_strict_json_schema(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            return _ok_usage(json.dumps({"schema_version": inv_mod.MAPPING_SCHEMA_VERSION, "matches": []}))

    outcome = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-10-03-01",),
        decision_rule_ids=("LX0609-10-03-01",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=_EmptyMapClient(),
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=outcome.decisions,
        expected_rule_ids=("LX0609-10-03-01",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state is CustomerFinalState.NOT_APPLICABLE

    # 25 条短病程（超过原 20 条上限）仍可正常送审核验，不误报 candidate_scope_incomplete
    proc = next(item for item in inv_mod.load_invasive_procedure_catalog() if item.name == "血液滤过")
    trigger = inv_mod.ProcedureTrigger(proc, date(2026, 7, 4), ("连续性肾脏替代治疗(hour)",))
    records = [
        {
            "document_id": f"D-{i}",
            "record_time": f"2026-07-05 {i // 2:02d}:{(i % 2) * 30:02d}:00",
            "record_content": "患者昨日已行床旁CRRT治疗。" if i == 24 else f"常规查房记录{i}。",
        }
        for i in range(25)
    ]

    class _RecClient:
        def supports_strict_json_schema(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            return _ok_usage(json.dumps({
                "schema_version": inv_mod.RECORD_SCHEMA_VERSION,
                "items": [{"id": "P01", "state": "documented", "record": "R25", "quote": "患者昨日已行床旁CRRT治疗"}],
            }, ensure_ascii=False))

    rec_res = await inv_mod.check_invasive_procedure_records((trigger,), records, _RecClient())
    assert rec_res.state == "ready"
    assert rec_res.states == ((inv_mod.trigger_key(trigger), "documented"),)


@pytest.mark.unit
def test_antimicrobial_effect_quote_recovers_single_line_wrap_and_blocks_cross_paragraph_splice():
    """EMR 同段硬折行（如“积极抗感\\n染”）可安全还原为逐字原文，但严禁跨空行拼接两段。"""
    from app.services.luxian_0609.extended_document.antimicrobial_effect_extraction import (
        _EffectViolation,
        _assertion,
    )

    body_wrap = "今日复查血小板较少考虑与重症感染有关，积极抗感\n染，继续动态复查。"
    assertion = _assertion(
        {
            "row_index": 0,
            "target_index": 0,
            "effect_state": "regimen",
            "safety_state": "absent",
            "quote": "血小板较少考虑与重症感染有关，积极抗感染，继续动态复查。",
            "target_quote": "",
        },
        [body_wrap],
        [body_wrap],
        ["美罗培南"],
    )
    assert assertion.effect_state == "regimen"
    assert assertion.quote == "血小板较少考虑与重症感染有关，积极抗感\n染，继续动态复查。"
    assert assertion.quote in body_wrap

    body_two_para = "血小板较少考虑与重症感染有关。\n\n继续动态复查。"
    with pytest.raises(_EffectViolation):
        _assertion(
            {
                "row_index": 0,
                "target_index": 0,
                "effect_state": "regimen",
                "safety_state": "absent",
                "quote": "血小板较少考虑与重症感染有关。继续动态复查。",
                "target_quote": "",
            },
            [body_two_para],
            [body_two_para],
            ["美罗培南"],
        )
