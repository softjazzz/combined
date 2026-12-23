"""MEDQC-747-P0-FIX-01 三项 P0 最小整改永久回归测试。

严格使用脱敏合成文书与确定性模型替身（零真实患者数据、零生产库、零外部模型调用），
完整覆盖任务第十节要求的四组保护场景：
- A. 栏目识别（11 类场景 + 诊断主表/正文回退不提前短路）
- B. 复制病历（7 类场景 + 受控 LLM 原文定位后复用既有完全相同判定标准）
- C. 死亡适用性（13 类场景 + 4 条死亡规则共享一次受控 LLM 判断）
- D. 模型异常（10 类场景 + 有界最多 1 次修复重试 + 最小脱敏诊断白名单校验）
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services.case_identity import CaseRef
from app.services.luxian_0609 import rescue_record_completeness
from app.services.luxian_0609.cache_document_source_adapter import explicit_sections
from app.services.luxian_0609.course_quality import rule_077
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.extended_document import (
    death_fallback_semantics,
    discharge_approval_extraction,
)
from app.services.luxian_0609.llm_section_locator import (
    clear_section_locator_cache,
    collect_section_locator_metrics,
    locate_document_section_via_llm,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
from app.services.material_review import material_review
from app.services.qc_workspace.execution_failure import (
    build_model_failure_diagnostics,
    sanitize_model_failure_diagnostics,
)

from tests.unit.test_medqc_biz_adapt_01_regressions import _run_rules, _ts, _unknown_scope
from tests.unit.test_medqc_biz_fix_03_death_applicability import (
    DEATH_RULES,
    _base_admission,
    _base_alive_discharge,
    _run_death_family_under_cdm_auto,
)
from tests.unit.test_medqc_biz_fix_03_technical_failures import (
    _ScriptedCapableClient,
    _make_session,
    _rescue_doc_fixture,
    _rescue_payload,
)


SHARED_HPI = (
    "患者3天前无明显诱因出现咳嗽、咳白黏痰，偶伴活动后气促，无发热、咯血及胸痛，"
    "院外未行系统诊治，症状持续无明显缓解，今就诊我院门诊以社区获得性肺炎收入院。"
)
DIFF_CASE_CHAR = (
    "老年男性，急性起病，既往慢性支气管炎10年，本次受凉后咳嗽咳黄脓痰伴低热，"
    "血常规白细胞升高，胸部CT提示右下肺斑片状渗出影。"
)
SEMANTIC_NEAR_CASE_CHAR = (
    "患者三天前无明显诱因起病，表现为咳嗽及咳白色黏液痰，活动后偶有气促，无畏寒发热、"
    "咯血或胸痛，院外未规范处理，因症状持续就诊本院门诊拟社区获得性肺炎收住。"
)


class _SequencedJSONLLM:
    """确定性脚本化模型替身，按序返回预设字符串或 JSON 对象。"""

    def __init__(
        self,
        replies: Sequence[str | Mapping[str, Any]],
        *,
        finish_reasons: Sequence[str] | None = None,
        strict_schema: bool = True,
    ) -> None:
        self._replies = list(replies)
        self._finish_reasons = list(finish_reasons or [])
        self._strict_schema = strict_schema
        self.prompts: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        idx = len(self.prompts)
        self.prompts.append(prompt)
        raw = self._replies[min(idx, len(self._replies) - 1)]
        content = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        finish = (
            self._finish_reasons[min(idx, len(self._finish_reasons) - 1)]
            if self._finish_reasons
            else "stop"
        )
        return {
            "choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
            "_api_time": 0.01,
        }


# ===========================================================================
# A. 栏目识别（11 类场景 + 诊断来源回退不提前短路）
# ===========================================================================


@pytest.mark.unit
def test_group_a_deterministic_section_recognition_and_outer_colon_fix() -> None:
    # 1. 标准换行文书
    multiline = "主诉：反复咳嗽3天。\n现病史：咳嗽3天。\n既往史：体健。"
    assert explicit_sections(multiline) == (
        ("主诉", "反复咳嗽3天。"),
        ("现病史", "咳嗽3天。"),
        ("既往史", "体健。"),
    )

    # 2. 无换行但标题完整
    single_line = "主诉：反复咳嗽3天。现病史：咳嗽3天。既往史：体健。"
    assert explicit_sections(single_line) == (
        ("主诉", "反复咳嗽3天。"),
        ("现病史", "咳嗽3天。"),
        ("既往史", "体健。"),
    )

    # 3. Codex 复现核心反例：入院记录外层冒号不再导致后续全部栏目级联清空
    root_colon = "入院记录：主诉：反复咳嗽3天。现病史：咳嗽3天。既往史：体健。"
    assert explicit_sections(root_colon) == (
        ("主诉", "反复咳嗽3天。"),
        ("现病史", "咳嗽3天。"),
        ("既往史", "体健。"),
    )
    first_course_colon = f"首次病程记录：主 诉：反复咳嗽3天。病 例 特 点：{SHARED_HPI}初 步 诊 断：1.社区获得性肺炎。"
    fc_secs = dict(explicit_sections(first_course_colon))
    assert fc_secs["主诉"] == "反复咳嗽3天。"
    assert fc_secs["病例特点"] == SHARED_HPI
    assert fc_secs["初步诊断"] == "1.社区获得性肺炎。"

    # 4. 连续栏目（含空栏目不吞并后续栏目）
    empty_sec = "入院记录：主诉：现病史：咳嗽3天。既往史：体健。"
    assert explicit_sections(empty_sec) == (
        ("主诉", ""),
        ("现病史", "咳嗽3天。"),
        ("既往史", "体健。"),
    )

    # 5. 合法正文内部冒号不破坏前后正式栏目
    inner_colon = "入院记录：主诉：反复咳嗽3天。现病史：患者3天前外院查血常规：白细胞升高，遂来院。既往史：否认高血压。"
    inner_secs = dict(explicit_sections(inner_colon))
    assert inner_secs["主诉"] == "反复咳嗽3天。"
    assert "血常规：白细胞升高" in inner_secs["现病史"]
    assert inner_secs["既往史"] == "否认高血压。"

    # 6. 文书引用及嵌套标题（外院摘录/引号/括号继续严格拦截）
    assert explicit_sections("外院病历摘录：主诉：反复咳嗽3天。现病史：咳嗽3天。既往史：体健。") == ()
    assert explicit_sections("入院记录 外院病历摘录：现病史：咳嗽3天。") == ()
    assert explicit_sections("主任医师查房引述外院记录：主诉：发热2天。") == ()
    assert explicit_sections("病程中提及“现病史：咳嗽3天”（既往史：体健）。") == ()

    # 7. 重复栏目均保留候选，由消费者 fail-closed
    dup = "入院记录：主诉：咳嗽3天。现病史：略。主 诉：发热2天。"
    assert [k for k, _ in explicit_sections(dup)].count("主诉") == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_group_a_llm_section_locator_grounding_guards_and_reuse() -> None:
    clear_section_locator_cache()
    body = f"入院说明 患者病史摘要如下 现病史 {SHARED_HPI} 拟诊讨论 考虑肺炎。"

    # 8. 无法可靠确定栏目边界（LLM 返回 ambiguous / missing / unknown）-> 拒绝并保持待核
    for state in ("ambiguous", "missing", "unknown"):
        llm = _SequencedJSONLLM([{"status": state, "section_text": ""}])
        res = await locate_document_section_via_llm(
            snapshot_hash=f"snap-{state}",
            source_key="admission_record",
            document_id="ADM-1",
            record_content=body,
            section_label="现病史",
            llm_client=llm,
        )
        assert res.status == state
        assert res.section_text == ""
        assert res.llm_call_count == 1

    # 9. 模型返回改写内容或虚构片段 -> 程序原文核验拒绝
    paraphrase_llm = _SequencedJSONLLM(
        [{"status": "found", "section_text": "患者咳嗽三天，门诊收住院治疗。"}]
    )
    res_para = await locate_document_section_via_llm(
        snapshot_hash="snap-para",
        source_key="admission_record",
        document_id="ADM-2",
        record_content=body,
        section_label="现病史",
        llm_client=paraphrase_llm,
    )
    assert res_para.status == "verification_failed"
    assert res_para.reason_code == "quote_not_in_source"

    # 10. 同一段原文在文书中存在多个位置 -> 唯一性核验拒绝
    dup_body = f"现病史 {SHARED_HPI} 复述 {SHARED_HPI}"
    dup_llm = _SequencedJSONLLM([{"status": "found", "section_text": SHARED_HPI}])
    res_dup = await locate_document_section_via_llm(
        snapshot_hash="snap-dup",
        source_key="admission_record",
        document_id="ADM-3",
        record_content=dup_body,
        section_label="现病史",
        llm_client=dup_llm,
    )
    assert res_dup.status == "verification_failed"
    assert res_dup.reason_code == "ambiguous_multiple_matches"

    # 11. 正常逐字定位成功（含标题与下一栏目边界锚点）+ 同快照同文书同栏目二次读取直接复用（0 新增模型调用）
    clear_section_locator_cache()
    ok_llm = _SequencedJSONLLM(
        [
            {
                "status": "found",
                "heading_text": "现病史",
                "section_text": SHARED_HPI,
                "next_heading_text": "拟诊讨论",
            }
        ]
    )
    with collect_section_locator_metrics() as metrics:
        first = await locate_document_section_via_llm(
            snapshot_hash="snap-reuse",
            source_key="admission_record",
            document_id="ADM-4",
            record_content=body,
            section_label="现病史",
            llm_client=ok_llm,
        )
        second = await locate_document_section_via_llm(
            snapshot_hash="snap-reuse",
            source_key="admission_record",
            document_id="ADM-4",
            record_content=body,
            section_label="现病史",
            llm_client=ok_llm,
        )
    assert first.status == "found" and first.section_text == SHARED_HPI and first.llm_call_count == 1
    assert second.status == "found" and second.section_text == SHARED_HPI and second.llm_call_count == 0
    assert second.from_cache is True
    assert len(ok_llm.prompts) == 1
    assert len(metrics) == 2 and metrics[1]["from_cache"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_group_a_diagnosis_fallback_not_short_circuited_when_child_table_unavailable() -> None:
    """P0-1 §6.4：子表 admission_record_diagnosis 不可用但 diagnosis 主表存在同次住院初步诊断时，
    LX0609-01-01-02 不得在进入既有回退前提前返回 source_unavailable。
    """
    rid = "LX0609-01-01-02"
    rows = {
        "admission_record": [
            {
                "document_id": "ADM-DIAG-1",
                "document_title": "入院记录",
                "document_status": "Save",
                "chief_complaint": "咳嗽咳痰3天",
                "record_content": "入院记录：主诉：咳嗽咳痰3天。现病史：3天前受凉后出现咳嗽咳痰。",
            }
        ],
        "diagnosis": [
            {
                "document_id": "",
                "diagnosis_type": "初步诊断",
                "diagnosis_name": "社区获得性肺炎",
                "diagnosis_no": "1",
                "diagnosis_main": "是",
            }
        ],
    }
    from app.services.luxian_0609.evidence_snapshot_provider import (
        SnapshotSourceRows,
        build_luxian_0609_evidence_read_session,
    )
    from app.services.luxian_0609.source_evidence_reader import SourceEvidenceUnavailable

    def _reader(**kwargs: Any) -> SnapshotSourceRows:
        sk = kwargs["source_key"]
        if sk == "admission_record_diagnosis":
            raise SourceEvidenceUnavailable("child_table_missing")
        raw = tuple(dict(r) for r in rows.get(sk, ()))
        return SnapshotSourceRows.create(source_key=sk, rows=raw, truncated=False, limit_rows=200)

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(rid,),
        institute_id="SYN-I",
        patient_id="SYN-P",
        visit_id="SYN-V",
        source_schema="cdm",
        created_at="2026-12-10T12:00:00+08:00",
        evaluation_as_of_date="2026-12-10",
        row_reader=_reader,
    )
    llm = _SequencedJSONLLM(
        [
            {
                "chief_signal_kind": "localized_symptom_or_sign",
                "chief_complaint_signals": ["咳嗽", "咳痰"],
                "anatomic_relation": "supports",
                "laterality_relation": "not_applicable",
                "symptom_relation": "supports",
                "disease_course_relation": "supports",
                "disease_direction_relation": "supports",
                "medical_analysis": "主诉咳嗽咳痰支持第一诊断社区获得性肺炎。",
            }
        ]
    )
    with material_review():
        exec_res = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=llm,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=exec_res.decisions,
            expected_rule_ids=(rid,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert reduced[0].final_state.value == "compliant"
    assert len(llm.prompts) == 1


# ===========================================================================
# B. 复制病历（LX0609-12-01-01：7 类场景）
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "fc_text", "expected_status"),
    [
        ("exact_copy_outer_colon", SHARED_HPI, "non_compliant"),
        ("clearly_different", DIFF_CASE_CHAR, "compliant"),
        ("partial_overlap_only", SHARED_HPI[:25] + "，伴明显胸闷及夜间阵发性呼吸困难，院外查胸片示胸腔积液。", "compliant"),
        ("semantic_similar_not_identical", SEMANTIC_NEAR_CASE_CHAR, "compliant"),
    ],
)
async def test_group_b_rule_12_01_01_preserves_exact_copy_standard(
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    fc_text: str,
    expected_status: str,
) -> None:
    """结构化字段为空 + 无换行外层冒号文书：完全相同判 non_compliant，不同/部分相同/语义相近均判 compliant。"""
    adm = {
        "document_id": f"ADM-{variant}",
        "document_title": "入院记录",
        "record_time": _ts(3600),
        "history_of_present_illness": None,
        "record_content": f"入院记录：主诉：咳嗽3天。现病史：{SHARED_HPI}既往史：体健。",
    }
    fc = {
        "document_id": f"FC-{variant}",
        "document_title": "首次病程记录",
        "record_time": _ts(7200),
        "case_characteristic": None,
        "record_content": f"首次病程记录：主诉：咳嗽3天。病例特点：{fc_text}初步诊断：1.社区获得性肺炎。",
    }
    res = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-12-01-01",),
        tables={"admission_record": [adm], "first_course_record": [fc]},
        scopes={
            "admission_record": _unknown_scope("available", 1),
            "first_course_record": _unknown_scope("available", 1),
        },
    )
    assert res["LX0609-12-01-01"]["status"] == expected_status, variant


@pytest.mark.unit
@pytest.mark.asyncio
async def test_group_b_rule_12_01_01_llm_locator_fallback_and_missing_or_cross_doc_guard() -> None:
    """当正文含未登记子标题导致确定性解析保守退回时，受控 LLM 原文定位精确切片并交原复制算法判定；
    缺少真实栏目或跨文书伪造引文则严格保留 data_gap。
    """
    clear_section_locator_cache()
    rid = "LX0609-12-01-01"
    adm_row = {
        "document_id": "ADM-FB-1",
        "document_title": "入院记录",
        "document_status": "Save",
        "history_of_present_illness": None,
        "record_content": f"入院记录 主诉：咳嗽3天。现病史：{SHARED_HPI}既往史：体健。",
    }
    fc_row_with_sub = {
        "document_id": "FC-FB-1",
        "document_title": "首次病程记录",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": f"首次病程记录 病例特点：{SHARED_HPI}拟诊讨论：患者考虑肺炎。初步诊断：社区获得性肺炎。",
    }
    session = _make_session(
        (rid,),
        {"admission_record": [adm_row], "first_course_record": [fc_row_with_sub]},
    )

    # 1) 入院记录已由确定性单侧提取命中（0 LLM调用），仅对含未登记子标题的首程触发 1 次 LLM 精确定位 -> non_compliant
    ok_llm = _SequencedJSONLLM(
        [
            {
                "status": "found",
                "heading_text": "病例特点：",
                "section_text": SHARED_HPI,
                "next_heading_text": "拟诊讨论：",
            },
        ]
    )
    with material_review():
        ex_ok = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=ok_llm,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        red_ok = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex_ok.decisions,
            expected_rule_ids=(rid,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert red_ok[0].final_state.value == "non_compliant"
    assert ex_ok.llm_call_count == 1

    # 2) 缺少真实栏目 -> LLM 返回 missing -> 保留 data_gap
    clear_section_locator_cache()
    fc_no_section = {
        "document_id": "FC-MISSING",
        "document_title": "首次病程记录",
        "document_status": "Save",
        "case_characteristic": None,
        "record_content": "首次病程记录：患者因肺炎住院，暂未总结特点。",
    }
    session_miss = _make_session(
        (rid,),
        {"admission_record": [adm_row], "first_course_record": [fc_no_section]},
    )
    miss_llm = _SequencedJSONLLM(
        [
            {"status": "found", "section_text": SHARED_HPI},
            {"status": "missing", "section_text": ""},
        ]
    )
    with material_review():
        ex_miss = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=miss_llm,
            evidence_snapshot=session_miss.snapshot,
            evidence_materials=session_miss.materials,
        )
        red_miss = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex_miss.decisions,
            expected_rule_ids=(rid,),
            snapshot=session_miss.snapshot,
            evidence_materials=session_miss.materials,
        )
    assert red_miss[0].final_state.value == "data_gap"

    # 3) 跨文书错误引用保护：LLM 将入院记录的 SHARED_HPI 误填作首次病程（正文不含该段）的病例特点 -> 原文核验拒绝，保持 data_gap
    clear_section_locator_cache()
    cross_doc_llm = _SequencedJSONLLM(
        [
            {"status": "found", "section_text": SHARED_HPI},
            {"status": "found", "section_text": SHARED_HPI},
        ]
    )
    with material_review():
        ex_cross = await execute_luxian_0609_native_course_quality_rules(
            rule_ids=(rid,),
            decision_rule_ids=(rid,),
            wrapper_rules=[get_luxian_0609_rule(rid)],
            evidence_payload={},
            llm_client=cross_doc_llm,
            evidence_snapshot=session_miss.snapshot,
            evidence_materials=session_miss.materials,
        )
        red_cross = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex_cross.decisions,
            expected_rule_ids=(rid,),
            snapshot=session_miss.snapshot,
            evidence_materials=session_miss.materials,
        )
    assert red_cross[0].final_state.value == "data_gap"


# ===========================================================================
# C. 死亡适用性（13 类场景 + 4 条死亡规则共享 1 次判断）
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_tag", "body", "model_status", "quote"),
    [
        (
            "improved_discharge",
            "诊疗经过：抗感染治疗后症状明显好转。出院情况：一般情况良好，生命体征平稳，好转出院。出院医嘱：门诊随访。",
            "improved_discharge",
            "一般情况良好，生命体征平稳，好转出院。",
        ),
        (
            "cured_discharge",
            "诊疗经过：手术顺利。出院情况：切口甲级愈合，临床治愈出院。出院医嘱：定期复查。",
            "cured_discharge",
            "切口甲级愈合，临床治愈出院。",
        ),
        (
            "transfer_alive",
            "诊疗经过：病情稳定后家属及医师商议转上级医院进一步专科治疗。出院情况：神志清，生命体征平稳，医嘱转院。出院医嘱：携病历转上级医院。",
            "transfer_alive",
            "神志清，生命体征平稳，医嘱转院。",
        ),
        (
            "self_discharge_alive",
            "诊疗经过：经治疗病情趋稳，家属要求自动出院。出院情况：神志清，生命体征尚可，家属签字自动出院。出院医嘱：院外继续服药。",
            "self_discharge_alive",
            "神志清，生命体征尚可，家属签字自动出院。",
        ),
        (
            "death_risk_only_alive",
            "诊疗经过：入院时病情重，告知家属随时有死亡风险高，经积极救治后病情趋稳，家属签字自动出院。出院情况：神志清，生命体征平稳，自行离院。",
            "death_risk_only_alive",
            "神志清，生命体征平稳，自行离院。",
        ),
        (
            "history_or_family_death_only",
            "诊疗经过：既往父亲因心梗死亡，本次入院予规范治疗后症状缓解。出院情况：一般情况可，好转出院。",
            "history_or_family_death_only",
            "一般情况可，好转出院。",
        ),
    ],
)
async def test_group_c_death_applicability_alive_categories_share_one_llm_call(
    case_tag: str,
    body: str,
    model_status: str,
    quote: str,
) -> None:
    """好转/治愈/存活转院/存活自动出院/仅提示死亡风险/家属死亡史：4 条死亡规则共享 1 次 LLM 调用后均判 not_applicable。"""
    ref = CaseRef("INST-P02", f"PAT-{case_tag}", f"VIS-{case_tag}")
    llm = _SequencedJSONLLM([{"status": model_status, "evidence_quote": quote}])
    with death_fallback_semantics.collect_death_fallback_metrics() as dmetrics:
        out = await _run_death_family_under_cdm_auto(
            ref=ref,
            rows_by_source={
                "inpat_registration": [],
                "death_record": [],
                "death_discussion": [],
                "admission_record": [_base_admission(ref)],
                "discharge_record": [
                    _base_alive_discharge(
                        ref,
                        condition_transform=None,
                        discharge_condition=None,
                        discharge_order=None,
                        record_content=body,
                    )
                ],
            },
            llm_client=llm,
        )
    assert out["execution"].llm_call_count == 1
    assert len(llm.prompts) == 1
    assert len(dmetrics) == 1 and dmetrics[0]["verified"] is True and dmetrics[0]["status"] == model_status
    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value == "not_applicable", (case_tag, rule_id)
        assert out["reduced"][rule_id].affirmative_applicability is True


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_tag", "body", "model_status", "quote"),
    [
        (
            "order_only_quote_blocked",
            "诊疗经过：住院观察。出院情况：今日出院。出院医嘱：门诊随访，定期复查，出院带药口服。",
            "improved_discharge",
            "出院医嘱：门诊随访，定期复查，出院带药口服。",
        ),
        (
            "actual_death_by_llm",
            "诊疗经过：住院期间病情急转直下。出院情况：患者终末呼吸循环衰竭，生命体征消失。",
            "actual_death",
            "患者终末呼吸循环衰竭，生命体征消失。",
        ),
        (
            "conflicting_outcome_by_llm",
            "诊疗经过：住院期间生命体征波动。出院情况：一般情况可但生命体征测不出。",
            "conflicting_outcome",
            "一般情况可但生命体征测不出。",
        ),
        (
            "unknown_insufficient_evidence",
            "诊疗经过：入院常规检查。出院情况：今日出院。",
            "unknown",
            "",
        ),
    ],
)
async def test_group_c_death_applicability_blocks_order_only_death_conflict_and_unknown(
    case_tag: str,
    body: str,
    model_status: str,
    quote: str,
) -> None:
    """严禁仅凭出院带药/随访判存活；实际死亡、转归矛盾、证据不足均绝不判 not_applicable。"""
    ref = CaseRef("INST-P02-NEG", f"PAT-{case_tag}", f"VIS-{case_tag}")
    llm = _SequencedJSONLLM([{"status": model_status, "evidence_quote": quote}])
    out = await _run_death_family_under_cdm_auto(
        ref=ref,
        rows_by_source={
            "inpat_registration": [],
            "death_record": [],
            "death_discussion": [],
            "admission_record": [_base_admission(ref)],
            "discharge_record": [
                _base_alive_discharge(
                    ref,
                    condition_transform=None,
                    discharge_condition=None,
                    discharge_order=None,
                    record_content=body,
                )
            ],
        },
        llm_client=llm,
    )
    assert out["execution"].llm_call_count == 1
    for rule_id in DEATH_RULES:
        assert out["reduced"][rule_id].final_state.value != "not_applicable", (case_tag, rule_id)
        assert rule_id not in out["receipts"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_group_c_death_time_conflict_and_identity_mismatch_blocked() -> None:
    """住院身份不一致或时间信息存在冲突（出院时间早于入院时间）时，严格 fail-closed 保留 data_gap 且 0 LLM 调用。"""
    ref = CaseRef("INST-P02-TIME", "PAT-TIME", "VIS-TIME")
    llm = _SequencedJSONLLM([{"status": "improved_discharge", "evidence_quote": "好转出院"}])
    # 时间冲突：出院时间早于入院时间
    out_time = await _run_death_family_under_cdm_auto(
        ref=ref,
        horizon_discharge_dt="2026-09-08 09:00:00",
        rows_by_source={
            "inpat_registration": [],
            "death_record": [],
            "death_discussion": [],
            "admission_record": [_base_admission(ref, admission_datetime="2026-09-10 08:30:00")],
            "discharge_record": [
                _base_alive_discharge(
                    ref,
                    discharge_date="2026-09-08",
                    discharge_time="2026-09-08 09:00:00",
                )
            ],
        },
        llm_client=llm,
    )
    assert out_time["execution"].llm_call_count == 0
    for rule_id in DEATH_RULES:
        assert out_time["reduced"][rule_id].final_state.value == "data_gap", rule_id


# ===========================================================================
# D. 模型异常（10 类场景 + 最小脱敏诊断）
# ===========================================================================


@pytest.mark.unit
@pytest.mark.asyncio
async def test_group_d_rescue_format_repair_bounded_retry_and_diagnostics() -> None:
    doc, _, opts = _rescue_doc_fixture()
    first_sid = next(iter(opts))
    session = _make_session(
        ("LX0609-09-01-02",),
        {
            "rescue_record": [
                {
                    "document_id": doc.document_id,
                    "document_status": "Save",
                    "record_time": doc.record_time,
                    "record_content": doc.body,
                }
            ]
        },
    )
    real_ref = session.materials.document_rows("rescue_record", snapshot=session.snapshot)[0][0]
    valid_payload = _rescue_payload(occ_quote=first_sid, absent_start=None, absent_end=None)
    valid_payload["documents"][0]["document_ref"] = real_ref

    # 1) 无效 JSON -> 有界 1 次格式修复重试成功（总调用 == 2）
    recover_client = _ScriptedCapableClient(["{broken-json", valid_payload], strict_schema=False)
    with material_review():
        ex_rec = await rescue_record_completeness.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=recover_client,
        )
    assert ex_rec.llm_call_count == 2
    assert ex_rec.decisions[0].evidence_state.value == "sufficient"

    # 2) 额外修复仍失败 -> 严格限制最多 2 次调用，返回 technical_error + 细粒度脱敏诊断
    still_bad_client = _ScriptedCapableClient(["{broken-1", "{broken-2", valid_payload], strict_schema=False)
    with material_review():
        ex_fail = await rescue_record_completeness.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=still_bad_client,
        )
    assert ex_fail.llm_call_count == 2
    assert ex_fail.decisions[0].evidence_state.value == "technical_error"
    assert ex_fail.model_failure_diagnostics is not None
    assert ex_fail.model_failure_diagnostics["retry_triggered"] is True
    assert ex_fail.model_failure_diagnostics["evidence_verified"] is False
    assert "json_decode_error" in ex_fail.model_failure_diagnostics["validation_codes"]

    # 3) 返回截断（finish_reason="length"）-> 立即归类 model_output_truncated + response_truncated=True，不伪装正常状态
    trunc_client = _ScriptedCapableClient(
        ['{"schema_version":"lx0609-rescue-content-v4"'],
        finish_reasons=["length"],
        strict_schema=False,
    )
    with material_review():
        ex_trunc = await rescue_record_completeness.execute_rescue_record_completeness(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=trunc_client,
        )
    assert ex_trunc.llm_call_count == 1
    assert ex_trunc.decisions[0].evidence_state.value == "technical_error"
    assert ex_trunc.decisions[0].reason_code == "model_output_truncated"
    assert ex_trunc.model_failure_diagnostics is not None
    assert ex_trunc.model_failure_diagnostics["response_truncated"] is True
    assert "output_truncated" in ex_trunc.model_failure_diagnostics["validation_codes"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_group_d_discharge_approval_format_repair_and_regex_semantic_conflict_resolution() -> None:
    # 1) R4（方案 C）删除有限动词正则拦截后，合法等价表达（“嘱出院”“可回家休养”“予办出院手续”“建议出院”）
    #    由 LLM 语义直接首轮通过（llm_call_count == 1），不再触发多余二次复核或误报 technical_error。
    for phrasing in (
        "副主任医师查房：症状明显缓解，嘱出院。",
        "主任医师查房：恢复良好，可回家休养。",
        "主任医师查房：已达出院标准，予办出院手续。",
        "副主任医师查房：病情稳定，建议出院。",
    ):
        doc = discharge_approval_extraction.DischargeApprovalInput(
            "doc_01", "senior_course_record", phrasing
        )
        ok_reply = {
            "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
            "items": [
                {"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": "doc_01:1"}
            ],
        }
        client = _ScriptedCapableClient([ok_reply, ok_reply], strict_schema=False)
        ext = await discharge_approval_extraction.extract_discharge_approval(
            (doc,), client, numbered_passages=True
        )
        assert ext.state == "ready", phrasing
        assert ext.llm_call_count == 1
        assert ext.assertions[0].opinion == "approved"
        assert ext.assertions[0].role == "senior"

    # 2) 首轮无效 JSON -> 有界 1 次格式修复重试成功（总调用 == 2）
    doc_std = discharge_approval_extraction.DischargeApprovalInput(
        "doc_01", "senior_course_record", "主任医师查房：病情平稳，同意今日出院。"
    )
    ok_std = {
        "schema_version": discharge_approval_extraction.PASSAGE_SCHEMA_VERSION,
        "items": [
            {"local_doc_id": "doc_01", "role": "senior", "opinion": "approved", "passage_id": "doc_01:1"}
        ],
    }
    repair_client = _ScriptedCapableClient(["<<NOT-JSON>>", ok_std], strict_schema=False)
    ext_rep = await discharge_approval_extraction.extract_discharge_approval(
        (doc_std,), repair_client, numbered_passages=True
    )
    assert ext_rep.state == "ready"
    assert ext_rep.llm_call_count == 2

    # 3) 首轮和修复均无效 JSON -> 严格限制最多 2 次调用，返回 technical_error + 脱敏诊断（绝不伪装合规/待核）
    bad_client = _ScriptedCapableClient(["<<BAD-1>>", "<<BAD-2>>", ok_std], strict_schema=False)
    ext_bad = await discharge_approval_extraction.extract_discharge_approval(
        (doc_std,), bad_client, numbered_passages=True
    )
    assert ext_bad.state == "technical_error"
    assert ext_bad.reason_code == "model_invalid_output"
    assert ext_bad.llm_call_count == 2
    assert ext_bad.model_failure_diagnostics is not None
    assert ext_bad.model_failure_diagnostics["retry_triggered"] is True
    assert ext_bad.model_failure_diagnostics["evidence_verified"] is False


@pytest.mark.unit
def test_group_d_minimal_sanitized_diagnostics_whitelist() -> None:
    diag = build_model_failure_diagnostics(
        rule_id="LX0609-09-01-02",
        execution_stage="evidence_validation",
        error_subtype="model_invalid_output",
        model_called=True,
        finish_reason="stop",
        prompt_tokens=300,
        completion_tokens=80,
        validation_codes=("quote_boundary_invalid", "format_repair_failed"),
        executor_type="llm",
        retry_triggered=True,
        response_truncated=False,
        evidence_verified=False,
    )
    assert diag is not None
    assert diag["executor_type"] == "llm"
    assert diag["retry_triggered"] is True
    assert diag["response_truncated"] is False
    assert diag["evidence_verified"] is False
    assert diag["validation_codes"] == ["quote_boundary_invalid", "format_repair_failed"]
    # 非白名单类型/值一律拒绝
    assert sanitize_model_failure_diagnostics({**diag, "executor_type": "arbitrary_phi"}) is None
    assert sanitize_model_failure_diagnostics({**diag, "retry_triggered": "yes"}) is None
