"""MEDQC-747-P0-FIX-01-R2 永久回归测试集（A组栏目定位 / B组死亡适用性 / C组上级出院审批）。

全部为确定性隔离测试（零真实网络、零真实模型调用、零真实患者病历），
覆盖 Codex 独立复审的 3 类原始反例、A/B/C 全部指定边界场景以及未在源码直接针对性编码的等价改写泛化反例。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services.luxian_0609 import get_luxian_0609_rule
from app.services.luxian_0609.affirmative_applicability_evidence import (
    _evaluate_ordinary_discharge_outcome_safety,
)
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document.death_fallback_semantics import (
    _quote_is_order_or_followup_only,
    collect_death_fallback_metrics,
    verify_ordinary_alive_discharge_semantics,
)
from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    DischargeApprovalInput,
    extract_discharge_approval,
)
from app.services.luxian_0609.llm_section_locator import (
    clear_section_locator_cache,
    locate_document_section_via_llm,
    section_locator_session,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
from app.services.material_review import material_review

DEATH_FOUR_RULES = (
    "LX0609-04-02-06",
    "LX0609-04-02-08",
    "LX0609-04-02-09",
    "LX0609-09-02-01",
)
SHARED_CLINICAL_HPI = (
    "患者因持续性上腹胀痛伴反酸3天入院，进食后症状明显加重，偶伴恶心，无呕血黑便，院外未予系统药物治疗。"
)


class _FakeLLM:
    def __init__(self, responses: list[Any], *, model_name: str = "fake-model-v1") -> None:
        self._responses = list(responses)
        self.calls: int = 0
        self.model = model_name

    async def generate(self, _prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        item = self._responses[min(self.calls - 1, len(self._responses) - 1)]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, dict) and "choices" in item:
            return item
        content = json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else str(item)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140},
        }


def _session(
    rules: tuple[str, ...],
    rows_by_source: dict[str, list[dict[str, Any]]],
    *,
    institute_id: str = "SYN-I",
    patient_id: str = "SYN-P",
    visit_id: str = "SYN-V",
):
    def reader(**kw: Any) -> SnapshotSourceRows:
        key = kw["source_key"]
        rows = rows_by_source.get(key, [])
        scope = {
            "protocol": "cdm-auto-v1",
            "status": "available" if rows else "empty",
            "coverage": "complete",
            "can_judge_clinical_absence": False,
        }
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=False,
            limit_rows=50,
            material_scope=scope,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rules,
        institute_id=institute_id,
        patient_id=patient_id,
        visit_id=visit_id,
        source_schema=None,
        created_at="2026-10-10T12:00:00+08:00",
        evaluation_as_of_date="2026-10-10",
        row_reader=reader,
    )


# =============================================================================
# A组：P0-1 栏目定位归属、边界完整性、缓存隔离与正式复制消费保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,source_key,section_label,body,mock_payload,expected_reason",
    [
        (
            "codex_wrong_section_hpi_vs_past_history",
            "admission_record",
            "现病史",
            "现病史：患者因持续头痛两天来院。既往史：患者既往有高血压病史十余年，长期规律用药。",
            {"status": "found", "section_text": "患者既往有高血压病史十余年，长期规律用药。"},
            "wrong_section_attribution",
        ),
        (
            "wrong_section_with_forged_other_heading",
            "admission_record",
            "现病史",
            "现病史：患者因持续头痛两天来院。既往史：患者既往有高血压病史十余年，长期规律用药。",
            {
                "status": "found",
                "heading_text": "既往史：",
                "section_text": "患者既往有高血压病史十余年，长期规律用药。",
                "next_heading_text": "",
            },
            "wrong_section_attribution",
        ),
        (
            "wrong_section_case_char_vs_diagnosis_basis",
            "first_course_record",
            "病例特点",
            "本病例特点：老年女性，咳嗽5天。诊断依据：双肺听诊闻及湿啰音，胸部CT示左下肺渗出影。鉴别诊断：肺结核。",
            {
                "status": "found",
                "heading_text": "诊断依据：",
                "section_text": "双肺听诊闻及湿啰音，胸部CT示左下肺渗出影。",
                "next_heading_text": "鉴别诊断：",
            },
            "wrong_section_attribution",
        ),
        (
            "wrong_section_cc_vs_hpi",
            "admission_record",
            "主诉",
            "主诉：反复胸闷3天。现病史：患者3天前无明显诱因出现胸闷气促，活动后加重。既往史：无。",
            {
                "status": "found",
                "heading_text": "现病史：",
                "section_text": "患者3天前无明显诱因出现胸闷气促，活动后加重。",
                "next_heading_text": "既往史：",
            },
            "wrong_section_attribution",
        ),
        (
            "missing_heading_bare_prose_rejected",
            "admission_record",
            "现病史",
            "患者因发热伴咳嗽4天收入呼吸内科，门诊已予对症退热治疗后仍有低热。",
            {"status": "found", "heading_text": "", "section_text": "患者因发热伴咳嗽4天收入呼吸内科，门诊已予对症退热治疗后仍有低热。", "next_heading_text": ""},
            "missing_section_heading_evidence",
        ),
        (
            "crosses_two_sections_rejected",
            "admission_record",
            "现病史",
            "现病史：患者发热3天。既往史：高血压病史5年。体格检查：神清。",
            {
                "status": "found",
                "heading_text": "现病史：",
                "section_text": "患者发热3天。既往史：高血压病史5年。",
                "next_heading_text": "体格检查：",
            },
            "crosses_section_boundary",
        ),
        (
            "incomplete_middle_prefix_rejected",
            "admission_record",
            "现病史",
            "现病史：患者3天前受凉后咳嗽。次日出现发热38.5℃，今来院就诊。既往史：体健。",
            {
                "status": "found",
                "heading_text": "",
                "section_text": "次日出现发热38.5℃，今来院就诊。",
                "next_heading_text": "既往史：",
            },
            "incomplete_section_prefix",
        ),
        (
            "incomplete_truncated_suffix_rejected",
            "admission_record",
            "现病史",
            "现病史：患者3天前受凉后咳嗽。次日出现发热38.5℃，今来院就诊。既往史：体健。",
            {
                "status": "found",
                "heading_text": "现病史：",
                "section_text": "患者3天前受凉后咳嗽。",
                "next_heading_text": "",
            },
            "incomplete_section_suffix",
        ),
        (
            "duplicate_content_without_heading_ambiguous",
            "admission_record",
            "现病史",
            "现病史：反复胸痛2天伴出汗。既往史：反复胸痛2天伴出汗。",
            {"status": "found", "heading_text": "", "section_text": "反复胸痛2天伴出汗。", "next_heading_text": ""},
            "ambiguous_multiple_matches",
        ),
        (
            "foreign_excerpt_rejected",
            "admission_record",
            "现病史",
            "外院病历摘录：现病史：患者在外院诊治腹痛5天，症状未缓解。既往史：无特殊。",
            {
                "status": "found",
                "heading_text": "现病史：",
                "section_text": "患者在外院诊治腹痛5天，症状未缓解。",
                "next_heading_text": "既往史：",
            },
            "nested_quotation_rejected",
        ),
        (
            "quoted_parenthesis_rejected",
            "admission_record",
            "现病史",
            "门诊记录提及（现病史：患者2周前曾行胃镜检查提示浅表性胃炎）。体格检查：正常。",
            {
                "status": "found",
                "heading_text": "现病史：",
                "section_text": "患者2周前曾行胃镜检查提示浅表性胃炎",
                "next_heading_text": "",
            },
            "nested_quotation_rejected",
        ),
        (
            "paraphrased_fabricated_text_rejected",
            "admission_record",
            "现病史",
            "现病史：患者因腹痛2天入院。既往史：无。",
            {
                "status": "found",
                "heading_text": "现病史：",
                "section_text": "患者腹痛两天来我院就诊。",
                "next_heading_text": "既往史：",
            },
            "quote_not_in_source",
        ),
    ],
)
async def test_r2_group_a_section_attribution_and_boundary_guards(
    case_name: str,
    source_key: str,
    section_label: str,
    body: str,
    mock_payload: dict[str, Any],
    expected_reason: str,
) -> None:
    clear_section_locator_cache()
    llm = _FakeLLM([mock_payload])
    res = await locate_document_section_via_llm(
        snapshot_hash=f"snap-{case_name}",
        source_key=source_key,
        document_id=f"DOC-{case_name}",
        record_content=body,
        section_label=section_label,
        llm_client=llm,
        use_cache=False,
    )
    assert res.status == "verification_failed", (case_name, res)
    assert res.reason_code == expected_reason, (case_name, res)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r2_group_a_single_line_template_spaced_heading_and_disambiguation() -> None:
    """单行无换行、新建S章节模板标记、本病例特点、内部空格主  诉、以及标题消歧多处相同正文。"""
    # 1) 单行无换行 + 新建S章节 + 本病例特点 + 院内辅助检查
    fc_body = (
        f"新建S章节:2026-10-01 本病例特点：{SHARED_CLINICAL_HPI}"
        "体格检查：T36.5℃，心肺未见异常。初步诊断：急性胃炎。住院医生签名：张某"
    )
    llm_fc = _FakeLLM(
        [
            {
                "status": "found",
                "heading_text": "本病例特点：",
                "section_text": SHARED_CLINICAL_HPI,
                "next_heading_text": "体格检查：",
            }
        ]
    )
    res_fc = await locate_document_section_via_llm(
        snapshot_hash="s-fc",
        source_key="first_course_record",
        document_id="FC-1",
        record_content=fc_body,
        section_label="病例特点",
        llm_client=llm_fc,
        use_cache=False,
    )
    assert res_fc.status == "found" and res_fc.section_text == SHARED_CLINICAL_HPI

    # 2) 内部空格“主  诉”
    adm_body = "主  诉：间断上腹痛3天。现  病  史：患者3天前无明显诱因出现上腹痛。既往史：无。"
    llm_cc = _FakeLLM(
        [
            {
                "status": "found",
                "heading_text": "主  诉：",
                "section_text": "间断上腹痛3天。",
                "next_heading_text": "现  病  史：",
            }
        ]
    )
    res_cc = await locate_document_section_via_llm(
        snapshot_hash="s-cc",
        source_key="admission_record",
        document_id="ADM-1",
        record_content=adm_body,
        section_label="主诉",
        llm_client=llm_cc,
        use_cache=False,
    )
    assert res_cc.status == "found" and res_cc.section_text == "间断上腹痛3天。"

    # 3) 同一内容出现在两个不同栏目，但凭唯一目标栏目标题可精准锚定
    dup_anchored = "现病史：反复胸痛2天伴出汗。既往史：反复胸痛2天伴出汗。体格检查：无异常。"
    llm_dup = _FakeLLM(
        [
            {
                "status": "found",
                "heading_text": "现病史：",
                "section_text": "反复胸痛2天伴出汗。",
                "next_heading_text": "既往史：",
            }
        ]
    )
    res_dup = await locate_document_section_via_llm(
        snapshot_hash="s-dup-ok",
        source_key="admission_record",
        document_id="ADM-DUP",
        record_content=dup_anchored,
        section_label="现病史",
        llm_client=llm_dup,
        use_cache=False,
    )
    assert res_dup.status == "found" and res_dup.start == dup_anchored.index("反复胸痛2天伴出汗。")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r2_group_a_cache_isolation_and_session_scoping() -> None:
    """核验不同患者/住院/快照/模型/规则范围不可串用，禁用缓存时不被污染，会话退出即释放。"""
    clear_section_locator_cache()
    body = f"现病史：{SHARED_CLINICAL_HPI}既往史：体健。"
    payload = {
        "status": "found",
        "heading_text": "现病史：",
        "section_text": SHARED_CLINICAL_HPI,
        "next_heading_text": "既往史：",
    }

    # 1) 会话内相同键复用，不同 patient/visit/scope/model 隔离，退出会话即释放
    llm_m1 = _FakeLLM([payload, payload, payload, payload], model_name="model-a")
    llm_m2 = _FakeLLM([payload], model_name="model-b")
    with section_locator_session(enabled=True) as session_store:
        r1 = await locate_document_section_via_llm(
            snapshot_hash="snap-1",
            source_key="admission_record",
            document_id="DOC-1",
            record_content=body,
            section_label="现病史",
            llm_client=llm_m1,
            allowed_scope_tag="LX0609-12-01-01",
            case_identity="I1|P1|V1",
        )
        r1_hit = await locate_document_section_via_llm(
            snapshot_hash="snap-1",
            source_key="admission_record",
            document_id="DOC-1",
            record_content=body,
            section_label="现病史",
            llm_client=llm_m1,
            allowed_scope_tag="LX0609-12-01-01",
            case_identity="I1|P1|V1",
        )
        r_diff_pat = await locate_document_section_via_llm(
            snapshot_hash="snap-1",
            source_key="admission_record",
            document_id="DOC-1",
            record_content=body,
            section_label="现病史",
            llm_client=llm_m1,
            allowed_scope_tag="LX0609-12-01-01",
            case_identity="I1|P2|V2",
        )
        r_diff_scope = await locate_document_section_via_llm(
            snapshot_hash="snap-1",
            source_key="admission_record",
            document_id="DOC-1",
            record_content=body,
            section_label="现病史",
            llm_client=llm_m1,
            allowed_scope_tag="LX0609-01-01-02",
            case_identity="I1|P1|V1",
        )
        r_diff_model = await locate_document_section_via_llm(
            snapshot_hash="snap-1",
            source_key="admission_record",
            document_id="DOC-1",
            record_content=body,
            section_label="现病史",
            llm_client=llm_m2,
            allowed_scope_tag="LX0609-12-01-01",
            case_identity="I1|P1|V1",
        )
        assert r1.from_cache is False and r1_hit.from_cache is True
        assert r_diff_pat.from_cache is False
        assert r_diff_scope.from_cache is False
        assert r_diff_model.from_cache is False
        assert len(session_store) == 4
    # 会话退出后自动清空，不无期限保留原始病历片段
    assert len(session_store) == 0

    # 2) 禁用执行缓存模式（模拟独立验收 use_execution_cache=False）绝不命中缓存
    llm_nocache = _FakeLLM([payload, payload], model_name="model-a")
    with section_locator_session(enabled=False):
        a = await locate_document_section_via_llm(
            snapshot_hash="snap-1",
            source_key="admission_record",
            document_id="DOC-1",
            record_content=body,
            section_label="现病史",
            llm_client=llm_nocache,
            case_identity="I1|P1|V1",
        )
        b = await locate_document_section_via_llm(
            snapshot_hash="snap-1",
            source_key="admission_record",
            document_id="DOC-1",
            record_content=body,
            section_label="现病史",
            llm_client=llm_nocache,
            case_identity="I1|P1|V1",
        )
    assert a.from_cache is False and b.from_cache is False and llm_nocache.calls == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r2_group_a_rule_12_01_01_single_side_reuse_and_distinct_error_codes() -> None:
    """核验 LX0609-12-01-01：两侧结构化0调用、单侧结构化仅调缺失侧1次、LLM错栏/异常明确区分诊断原因。"""
    rid = "LX0609-12-01-01"
    # 1) 两侧已有结构化字段 -> 0 次 LLM 调用
    s_both = _session(
        (rid,),
        {
            "admission_record": [
                {
                    "document_id": "ADM-S1",
                    "document_status": "Save",
                    "history_of_present_illness": SHARED_CLINICAL_HPI,
                    "record_content": f"现病史：{SHARED_CLINICAL_HPI}",
                }
            ],
            "first_course_record": [
                {
                    "document_id": "FC-S1",
                    "document_status": "Save",
                    "case_characteristic": SHARED_CLINICAL_HPI,
                    "record_content": f"病例特点：{SHARED_CLINICAL_HPI}",
                }
            ],
        },
    )
    llm_zero = _FakeLLM([{"status": "missing", "heading_text": "", "section_text": "", "next_heading_text": ""}])
    with material_review():
        ex0 = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=llm_zero,
            evidence_snapshot=s_both.snapshot,
            evidence_materials=s_both.materials,
        )
        r0 = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex0.decisions,
            expected_rule_ids=(rid,),
            snapshot=s_both.snapshot,
            evidence_materials=s_both.materials,
        )
    assert r0[0].final_state.value == "non_compliant" and llm_zero.calls == 0

    # 2) 仅首程为“新建S章节 + 本病例特点”需定位（入院已有结构化现病史）-> 仅调 1 次 LLM 并实际进入复制比较
    s_one = _session(
        (rid,),
        {
            "admission_record": [
                {
                    "document_id": "ADM-S2",
                    "document_status": "Save",
                    "history_of_present_illness": SHARED_CLINICAL_HPI,
                    "record_content": f"主诉：上腹痛3天。现病史：{SHARED_CLINICAL_HPI}既往史：无。",
                }
            ],
            "first_course_record": [
                {
                    "document_id": "FC-S2",
                    "document_status": "Save",
                    "case_characteristic": None,
                    "record_content": (
                        f"新建S章节:2026-10-01 本病例特点：{SHARED_CLINICAL_HPI}"
                        "体格检查：腹部软。初步诊断：胃炎。住院医生签名：李某"
                    ),
                }
            ],
        },
    )
    llm_one = _FakeLLM(
        [
            {
                "status": "found",
                "heading_text": "本病例特点：",
                "section_text": SHARED_CLINICAL_HPI,
                "next_heading_text": "体格检查：",
            }
        ]
    )
    with material_review():
        ex1 = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=llm_one,
            evidence_snapshot=s_one.snapshot,
            evidence_materials=s_one.materials,
        )
        r1 = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex1.decisions,
            expected_rule_ids=(rid,),
            snapshot=s_one.snapshot,
            evidence_materials=s_one.materials,
        )
    assert r1[0].final_state.value == "non_compliant" and llm_one.calls == 1

    # 3) 模型错栏验证失败 -> data_gap/semantic_extraction_unresolved（不伪装成正常字段不存在）
    llm_wrong = _FakeLLM(
        [
            {
                "status": "found",
                "heading_text": "体格检查：",
                "section_text": "腹部软。",
                "next_heading_text": "初步诊断：",
            }
        ]
    )
    with material_review():
        ex_w = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=llm_wrong,
            evidence_snapshot=s_one.snapshot,
            evidence_materials=s_one.materials,
        )
        r_w = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex_w.decisions,
            expected_rule_ids=(rid,),
            snapshot=s_one.snapshot,
            evidence_materials=s_one.materials,
        )
    assert r_w[0].final_state.value == "data_gap"
    assert r_w[0].reason_code == "semantic_extraction_unresolved"

    # 4) 模型调用异常 -> technical_error（不伪装为字段缺失）
    llm_err = _FakeLLM([TimeoutError("llm timeout")])
    with material_review():
        ex_e = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=llm_err,
            evidence_snapshot=s_one.snapshot,
            evidence_materials=s_one.materials,
        )
        r_e = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex_e.decisions,
            expected_rule_ids=(rid,),
            snapshot=s_one.snapshot,
            evidence_materials=s_one.materials,
        )
    assert r_e[0].final_state.value == "technical_error"


# =============================================================================
# B组：P0-2 死亡适用性硬冲突顺序与非完成结局保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.parametrize(
    "doc,reg,expected",
    [
        # MEDQC-611 口径：删除对“自动出院/转院/未愈/放弃治疗”及非明确死亡语境词的 LLM 前硬拒正则，
        # 交由四规则共享的受控转归 LLM 语义核验（绝不走 fast_pass）；仅明确死亡仍硬拦截。
        ({"discharge_type": "转院", "record_content": "患者病情恶化，家属放弃治疗。"}, {}, "needs_semantics"),
        ({"discharge_type": "转院", "record_content": "患者病情持续恶化，呼吸循环衰竭。"}, {}, "needs_semantics"),
        ({"discharge_type": "自动出院", "record_content": "家属要求放弃抢救并办理离院。"}, {}, "needs_semantics"),
        ({"condition_transform": "好转", "record_content": "患者要求自动出院。"}, {}, "needs_semantics"),
        # 无硬冲突的普通转院与自动出院允许进入受控 LLM 语义核验（绝不走 fast_pass）
        ({"discharge_type": "转院", "record_content": "病情稳定，因后续放疗需转上级医院继续治疗。"}, {}, "needs_semantics"),
        ({"discharge_type": "自动出院", "record_content": "患者症状缓解，生命体征平稳，签字自动出院。"}, {}, "needs_semantics"),
        ({"discharge_condition": "一般", "record_content": "患方要求自动出院。"}, {}, "needs_semantics"),
        # 本次住院明确死亡必须硬拦截
        ({"discharge_type": "转院", "record_content": "经抢救无效，宣告临床死亡。"}, {}, "reject"),
    ],
)
def test_r2_group_b_death_conflict_ordering_never_bypassed(
    doc: dict[str, Any], reg: dict[str, Any], expected: str
) -> None:
    res = _evaluate_ordinary_discharge_outcome_safety(
        doc,
        reg,
        resolved_condition=str(doc.get("discharge_condition") or ""),
        resolved_order=str(doc.get("discharge_order") or ""),
    )
    assert res == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "quote",
    [
        "出院医嘱：可门诊随访。",
        "出院医嘱：可门诊随访",
        "建议定期复查。",
        "已开具出院带药。",
        "出院指导：注意休息，不适随诊。",
    ],
)
def test_r2_group_b_order_followup_only_blocked(quote: str) -> None:
    assert _quote_is_order_or_followup_only(quote) is True


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,wrong_status",
    [
        ("出院医嘱：可门诊随访。", "improved_discharge"),
        ("建议定期复查。", "improved_discharge"),
        ("已开具出院带药。", "improved_discharge"),
        ("患方要求自动出院。", "self_discharge_alive"),
        ("家属要求转院。", "transfer_alive"),
        ("拟办理出院手续。", "improved_discharge"),
        ("计划明日出院。", "improved_discharge"),
        ("已告知死亡风险。", "death_risk_only_alive"),
        # 等价改写泛化反例
        ("家属提出申请转上级医院，暂未完成交接。", "transfer_alive"),
        ("预计后日办理离院手续，已交代门诊定期复查。", "improved_discharge"),
    ],
)
async def test_r2_group_b_non_completed_evidence_cannot_confirm_alive_even_if_llm_errs(
    text: str, wrong_status: str
) -> None:
    """即使模型误将仅随访/带药/请求/计划/风险告知标为存活离院，确定性守卫仍必须拒绝。"""
    llm = _FakeLLM(
        [
            {
                "status": wrong_status,
                "outcome_basis": "completed_alive_discharge",
                "evidence_quote": text,
            }
        ]
    )
    outcome = await verify_ordinary_alive_discharge_semantics(
        discharge_row={"record_content": text},
        llm_client=llm,
    )
    assert outcome.verified is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r2_group_b_four_death_rules_share_single_llm_call_for_valid_transfer() -> None:
    """有明确存活证据的正常转院：四条死亡规则共享同一次受控 LLM 调用（总调用=1）。"""
    rows = {
        "inpat_registration": [],
        "admission_record": [
            {
                "document_id": "ADM-TR-1",
                "document_status": "Save",
                "admission_datetime": "2026-10-01 08:00:00",
                "record_content": "主诉：咳嗽3天。现病史：咳嗽3天入院。",
            }
        ],
        "discharge_record": [
            {
                "document_id": "DIS-TR-1",
                "document_title": "出院记录",
                "document_status": "Save",
                "discharge_type": "转院",
                "discharge_time": "2026-10-05 10:00:00",
                "record_content": "出院情况：患者神志清，生命体征平稳，已转院至上级医院继续放疗。出院医嘱：继续抗肿瘤随访。",
            }
        ],
        "death_record": [],
        "death_discussion": [],
    }
    s = _session(DEATH_FOUR_RULES, rows)
    llm = _FakeLLM(
        [
            {
                "status": "transfer_alive",
                "outcome_basis": "completed_alive_discharge",
                "evidence_quote": "患者神志清，生命体征平稳，已转院至上级医院继续放疗。",
            }
        ]
    )
    with material_review(), collect_death_fallback_metrics() as metrics:
        ex = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=DEATH_FOUR_RULES,
            decision_rule_ids=DEATH_FOUR_RULES,
            evidence_snapshot=s.snapshot,
            evidence_materials=s.materials,
            llm_client=llm,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex.decisions,
            expected_rule_ids=DEATH_FOUR_RULES,
            snapshot=s.snapshot,
            evidence_materials=s.materials,
        )
    assert llm.calls == 1
    assert len(metrics) == 1 and metrics[0]["verified"] is True
    assert all(item.final_state.value == "not_applicable" for item in reduced)


# =============================================================================
# C组：P0-3 上级医师同意出院完整证据与全段冲突保护
# =============================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "semantic_opinion", "semantic_role"),
    [
        ("主任医师：出院申请尚未获批。", "denied", "senior"),
        ("主任医师：出院需进一步评估。", "conditional", "senior"),
        ("主任医师：讨论出院安排，继续住院治疗。", "denied", "senior"),
        ("副主任医师查房指出：患者目前体温仍高，不同意出院。", "denied", "senior"),
        ("主任医师：若明日复查血象恢复正常，可考虑出院。", "conditional", "senior"),
        ("主治医师查房：与家属沟通出院事宜，待下周会诊后再定。", "conditional", "senior"),
        ("住院医师：病情平稳，建议明日办理出院。", "conditional", "junior"),
        ("主任医师查房，患者及家属强烈要求今日出院，暂留院观察。", "denied", "senior"),
        ("主任医师上午同意今日办理出院。下午患者突发高热，主任医师指示撤回出院决定，继续住院抗感染治疗。", "denied", "senior"),
        ("副主任医师：离院手续暂未审批通过，仍需在院观察。", "denied", "senior"),
        ("主任医师：出院事宜尚需上级会诊评价后确定。", "conditional", "senior"),
        ("主任医师：商讨出院流程后认为仍需留院继续治疗。", "denied", "senior"),
    ],
)
async def test_r2_group_c_non_approved_discharge_passages_rejected(
    text: str, semantic_opinion: str, semantic_role: str
) -> None:
    """R4（方案 C）迁移：由正式 extract_discharge_approval 入口验证未获批/条件/下级/撤回均不会误判 approved。"""
    doc = DischargeApprovalInput(local_doc_id="doc_01", source_type="senior_course_record", text=text)
    resp = {
        "schema_version": "lx0609_discharge_approval_passages_v1",
        "items": [{"local_doc_id": "doc_01", "role": semantic_role, "opinion": semantic_opinion, "passage_id": "doc_01:1"}],
    }
    res = await extract_discharge_approval([doc], _FakeLLM([resp]), numbered_passages=True)
    assert res.state == "ready"
    assert res.assertions[0].opinion != "approved", text


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "主任医师查房：病情平稳，准予今日出院。",
        "副主任医师查房后给予出院，门诊随访。",
        "主任医师嘱出院，按时服药。",
        "主治医师查房：切口愈合好，可回家休养。",
        "主任医师指示予办出院手续。",
        "主任医师查房后指出：患者拟明日带药出院。",
        "主任医师查房：病情平稳，同意今日带药出院，嘱出院后院外口服药物继续治疗、门诊随访。",
    ],
)
async def test_r2_group_c_valid_senior_approval_synonyms_accepted(text: str) -> None:
    """R4（方案 C）迁移：验证合法上级同意等价表达通过正式入口单次调用即返回 ready/approved。"""
    doc = DischargeApprovalInput(local_doc_id="doc_01", source_type="senior_course_record", text=text)
    resp = {
        "schema_version": "lx0609_discharge_approval_passages_v1",
        "items": [{"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": "doc_01:1"}],
    }
    res = await extract_discharge_approval([doc], _FakeLLM([resp]), numbered_passages=True)
    assert res.state == "ready" and res.llm_call_count == 1
    assert res.assertions[0].opinion == "approved" and res.assertions[0].role == "senior"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "主任医师：出院申请尚未获批。",
        "主任医师：出院需进一步评估。",
        "主任医师：讨论出院安排，继续住院治疗。",
        "主任医师上午同意今日出院。下午因高热撤回出院决定，继续住院治疗。",
    ],
)
async def test_r2_group_c_llm_twice_returning_wrong_approved_is_still_blocked(text: str) -> None:
    """R4（方案 C）迁移：当模型同时返回 approved 与非空冲突证据段落时，复核后保守降级为 conflicting（绝不放行合规），且总调用<=2。"""
    doc = DischargeApprovalInput(local_doc_id="doc_01", source_type="senior_course_record", text=text)
    conflicting_resp = {
        "schema_version": "lx0609_discharge_approval_passages_v1",
        "items": [{
            "local_doc_id": "doc_01",
            "role": "senior",
            "opinion": "approved",
            "passage_id": "doc_01:1",
            "conflicting_passage_id": "doc_01:1",
        }],
    }
    llm = _FakeLLM([conflicting_resp, conflicting_resp])
    res = await extract_discharge_approval([doc], llm, numbered_passages=True)
    assert res.state == "ready"
    assert res.llm_call_count == 2
    assert res.assertions[0].opinion == "conflicting"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_r2_group_a_first_course_internal_subitems_allowed_but_sibling_blocked() -> None:
    """首次病程病例特点内部含“4.体格检查：”“5.院内辅助检查：”编号子项须允许完整提取，仍拦截跨入“初步诊断：”。"""
    fc_sub = "1.中年男性，反复咳嗽3天。4.体格检查：双肺呼吸音粗。5.院内辅助检查：胸部CT示右下肺炎。"
    fc_with_subitems = f"新建S章节:本病例特点：:{fc_sub}   初步诊断：:1.社区获得性肺炎   诊疗计划：:抗感染。"
    llm_sub_ok = _FakeLLM(
        [
            {
                "status": "found",
                "heading_text": "本病例特点：:",
                "section_text": fc_sub,
                "next_heading_text": "初步诊断：:",
            }
        ]
    )
    r_sub_ok = await locate_document_section_via_llm(
        snapshot_hash="r2-sub-ok",
        source_key="first_course_record",
        document_id="FC-SUB-1",
        record_content=fc_with_subitems,
        section_label="病例特点",
        llm_client=llm_sub_ok,
    )
    assert r_sub_ok.status == "found" and r_sub_ok.section_text == fc_sub

    llm_sub_cross = _FakeLLM(
        [
            {
                "status": "found",
                "heading_text": "本病例特点：:",
                "section_text": f"{fc_sub}   初步诊断：:1.社区获得性肺炎",
                "next_heading_text": "诊疗计划：:",
            }
        ]
    )
    r_sub_cross = await locate_document_section_via_llm(
        snapshot_hash="r2-sub-cross",
        source_key="first_course_record",
        document_id="FC-SUB-2",
        record_content=fc_with_subitems,
        section_label="病例特点",
        llm_client=llm_sub_cross,
    )
    assert r_sub_cross.status == "verification_failed"
    assert r_sub_cross.reason_code == "crosses_section_boundary"
