"""MEDQC-CONSULT-DISPOSITION-FIX-01: LX0609-03-01-05 Clinical CDM 会诊正文质控适配永久回归。

覆盖范围（严格限定 LX0609-03-01-05，全部采用合成/脱敏数据）：
1. 同步 CDM 合同联合隔离验证（Clinical 单字段 record_content 非空，标题/类别/申请/会诊时间/执行均为空，含 Save 与 删除 状态）。
2. 全部 7 项业务口径：
   - 逐项具体处置措施 -> compliant
   - 明确暂缓/不采纳及合理原因 -> compliant
   - 仅写“遵嘱执行/已执行/我科已执行”且材料充分 -> non_compliant
   - 有明确意见、三类应查材料充分但未记录处置 -> non_compliant
   - 缺必要材料、存在有效会诊医嘱但无会诊记录、或仅申请无意见 -> data_gap
   - 充分确认未发生会诊（或全为非目标/无必回应动作且覆盖已证） -> not_applicable（含适用性回执校验）
   - 仅凭会诊医嘱或治疗医嘱执行状态绝不判 compliant
3. 同一份正文区分会诊申请、会诊意见、申请医生执行反馈。
4. 后续日常病程/上级医师查房交叉核查（具体落实可合规，笼统“我科已执行”拦截保持不合规）。
5. 同次住院多次会诊可靠区分，禁止跨事件借用证据（含时序隔离与同句跨事件碰撞拦截）。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services.luxian_0609 import (
    consultation_disposition_record as consult_rec,
    native_consultation_episode_execution as episode,
)
from app.services.luxian_0609.applicability_receipt import build_applicability_receipt
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.material_review import material_review

RULE_ID = consult_rec.RULE_ID


class _StubLLM:
    def __init__(self, *responses: Any, strict_schema: bool = False) -> None:
        self._responses = list(responses)
        self._strict_schema = strict_schema
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        content = json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else str(item)
        return {
            "content": content,
            "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
        }


def _opinion_payload(*docs: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": f"{consult_rec.SCHEMA_VERSION}-opinions",
        "documents": list(docs),
    }


def _action_payload(*docs: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": consult_rec.SCHEMA_VERSION,
        "documents": list(docs),
    }


def _followup_payload(*items: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": consult_rec.FOLLOWUP_REFUSAL_SCHEMA_VERSION,
        "items": list(items),
    }


def _clinical_consult_row(
    *,
    doc_id: str,
    record_content: str,
    document_status: str | None = None,
    record_time: str | None = None,
    submit_datetime: str | None = None,
    consultation_time: str | None = None,
) -> dict[str, Any]:
    """按 SYNC-CLINICAL-CONSULT-INTEGRATION-AUDIT-01 合同构造 Clinical 同步形态 CDM 行。"""
    return {
        "document_id": doc_id,
        "document_title": None,
        "document_status": document_status,
        "record_time": record_time,
        "record_datetime": None,
        "submit_time": None,
        "submit_datetime": submit_datetime,
        "consultation_id": None,
        "application_id": None,
        "request_time": None,
        "consultation_time": consultation_time,
        "record_content": record_content,
    }


def _cdm_auto_env(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    verified_sources: Sequence[str] = (),
    visit_id: str = "SYN-VIS",
):
    verified = set(verified_sources)
    sources_scope: dict[str, dict[str, Any]] = {}
    all_keys = (
        set(rows_by_source)
        | verified
        | {
            "consultation_record",
            "daily_course_record",
            "senior_course_record",
            "discharge_record",
            "inpat_drug_order",
            "inpat_nondrug_order",
        }
    )
    for key in sorted(all_keys):
        rows = list(rows_by_source.get(key, ()))
        if key in verified:
            sources_scope[key] = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty",
                "coverage": "complete",
                "can_judge_clinical_absence": True,
                "publication": "verified",
            }
        else:
            sources_scope[key] = {
                "protocol": auto_scope.PROTOCOL,
                "status": "available" if rows else "empty_unconfirmed",
                "coverage": "unknown",
                "can_judge_clinical_absence": False,
                "publication": "receipt_unverified",
            }
    state = {
        "tables": {k: list(rows_by_source.get(k, ())) for k in sorted(all_keys)},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": sources_scope,
        },
    }

    def reader(**kw: Any) -> SnapshotSourceRows:
        key = kw["source_key"]
        return SnapshotSourceRows.create(
            source_key=key,
            rows=list(rows_by_source.get(key, ())),
            truncated=False,
            limit_rows=48,
            material_scope=sources_scope[key],
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(RULE_ID,),
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id=visit_id,
        source_schema="cdm",
        created_at="2026-12-20T12:00:00+08:00",
        row_reader=reader,
    )
    return state, session


async def _run_rule(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    verified_sources: Sequence[str] = (),
    llm_client: Any,
    visit_id: str = "SYN-VIS",
):
    state, session = _cdm_auto_env(
        rows_by_source, verified_sources=verified_sources, visit_id=visit_id,
    )
    with material.activate(state), material_review():
        exec_res = await episode.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=(RULE_ID,),
            decision_rule_ids=(RULE_ID,),
            institute_id="SYN-INST",
            patient_id="SYN-PAT",
            visit_id=visit_id,
            source_schema="cdm",
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            llm_client=llm_client,
        )
        reduced, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(RULE_ID,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        finalized = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(exec_res.customer_display_facts).get(RULE_ID),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    return exec_res, reduced, finalized, session


@pytest.mark.asyncio
async def test_030105_clinical_mixed_single_doc_concrete_disposition_compliant() -> None:
    """业务口径1：Clinical 单正文含会诊申请+会诊意见+逐项具体处置措施（无标题/无结构化字段）-> compliant。"""
    body = (
        "申请科室：呼吸内科。病情简介：患者咳嗽伴胸闷3天，目前予氨溴索化痰，请心内科协助评估。"
        "会诊意见：考虑心功能不全可能，1.建议加用呋塞米20mg静脉推注利尿；2.建议完善心脏彩超及BNP检查。"
        "我科处理：已予呋塞米20mg静推利尿，并已预约明日床旁心脏彩超及抽血查BNP。"
    )
    client = _StubLLM(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "present",
            "opinion_quotes": ["1.建议加用呋塞米20mg静脉推注利尿；2.建议完善心脏彩超及BNP检查。"],
            "feedback_quotes": ["我科处理：已予呋塞米20mg静推利尿，并已预约明日床旁心脏彩超及抽血查BNP。"],
        }),
        _action_payload({
            "ref": "consultation_record-1",
            "medications": [{
                "action_quote": "建议加用呋塞米20mg静脉推注利尿",
                "feedback_quote": "已予呋塞米20mg静推利尿",
                "feedback_kind": "performed",
                "referent_quote": "",
            }],
            "examinations": [{
                "action_quote": "建议完善心脏彩超及BNP检查",
                "feedback_quote": "已预约明日床旁心脏彩超及抽血查BNP",
                "feedback_kind": "planned",
                "referent_quote": "",
            }],
            "therapies": [],
            "other_actions": [],
        }),
    )
    rows = {
        "consultation_record": [
            _clinical_consult_row(
                doc_id="CLIN-CON-001",
                record_content=body,
                document_status="Save",
                submit_datetime="2026-12-10 15:30:00",
            )
        ],
    }
    _exec_res, reduced, finalized, _session = await _run_rule(rows, llm_client=client)
    assert reduced.final_state.value == "compliant"
    assert reduced.reason_code == "requirement_satisfied"
    assert "会诊申请" in client.prompts[0] and "我科已执行" in client.prompts[0]
    assert "有对应有效医嘱落实" not in finalized["findings"]


@pytest.mark.asyncio
async def test_030105_clinical_deferral_or_non_adoption_with_reason_compliant() -> None:
    """业务口径2：明确记录暂缓、不采纳及合理临床原因 -> compliant。"""
    body = (
        "申请科室：骨科。会诊目的：请心血管内科协助评估抗凝方案。"
        "会诊意见：建议启动低分子肝素抗凝治疗，并完善下肢静脉超声。"
        "本科室反馈：因患者术后创面仍有明显渗血、出血风险高，暂缓低分子肝素抗凝治疗；已安排今日行下肢静脉超声。"
    )
    client = _StubLLM(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "present",
            "opinion_quotes": ["建议启动低分子肝素抗凝治疗，并完善下肢静脉超声。"],
            "feedback_quotes": ["因患者术后创面仍有明显渗血、出血风险高，暂缓低分子肝素抗凝治疗；已安排今日行下肢静脉超声。"],
        }),
        _action_payload({
            "ref": "consultation_record-1",
            "medications": [{
                "action_quote": "建议启动低分子肝素抗凝治疗",
                "feedback_quote": "因患者术后创面仍有明显渗血、出血风险高，暂缓低分子肝素抗凝治疗",
                "feedback_kind": "declined",
                "referent_quote": "",
            }],
            "examinations": [{
                "action_quote": "完善下肢静脉超声",
                "feedback_quote": "已安排今日行下肢静脉超声",
                "feedback_kind": "planned",
                "referent_quote": "",
            }],
            "therapies": [],
            "other_actions": [],
        }),
    )
    rows = {"consultation_record": [_clinical_consult_row(doc_id="CLIN-CON-002", record_content=body)]}
    _exec_res, reduced, _finalized, _session = await _run_rule(rows, llm_client=client)
    assert reduced.final_state.value == "compliant"
    assert reduced.reason_code == "requirement_satisfied"


@pytest.mark.asyncio
@pytest.mark.parametrize("generic_tail", ["遵嘱执行。", "已执行。", "我科已执行。"])
async def test_030105_clinical_mixed_generic_wording_with_sufficient_materials_non_compliant(
    generic_tail: str,
) -> None:
    """业务口径3 & 7：混合正文仅写“遵嘱执行/已执行/我科已执行”且材料充分 -> non_compliant；即使医嘱已执行也不判合规。"""
    body = (
        f"申请科室：神经内科。病情简介：反复发热，请感染科会诊。"
        f"会诊意见：建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染，3日后复查血常规及CRP。{generic_tail}"
    )
    client = _StubLLM(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "present",
            "opinion_quotes": ["建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染，3日后复查血常规及CRP。"],
            "feedback_quotes": [generic_tail],
        }),
        _action_payload({
            "ref": "consultation_record-1",
            "medications": [{
                "action_quote": "建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染",
                "feedback_quote": generic_tail,
                "feedback_kind": "generic",
                "referent_quote": "",
                "gap_reason": "仅写笼统执行表述，未说明具体用药处置",
            }],
            "examinations": [{
                "action_quote": "3日后复查血常规及CRP",
                "feedback_quote": generic_tail,
                "feedback_kind": "generic",
                "referent_quote": "",
                "gap_reason": "仅写笼统执行表述，未说明复查安排",
            }],
            "therapies": [],
            "other_actions": [],
        }),
        _followup_payload(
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
                "resolution": "unresolved",
                "consultation_comm_quote": "",
                "followup_ref": "",
                "refusal_quote": "",
            },
        ),
    )
    rows = {
        "consultation_record": [
            _clinical_consult_row(
                doc_id="CLIN-CON-003",
                record_content=body,
                submit_datetime="2026-12-10 10:00:00",
            )
        ],
        "daily_course_record": [{
            "document_id": "DAY-1",
            "document_title": "日常病程记录",
            "submit_datetime": "2026-12-11 09:00:00",
            "record_content": "患者今日精神尚可，继续目前治疗观察。",
        }],
        "senior_course_record": [{
            "document_id": "SEN-1",
            "document_title": "上级医师查房记录",
            "submit_datetime": "2026-12-11 10:00:00",
            "record_content": "副主任医师查房：目前病情平稳，注意观察体温变化。",
        }],
        # 即使住院会诊医嘱与抗菌药医嘱均为“执行”状态，绝不得判合规。
        "inpat_nondrug_order": [{
            "order_id": "ORD-C1",
            "order_name": "普通会诊（感染科）",
            "order_status": "执行",
            "start_time": "2026-12-10 09:00:00",
        }],
        "inpat_drug_order": [{
            "order_id": "ORD-D1",
            "generic_name": "头孢哌酮舒巴坦钠",
            "order_status": "执行",
            "start_time": "2026-12-10 11:00:00",
        }],
    }
    _exec_res, reduced, _finalized, _session = await _run_rule(
        rows,
        verified_sources=("consultation_record", "daily_course_record", "senior_course_record"),
        llm_client=client,
    )
    assert reduced.final_state.value == "non_compliant"
    assert reduced.reason_code == "requirement_violated"


@pytest.mark.asyncio
async def test_030105_missing_disposition_requires_three_source_coverage_proof() -> None:
    """业务口径4 & 5：有明确意见但未记录处置——三源覆盖充分判 non_compliant；缺病程覆盖证明判 data_gap。"""
    body = (
        "申请科室：消化内科。会诊目的：请呼吸科协助诊治肺部感染。"
        "会诊意见：建议完善痰培养及药敏检查，加用莫西沙星0.4g qd静滴。"
    )
    base_rows = {
        "consultation_record": [
            _clinical_consult_row(
                doc_id="CLIN-CON-004",
                record_content=body,
                submit_datetime="2026-12-10 14:00:00",
            )
        ],
        "daily_course_record": [{
            "document_id": "DAY-2",
            "document_title": "日常病程记录",
            "submit_datetime": "2026-12-11 09:00:00",
            "record_content": "患者今日一般情况可，睡眠尚可。",
        }],
        "senior_course_record": [],
    }

    def make_client():
        return _StubLLM(
            _opinion_payload({
                "ref": "consultation_record-1",
                "scope": "ordinary",
                "suggestion_state": "present",
                "opinion_quotes": ["建议完善痰培养及药敏检查，加用莫西沙星0.4g qd静滴。"],
                "feedback_quotes": [],
            }),
            _action_payload({
                "ref": "consultation_record-1",
                "medications": [{
                    "action_quote": "加用莫西沙星0.4g qd静滴",
                    "feedback_quote": "",
                    "feedback_kind": "missing",
                    "referent_quote": "",
                    "gap_reason": "未记录莫西沙星用药处置情况",
                }],
                "examinations": [{
                    "action_quote": "建议完善痰培养及药敏检查",
                    "feedback_quote": "",
                    "feedback_kind": "missing",
                    "referent_quote": "",
                    "gap_reason": "未记录痰培养检查安排",
                }],
                "therapies": [],
                "other_actions": [],
            }),
            _followup_payload(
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
                    "resolution": "unresolved",
                    "consultation_comm_quote": "",
                    "followup_ref": "",
                    "refusal_quote": "",
                },
            ),
        )

    # 1) 三类应查材料均具备完整覆盖证明 -> non_compliant
    _exec1, reduced_proven, _fin1, _sess1 = await _run_rule(
        base_rows,
        verified_sources=("consultation_record", "daily_course_record", "senior_course_record"),
        llm_client=make_client(),
    )
    assert reduced_proven.final_state.value == "non_compliant"
    assert reduced_proven.reason_code == "requirement_violated"

    # 2) 仅 consultation_record 有覆盖证明，但 senior_course_record 未证明覆盖 -> data_gap（fail-closed）
    _exec2, reduced_unproven, _fin2, _sess2 = await _run_rule(
        base_rows,
        verified_sources=("consultation_record", "daily_course_record"),
        llm_client=make_client(),
    )
    assert reduced_unproven.final_state.value == "data_gap"
    assert reduced_unproven.reason_code == "source_readiness_unproven"


@pytest.mark.asyncio
async def test_030105_followup_course_concrete_passes_while_generic_wo_ke_blocked() -> None:
    """后续病程/查房交叉核查：具体书面落实判 compliant；后续病程仅写“我科已执行”被硬拦截保持 non_compliant。"""
    body = "申请：请内分泌科会诊。会诊意见：建议加用甘精胰岛素10U睡前皮下注射并监测空腹血糖。我科已执行。"
    base_rows = {
        "consultation_record": [
            _clinical_consult_row(
                doc_id="CLIN-CON-005",
                record_content=body,
                consultation_time="2026-12-10 15:00:00",
            )
        ],
    }

    # A) 后续上级查房具体写明处置 -> compliant
    concrete_rows = {
        **base_rows,
        "senior_course_record": [{
            "document_id": "SEN-OK",
            "document_title": "主任医师查房记录",
            "submit_datetime": "2026-12-11 08:30:00",
            "record_content": "内分泌科会诊后，我科已于昨晚开始予甘精胰岛素10U睡前皮下注射，并已开立每日空腹指尖血糖监测。",
        }],
    }
    concrete_client = _StubLLM(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "present",
            "opinion_quotes": ["建议加用甘精胰岛素10U睡前皮下注射并监测空腹血糖。"],
            "feedback_quotes": ["我科已执行。"],
        }),
        _action_payload({
            "ref": "consultation_record-1",
            "medications": [{
                "action_quote": "建议加用甘精胰岛素10U睡前皮下注射",
                "feedback_quote": "我科已执行。",
                "feedback_kind": "generic",
                "referent_quote": "",
            }],
            "examinations": [{
                "action_quote": "监测空腹血糖",
                "feedback_quote": "我科已执行。",
                "feedback_kind": "generic",
                "referent_quote": "",
            }],
            "therapies": [],
            "other_actions": [],
        }),
        _followup_payload(
            {
                "ref": "consultation_record-1",
                "action_index": 1,
                "resolution": "concrete_disposition_documented",
                "consultation_comm_quote": "",
                "followup_ref": "followup-senior_course_record-1",
                "refusal_quote": "我科已于昨晚开始予甘精胰岛素10U睡前皮下注射",
            },
            {
                "ref": "consultation_record-1",
                "action_index": 2,
                "resolution": "concrete_disposition_documented",
                "consultation_comm_quote": "",
                "followup_ref": "followup-senior_course_record-1",
                "refusal_quote": "已开立每日空腹指尖血糖监测",
            },
        ),
    )
    _e1, r1, _f1, _s1 = await _run_rule(
        concrete_rows,
        verified_sources=("consultation_record", "daily_course_record", "senior_course_record"),
        llm_client=concrete_client,
    )
    assert r1.final_state.value == "compliant"

    # B) 后续日常病程仅写“我科已执行”，即便模型误标 concrete_disposition_documented，仍被硬边界拦截保持 non_compliant
    hollow_rows = {
        **base_rows,
        "daily_course_record": [{
            "document_id": "DAY-HOLLOW",
            "document_title": "日常病程记录",
            "submit_datetime": "2026-12-11 08:30:00",
            "record_content": "我科已执行。",
        }],
    }
    hollow_followup = _followup_payload(
        {
            "ref": "consultation_record-1",
            "action_index": 1,
            "resolution": "concrete_disposition_documented",
            "consultation_comm_quote": "",
            "followup_ref": "followup-daily_course_record-1",
            "refusal_quote": "我科已执行。",
        },
        {
            "ref": "consultation_record-1",
            "action_index": 2,
            "resolution": "concrete_disposition_documented",
            "consultation_comm_quote": "",
            "followup_ref": "followup-daily_course_record-1",
            "refusal_quote": "我科已执行。",
        },
    )

    class _HollowStub(_StubLLM):
        async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
            self.prompts.append(prompt)
            if consult_rec.FOLLOWUP_REFUSAL_SCHEMA_VERSION in prompt:
                payload = hollow_followup
            else:
                payload = self._responses.pop(0)
            return {
                "content": json.dumps(payload, ensure_ascii=False),
                "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
            }

    hollow_client = _HollowStub(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "present",
            "opinion_quotes": ["建议加用甘精胰岛素10U睡前皮下注射并监测空腹血糖。"],
            "feedback_quotes": ["我科已执行。"],
        }),
        _action_payload({
            "ref": "consultation_record-1",
            "medications": [{
                "action_quote": "建议加用甘精胰岛素10U睡前皮下注射",
                "feedback_quote": "我科已执行。",
                "feedback_kind": "generic",
                "referent_quote": "",
            }],
            "examinations": [{
                "action_quote": "监测空腹血糖",
                "feedback_quote": "我科已执行。",
                "feedback_kind": "generic",
                "referent_quote": "",
            }],
            "therapies": [],
            "other_actions": [],
        }),
    )
    _e2, r2, _f2, _s2 = await _run_rule(
        hollow_rows,
        verified_sources=("consultation_record", "daily_course_record", "senior_course_record"),
        llm_client=hollow_client,
    )
    assert r2.final_state.value == "non_compliant"


@pytest.mark.asyncio
async def test_030105_multi_consultation_forbids_cross_event_borrowing() -> None:
    """多次会诊隔离：禁止跨会诊事件借用同一后续病程引文，且按时序隔离早于第二次会诊的病程。"""
    doc1 = _clinical_consult_row(
        doc_id="CLIN-M1",
        record_content="申请：请心内科会诊。会诊意见：建议完善心脏彩超检查。",
        submit_datetime=None,
    )
    doc2 = _clinical_consult_row(
        doc_id="CLIN-M2",
        record_content="申请：再次请心内科会诊。会诊意见：建议复查心脏彩超评估射血分数。",
        submit_datetime=None,
    )
    followup = {
        "document_id": "DAY-M1",
        "document_title": "日常病程记录",
        "submit_datetime": "2026-12-12 09:00:00",
        "record_content": "心内科会诊后，今日已完成心脏彩超检查。",
    }
    # 模型试图把同一句“今日已完成心脏彩超检查”同时用于消解两次不同会诊 -> 碰撞拦截，禁止借用！
    client = _StubLLM(
        _opinion_payload(
            {
                "ref": "consultation_record-1",
                "scope": "ordinary",
                "suggestion_state": "present",
                "opinion_quotes": ["建议完善心脏彩超检查。"],
                "feedback_quotes": [],
            },
            {
                "ref": "consultation_record-2",
                "scope": "ordinary",
                "suggestion_state": "present",
                "opinion_quotes": ["建议复查心脏彩超评估射血分数。"],
                "feedback_quotes": [],
            },
        ),
        _action_payload(
            {
                "ref": "consultation_record-1",
                "medications": [],
                "examinations": [{
                    "action_quote": "建议完善心脏彩超检查",
                    "feedback_quote": "",
                    "feedback_kind": "missing",
                    "referent_quote": "",
                }],
                "therapies": [],
                "other_actions": [],
            },
            {
                "ref": "consultation_record-2",
                "medications": [],
                "examinations": [{
                    "action_quote": "建议复查心脏彩超评估射血分数",
                    "feedback_quote": "",
                    "feedback_kind": "missing",
                    "referent_quote": "",
                }],
                "therapies": [],
                "other_actions": [],
            },
        ),
        _followup_payload(
            {
                "ref": "consultation_record-1",
                "action_index": 1,
                "resolution": "concrete_disposition_documented",
                "consultation_comm_quote": "",
                "followup_ref": "followup-daily_course_record-1",
                "refusal_quote": "今日已完成心脏彩超检查",
            },
            {
                "ref": "consultation_record-2",
                "action_index": 1,
                "resolution": "concrete_disposition_documented",
                "consultation_comm_quote": "",
                "followup_ref": "followup-daily_course_record-1",
                "refusal_quote": "今日已完成心脏彩超检查",
            },
        ),
    )
    rows = {
        "consultation_record": [doc1, doc2],
        "daily_course_record": [followup],
        "senior_course_record": [],
    }
    exec_res, reduced, _fin, _sess = await _run_rule(
        rows,
        verified_sources=("consultation_record", "daily_course_record", "senior_course_record"),
        llm_client=client,
    )
    assert reduced.final_state.value == "non_compliant"
    assert dict(exec_res.customer_display_facts)[RULE_ID]["unspecific_document_count"] == 2
    assert '"multi_consultation_stay":true' in client.prompts[2]
    assert '"time_unproven":true' in client.prompts[2]


@pytest.mark.asyncio
async def test_030105_multi_consultation_temporal_isolation_keeps_second_event_defect() -> None:
    """带时间锚点的多次会诊：早于第二次会诊的病程绝不得进入第二次会诊的 allowed_followup_refs。"""
    doc1 = _clinical_consult_row(
        doc_id="CLIN-T1",
        record_content="申请：请心内科会诊。会诊意见：建议完善心脏彩超。",
        consultation_time="2026-12-10 10:00:00",
    )
    doc2 = _clinical_consult_row(
        doc_id="CLIN-T2",
        record_content="申请：请呼吸科会诊。会诊意见：建议完善胸部CT检查。",
        consultation_time="2026-12-14 10:00:00",
    )
    day11 = {
        "document_id": "DAY-11",
        "document_title": "日常病程记录",
        "submit_datetime": "2026-12-11 09:00:00",
        "record_content": "心内科会诊后已完成心脏彩超；此前已行胸部CT。",
    }
    client = _StubLLM(
        _opinion_payload(
            {
                "ref": "consultation_record-1",
                "scope": "ordinary",
                "suggestion_state": "present",
                "opinion_quotes": ["建议完善心脏彩超。"],
                "feedback_quotes": [],
            },
            {
                "ref": "consultation_record-2",
                "scope": "ordinary",
                "suggestion_state": "present",
                "opinion_quotes": ["建议完善胸部CT检查。"],
                "feedback_quotes": [],
            },
        ),
        _action_payload(
            {
                "ref": "consultation_record-1",
                "medications": [],
                "examinations": [{
                    "action_quote": "建议完善心脏彩超",
                    "feedback_quote": "",
                    "feedback_kind": "missing",
                    "referent_quote": "",
                }],
                "therapies": [],
                "other_actions": [],
            },
            {
                "ref": "consultation_record-2",
                "medications": [],
                "examinations": [{
                    "action_quote": "建议完善胸部CT检查",
                    "feedback_quote": "",
                    "feedback_kind": "missing",
                    "referent_quote": "",
                }],
                "therapies": [],
                "other_actions": [],
            },
        ),
        # 仅 consultation_record-1 拥有 allowed_followup_refs=[day11]，consultation_record-2 无后续病程
        _followup_payload({
            "ref": "consultation_record-1",
            "action_index": 1,
            "resolution": "concrete_disposition_documented",
            "consultation_comm_quote": "",
            "followup_ref": "followup-daily_course_record-1",
            "refusal_quote": "心内科会诊后已完成心脏彩超",
        }),
    )
    rows = {
        "consultation_record": [doc1, doc2],
        "daily_course_record": [day11],
        "senior_course_record": [],
    }
    exec_res, reduced, _fin, _sess = await _run_rule(
        rows,
        verified_sources=("consultation_record", "daily_course_record", "senior_course_record"),
        llm_client=client,
    )
    assert reduced.final_state.value == "non_compliant"
    assert dict(exec_res.customer_display_facts)[RULE_ID]["unspecific_document_count"] == 1
    assert "consultation_record-2" not in client.prompts[2]


@pytest.mark.asyncio
async def test_030105_no_consultation_boundaries_and_applicability_receipt() -> None:
    """业务口径5 & 6：未证明空表/存在有效会诊医嘱 -> data_gap；双源覆盖充分且无有效会诊医嘱 -> not_applicable。"""
    empty_client = _StubLLM()

    # 1) 零会诊记录 + 覆盖未证明 -> data_gap (source_empty)
    _e1, r1, _f1, _s1 = await _run_rule(
        {"consultation_record": [], "inpat_nondrug_order": []},
        verified_sources=(),
        llm_client=empty_client,
    )
    assert r1.final_state.value == "data_gap"
    assert r1.reason_code == "source_empty"

    # 2) 零会诊记录（即使覆盖已证明）+ 存在有效会诊医嘱 -> 绝不误判不适用，保持 data_gap
    _e2, r2, _f2, _s2 = await _run_rule(
        {
            "consultation_record": [],
            "inpat_nondrug_order": [{
                "order_id": "ORD-C9",
                "order_name": "普通会诊（心内科）",
                "order_status": "执行",
                "start_time": "2026-12-10 09:00:00",
            }],
        },
        verified_sources=("consultation_record", "inpat_nondrug_order"),
        llm_client=empty_client,
    )
    assert r2.final_state.value == "data_gap"
    assert r2.reason_code == "source_empty"

    # 3) 零会诊记录 + 双源覆盖均已证明 + 仅含普通护理医嘱与已撤销会诊医嘱 -> not_applicable 且回执合法
    _e3, r3, _f3, s3 = await _run_rule(
        {
            "consultation_record": [],
            "inpat_nondrug_order": [
                {"order_id": "ORD-N1", "order_name": "一级护理", "order_status": "执行"},
                {
                    "order_id": "ORD-C-REVOKED",
                    "order_name": "普通会诊（消化科）",
                    "order_status": "撤销",
                    "canceled_datetime": "2026-12-10 09:30:00",
                },
            ],
        },
        verified_sources=("consultation_record", "inpat_nondrug_order"),
        llm_client=empty_client,
    )
    assert r3.final_state.value == "not_applicable"
    assert r3.reason_code == "trigger_absent_complete"
    receipt = build_applicability_receipt(
        decision=r3, snapshot=s3.snapshot, materials=s3.materials,
    )
    assert receipt["status"] == "not_applicable"

    # 4) 有会诊文书但全部经 LLM 判定为无必回应动作（no_action）且覆盖已证 -> not_applicable
    no_action_client = _StubLLM(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "no_action",
            "opinion_quotes": [],
            "feedback_quotes": [],
        })
    )
    _e4, r4, _f4, s4 = await _run_rule(
        {
            "consultation_record": [
                _clinical_consult_row(
                    doc_id="CLIN-NOACT",
                    record_content="请眼科会诊。会诊意见：眼底未见明显异常，我科暂无特殊处理，随诊。",
                )
            ]
        },
        verified_sources=("consultation_record",),
        llm_client=no_action_client,
    )
    assert r4.final_state.value == "not_applicable"
    receipt4 = build_applicability_receipt(
        decision=r4, snapshot=s4.snapshot, materials=s4.materials,
    )
    assert receipt4["status"] == "not_applicable"


@pytest.mark.asyncio
async def test_030105_deleted_status_and_request_only_rows_fail_closed() -> None:
    """现场 235 条中的删除状态行（2条）与仅申请无意见行（1条）必须 fail-closed，不得误判合规或不适用。"""
    # 1) 含 document_status='删除' 的会诊行 -> usable_documents 拦截，即使同住院另有合规行也不放行合规/不适用
    rows_deleted = {
        "consultation_record": [
            _clinical_consult_row(
                doc_id="CLIN-DEL-1",
                record_content="请呼吸科会诊。会诊意见：建议复查胸部CT。",
                document_status="删除",
            )
        ],
    }
    _e1, r1, _f1, _s1 = await _run_rule(
        rows_deleted,
        verified_sources=("consultation_record", "inpat_nondrug_order"),
        llm_client=_StubLLM(),
    )
    assert r1.final_state.value == "data_gap"
    assert r1.reason_code == "required_field_missing"

    # 2) 仅申请无会诊意见（APPLICATION_ONLY）-> unavailable -> data_gap
    req_only_client = _StubLLM(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "unavailable",
            "opinion_quotes": [],
            "feedback_quotes": [],
        })
    )
    _e2, r2, _f2, _s2 = await _run_rule(
        {
            "consultation_record": [
                _clinical_consult_row(
                    doc_id="CLIN-REQ-ONLY",
                    record_content="申请科室：内科。会诊目的：请心内科协助诊治胸痛原因。",
                )
            ]
        },
        verified_sources=("consultation_record", "daily_course_record", "senior_course_record"),
        llm_client=req_only_client,
    )
    assert r2.final_state.value == "data_gap"
    assert r2.reason_code == "semantic_extraction_unresolved"


def test_030105_sync_cdm_contract_sql_read_roundtrip(monkeypatch) -> None:
    """与同步合同联合隔离验证：真实 SQLite CDM 表按 Clinical 同步列形态落库 -> source_evidence_reader 正式读取冻结。"""
    from sqlalchemy import create_engine, text
    from app.services.bundles import assembly
    from app.services.luxian_0609 import source_evidence_reader as reader

    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(text("""
            CREATE TABLE consultation_record (
                institute_id TEXT NOT NULL,
                patient_id TEXT NOT NULL,
                visit_id TEXT NOT NULL,
                document_id TEXT NOT NULL,
                document_title TEXT,
                document_status TEXT,
                submitter TEXT,
                submitter_id TEXT,
                submit_datetime TEXT,
                last_modifier TEXT,
                last_modifier_id TEXT,
                last_modified_datetime TEXT,
                update_time TEXT,
                request_time TEXT,
                consultation_time TEXT,
                record_time TEXT,
                record_content TEXT
            )
        """))
        conn.execute(text("""
            INSERT INTO consultation_record (
                institute_id, patient_id, visit_id, document_id,
                document_title, document_status, submit_datetime, record_content
            ) VALUES
            ('I1', 'P1', 'V1', 'CLIN-DOC-1', NULL, 'Save', '2026-12-10 15:00:00',
             '申请科室：内科。请心内科会诊。会诊意见：建议加用阿司匹林100mg qd。我科已执行。'),
            ('I1', 'P1', 'V1', 'CLIN-DOC-2', NULL, '删除', '2026-12-10 16:00:00',
             '已删除测试会诊记录')
        """))

    monkeypatch.setattr(reader, "_case_source_schema", lambda **_kw: "main")
    monkeypatch.setattr(assembly, "_source_engine", lambda _schema: eng)
    monkeypatch.setattr(
        assembly,
        "_get_table_columns",
        lambda _schema, _table: (
            "institute_id", "patient_id", "visit_id", "document_id",
            "document_title", "document_status", "submitter", "submitter_id",
            "submit_datetime", "last_modifier", "last_modifier_id",
            "last_modified_datetime", "update_time", "request_time",
            "consultation_time", "record_time", "record_content",
        ),
    )
    monkeypatch.setattr(assembly, "_qualified_table", lambda _schema, table: f'"{table}"')
    monkeypatch.setattr(reader, "_material_document_filter", lambda **_kw: ("", {}))

    snap = reader.read_luxian_0609_snapshot_source_rows(
        source_key="consultation_record",
        institute_id="I1",
        patient_id="P1",
        visit_id="V1",
        source_schema="main",
    )
    assert snap.source_key == "consultation_record"
    assert snap.truncated is False
    assert len(snap.rows) == 2
    by_id = {row["document_id"]: row for row in snap.rows}
    assert by_id["CLIN-DOC-1"]["document_title"] is None
    assert by_id["CLIN-DOC-1"]["document_status"] == "Save"
    assert by_id["CLIN-DOC-1"]["submit_datetime"] == "2026-12-10 15:00:00"
    assert "阿司匹林100mg qd" in by_id["CLIN-DOC-1"]["record_content"]
    assert by_id["CLIN-DOC-2"]["document_status"] == "删除"


@pytest.mark.asyncio
@pytest.mark.parametrize("generic_tail", ["我科已执行。", "遵嘱执行。", "已执行。"])
async def test_030105_r2_clinical_shape_generic_feedback_non_compliant_without_three_source_proof(
    generic_tail: str,
) -> None:
    """R2-1：现场 Clinical 形态（record_time 有值，title/status/submit_time/consultation_time 均为空），
    单篇完整文书仅写笼统反馈且后续病程未补足时，不强制依赖三来源全局完整性证明即可判 non_compliant；
    若后续病程补足具体措施或合理暂缓，仍保留补足机制判 compliant。
    """
    body = (
        "申请科室：神经内科。病情简介：反复发热，请感染科会诊。"
        f"会诊意见：建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染，3日后复查血常规及CRP。{generic_tail}"
    )
    consult_row = _clinical_consult_row(
        doc_id="CLIN-R2-GEN",
        record_content=body,
        record_time="2026-12-10 10:00:00",
        document_status=None,
        submit_datetime=None,
        consultation_time=None,
    )
    rows_unfilled = {
        "consultation_record": [consult_row],
        "daily_course_record": [{
            "document_id": "DAY-R2-1",
            "document_title": "日常病程记录",
            "record_time": "2026-12-11 09:00:00",
            "record_content": "患者今日精神尚可，继续目前治疗观察。",
        }],
        "senior_course_record": [],
    }
    client_unfilled = _StubLLM(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "present",
            "opinion_quotes": ["建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染，3日后复查血常规及CRP。"],
            "feedback_quotes": [generic_tail],
        }),
        _action_payload({
            "ref": "consultation_record-1",
            "medications": [{
                "action_quote": "建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染",
                "feedback_quote": generic_tail,
                "feedback_kind": "generic",
                "referent_quote": "",
            }],
            "examinations": [{
                "action_quote": "3日后复查血常规及CRP",
                "feedback_quote": generic_tail,
                "feedback_kind": "generic",
                "referent_quote": "",
            }],
            "therapies": [],
            "other_actions": [],
        }),
        _followup_payload(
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
                "resolution": "unresolved",
                "consultation_comm_quote": "",
                "followup_ref": "",
                "refusal_quote": "",
            },
        ),
    )
    # 关键：verified_sources=()（无三源全局完整性证明），仍依据文书自身明确缺陷判 non_compliant
    _e1, r1, f1, _s1 = await _run_rule(
        rows_unfilled,
        verified_sources=(),
        llm_client=client_unfilled,
    )
    assert r1.final_state.value == "non_compliant"
    assert r1.reason_code == "requirement_violated"
    assert f1["business_status_code"] == "S02"

    # 后续上级查房补足具体处置及合理暂缓原因 -> 仍保留补足机制判 compliant
    rows_filled = {
        "consultation_record": [consult_row],
        "daily_course_record": [],
        "senior_course_record": [{
            "document_id": "SEN-R2-OK",
            "document_title": "上级医师查房记录",
            "record_time": "2026-12-11 08:30:00",
            "record_content": (
                "已落实感染科会诊意见，予头孢哌酮舒巴坦钠3g q8h静滴抗感染，"
                "并已开立3日后复查血常规及CRP计划。"
            ),
        }],
    }
    client_filled = _StubLLM(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "present",
            "opinion_quotes": ["建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染，3日后复查血常规及CRP。"],
            "feedback_quotes": [generic_tail],
        }),
        _action_payload({
            "ref": "consultation_record-1",
            "medications": [{
                "action_quote": "建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染",
                "feedback_quote": generic_tail,
                "feedback_kind": "generic",
                "referent_quote": "",
            }],
            "examinations": [{
                "action_quote": "3日后复查血常规及CRP",
                "feedback_quote": generic_tail,
                "feedback_kind": "generic",
                "referent_quote": "",
            }],
            "therapies": [],
            "other_actions": [],
        }),
        _followup_payload(
            {
                "ref": "consultation_record-1",
                "action_index": 1,
                "resolution": "concrete_disposition_documented",
                "consultation_comm_quote": "",
                "followup_ref": "followup-senior_course_record-1",
                "refusal_quote": "予头孢哌酮舒巴坦钠3g q8h静滴抗感染",
            },
            {
                "ref": "consultation_record-1",
                "action_index": 2,
                "resolution": "concrete_disposition_documented",
                "consultation_comm_quote": "",
                "followup_ref": "followup-senior_course_record-1",
                "refusal_quote": "已开立3日后复查血常规及CRP计划",
            },
        ),
    )
    _e2, r2, f2, _s2 = await _run_rule(
        rows_filled,
        verified_sources=(),
        llm_client=client_filled,
        visit_id="SYN-VIS-R2-FILLED",
    )
    assert r2.final_state.value == "compliant"
    assert f2["business_status_code"] == "S01"


@pytest.mark.asyncio
@pytest.mark.parametrize("guard_case", ["truncated_sibling", "missing_identity", "unquoted_middle", "action_unknown_conflict"])
async def test_030105_r2_generic_feedback_preserves_truncation_identity_and_conflict_guards(
    guard_case: str,
) -> None:
    """R2-1 安全保护：文书截断、身份不明、中间遗漏具体处置正文或同文书动作冲突时，绝不越权判不合规。"""
    middle = "我科已加用头孢哌酮舒巴坦钠3g q8h静滴。" if guard_case == "unquoted_middle" else ""
    body = (
        "申请科室：神经内科。请感染科会诊。"
        f"会诊意见：建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染，3日后复查CRP。{middle}我科已执行。"
    )
    doc_id = "" if guard_case == "missing_identity" else "CLIN-R2-GUARD"
    consult_rows = [
        _clinical_consult_row(
            doc_id=doc_id,
            record_content=body,
            record_time="2026-12-10 10:00:00",
        )
    ]
    if guard_case == "truncated_sibling":
        consult_rows.append(
            _clinical_consult_row(
                doc_id="CLIN-R2-TRUNC",
                record_content="另一篇会诊记录[截断]",
                record_time="2026-12-10 11:00:00",
            )
        )
    exam_kind = "unknown" if guard_case == "action_unknown_conflict" else "generic"
    client = _StubLLM(
        _opinion_payload({
            "ref": "consultation_record-1",
            "scope": "ordinary",
            "suggestion_state": "present",
            "opinion_quotes": ["建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染，3日后复查CRP。"],
            "feedback_quotes": ["我科已执行。"],
        }),
        _action_payload({
            "ref": "consultation_record-1",
            "medications": [{
                "action_quote": "建议加用头孢哌酮舒巴坦钠3g q8h静滴抗感染",
                "feedback_quote": "我科已执行。",
                "feedback_kind": "generic",
                "referent_quote": "",
            }],
            "examinations": [{
                "action_quote": "3日后复查CRP",
                "feedback_quote": "我科已执行。" if exam_kind == "generic" else "",
                "feedback_kind": exam_kind,
                "referent_quote": "",
            }],
            "therapies": [],
            "other_actions": [],
        }),
    )
    _exec, reduced, _fin, _sess = await _run_rule(
        {"consultation_record": consult_rows},
        verified_sources=(),
        llm_client=client,
    )
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "source_readiness_unproven"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order_row", "expected_state", "expected_reason"),
    [
        # 未明确撤销/否定词/未执行/待执行/未知/冲突状态 -> 绝不得排除，保持 data_gap
        ({"order_id": "O1", "order_name": "普通会诊（心内科）", "order_status": "执行"}, "data_gap", "source_empty"),
        ({"order_id": "O2", "order_name": "普通会诊（心内科）", "order_status": "未撤销"}, "data_gap", "source_empty"),
        ({"order_id": "O3", "order_name": "普通会诊（心内科）", "order_status": "未取消"}, "data_gap", "source_empty"),
        ({"order_id": "O4", "order_name": "普通会诊（心内科）", "order_status": "未作废"}, "data_gap", "source_empty"),
        ({"order_id": "O5", "order_name": "普通会诊（心内科）", "order_status": "未执行"}, "data_gap", "source_empty"),
        ({"order_id": "O6", "order_name": "普通会诊（心内科）", "order_status": "待执行"}, "data_gap", "source_empty"),
        ({"order_id": "O7", "order_name": "普通会诊（心内科）", "order_status": "未知"}, "data_gap", "source_empty"),
        ({"order_id": "O8", "order_name": "普通会诊（心内科）", "order_status": "撤销/执行"}, "data_gap", "source_empty"),
        (
            {
                "order_id": "O9",
                "order_name": "普通会诊（心内科）",
                "order_status": "执行",
                "canceled_datetime": "2026-12-10 10:00:00",
            },
            "data_gap",
            "source_empty",
        ),
        (
            {
                "order_id": "O10",
                "order_name": "普通会诊（心内科）",
                "order_status": "撤销",
                "carried_datetime": "2026-12-10 10:00:00",
            },
            "data_gap",
            "source_empty",
        ),
        (
            {
                "order_id": "O11",
                "order_name": "普通会诊（心内科）",
                "order_status": "撤销",
                "execute_status": "已执行",
            },
            "data_gap",
            "source_empty",
        ),
        # 明确撤销/取消/作废且无冲突 -> 允许排除并判 not_applicable
        ({"order_id": "O12", "order_name": "普通会诊（心内科）", "order_status": "撤销"}, "not_applicable", "trigger_absent_complete"),
        ({"order_id": "O13", "order_name": "普通会诊（心内科）", "order_status": "已取消"}, "not_applicable", "trigger_absent_complete"),
        ({"order_id": "O14", "order_name": "普通会诊（心内科）", "order_status": "已作废"}, "not_applicable", "trigger_absent_complete"),
        (
            {
                "order_id": "O15",
                "order_name": "普通会诊（心内科）",
                "order_status": "撤销",
                "canceled_datetime": "2026-12-10 09:30:00",
            },
            "not_applicable",
            "trigger_absent_complete",
        ),
    ],
)
async def test_030105_r2_consultation_order_cancellation_exact_and_conflict_matrix(
    order_row: Mapping[str, Any],
    expected_state: str,
    expected_reason: str,
) -> None:
    """R2-2：会诊医嘱撤销状态精确识别与冲突保护（禁止子串误判“未撤销/未取消/未作废/未执行”）。"""
    _exec, reduced, _fin, _sess = await _run_rule(
        {"consultation_record": [], "inpat_nondrug_order": [dict(order_row)]},
        verified_sources=("consultation_record", "inpat_nondrug_order"),
        llm_client=_StubLLM(),
    )
    assert reduced.final_state.value == expected_state
    assert reduced.reason_code == expected_reason
