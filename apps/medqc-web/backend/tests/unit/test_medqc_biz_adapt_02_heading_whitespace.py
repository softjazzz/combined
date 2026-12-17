"""MEDQC-BIZ-ADAPT-02 文书栏目标题内部水平空白兼容永久回归测试。

全程仅使用人工脱敏合成病历与确定性模型替身：
- 零真实患者数据、零生产库连接、零真实大模型调用；
- 第一组：16 类栏目排版空白兼容（普通空格/全角空格/Tab/连续空格/混合空白/HTML &nbsp;/编号/方括号/additional_headings 等）；
- 第二组：13 类防误识别与边界保护（自然提及/外院引用/引号/括号/嵌套冒号/禁跨行拼接/重复标题/正文剂量保真/#210 全部反例 + _RULE_016_UNRESOLVED_HEADING 边界对照）；
- 第三组：LX0609-12-01-01 与 LX0609-01-01-02 真实规则入口端到端消费验证；
- 第四组：入院诊断/出院诊断/出院医嘱/出院带药/诊疗计划/既往史等其他栏目消费者回归。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from app.services.luxian_0609.cache_document_source_adapter import (
    document_diagnoses,
    enrich_discharge_document,
    explicit_sections,
    matches_document_diagnoses,
)
from app.services.luxian_0609.course_quality.rule_018 import _lx018_complaint_text
from app.services.luxian_0609.course_quality.rules_016_017 import (
    _RULE_016_ADMISSION_HEADINGS,
    _RULE_016_UNRESOLVED_HEADING,
    _rule_016_frozen_sections,
)
from app.services.luxian_0609.evidence_material import (
    Luxian0609EvidenceMaterialStore,
    SnapshotSourceRows,
    build_material_document_refs,
    build_material_snapshot_ref,
)
from app.services.luxian_0609.evidence_snapshot import (
    EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
    Luxian0609EvidenceSnapshot,
    SourceCompleteness,
    SourceObservation,
    SourceQueryState,
)
from app.services.luxian_0609.source_registry import (
    SOURCE_REGISTRY_VERSION,
    load_luxian_0609_source_registry,
    resolve_luxian_0609_physical_source_entry,
)
from app.services.material_review import material_review

from tests.unit.test_medqc_biz_adapt_01_regressions import (
    _StubModelDouble,
    _run_rules,
    _ts,
    _unknown_scope,
)

SHARED_HPI = (
    "患者3天前无明显诱因出现咳嗽、咳白黏痰，偶伴活动后气促，无发热、咯血及胸痛，"
    "院外未行系统诊治，症状持续无明显缓解，今就诊我院门诊以社区获得性肺炎收入院。"
)
DIFFERENT_CASE_CHAR = (
    "老年男性，急性起病，既往有慢性支气管炎病史10年，本次受凉后咳嗽咳黄脓痰伴低热，"
    "血常规白细胞13.2×10^9/L，胸部CT示右下肺斑片状渗出影。"
)


def _build_snapshot_and_store(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    scope_status: Mapping[str, str] | None = None,
):
    reg = load_luxian_0609_source_registry()
    obs = []
    sources: dict[str, SnapshotSourceRows] = {}
    all_refs: list[str] = []
    status_override = dict(scope_status or {})
    for key, raw_rows in rows_by_source.items():
        rows = tuple(dict(r) for r in raw_rows)
        entry = reg.get(key) or resolve_luxian_0609_physical_source_entry(key)
        qstate = SourceQueryState.AVAILABLE if rows else SourceQueryState.EMPTY
        comp = SourceCompleteness.COMPLETE
        mscope = _unknown_scope(
            status_override.get(key, "available" if rows else "empty_unconfirmed"),
            len(rows),
        )
        drefs = build_material_document_refs(key, rows)
        sref = build_material_snapshot_ref(
            source_key=key,
            query_version=entry.query_version,
            query_state=qstate,
            completeness=comp,
            document_refs=drefs,
            material_scope=mscope,
        )
        obs.append(
            SourceObservation(
                source_key=key,
                query_state=qstate,
                completeness=comp,
                record_count=len(rows),
                query_version=entry.query_version,
                snapshot_ref=sref,
            )
        )
        sources[key] = SnapshotSourceRows(
            source_key=key,
            rows=rows,
            truncated=False,
            limit_rows=1000,
            material_scope=mscope,
        )
        all_refs.extend(drefs)
    snap = Luxian0609EvidenceSnapshot.create(
        institute_id="SYN-CUST",
        patient_id="SYN-PAT",
        visit_id="SYN-VIS",
        snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=obs,
        facts=(),
        document_refs=all_refs,
        created_at="2026-12-10 12:00:00",
    )
    store = Luxian0609EvidenceMaterialStore(snapshot_hash=snap.snapshot_hash, _sources=sources)
    return snap, store


# ===========================================================================
# 第一组：栏目排版兼容（16 项）
# ===========================================================================


@pytest.mark.parametrize(
    ("raw_heading", "expected_label"),
    [
        # 1. 连续标题
        ("主诉", "主诉"),
        ("现病史", "现病史"),
        ("病例特点", "病例特点"),
        ("既往史", "既往史"),
        ("初步诊断", "初步诊断"),
        ("出院医嘱", "出院医嘱"),
        ("出院带药", "出院带药"),
        # 2. 普通半角空格
        ("主 诉", "主诉"),
        ("现 病 史", "现病史"),
        ("现病 史", "现病史"),
        ("病 例 特 点", "病例特点"),
        ("病例 特点", "病例特点"),
        ("既 往 史", "既往史"),
        ("初 步 诊 断", "初步诊断"),
        ("出 院 医 嘱", "出院医嘱"),
        ("出 院 带 药", "出院带药"),
        # 3. 全角空格
        ("主\u3000诉", "主诉"),
        ("病\u3000例\u3000特\u3000点", "病例特点"),
        # 4. Tab
        ("主\t诉", "主诉"),
        ("病\t例\t特\t点", "病例特点"),
        # 5. 连续空格
        ("主   诉", "主诉"),
        ("病  例   特  点", "病例特点"),
        # 6. 混合水平空白（空格 + Tab + 全角空格 + NBSP）
        ("主 \t\u3000\u00a0诉", "主诉"),
        ("病 \t例\u3000特\u00a0点", "病例特点"),
    ],
)
def test_group1_heading_horizontal_whitespace_normalization(
    raw_heading: str, expected_label: str
) -> None:
    text = f"住院文书 {raw_heading}：测试合成内容。 诊疗计划：继续观察。"
    sections = explicit_sections(text)
    assert sections[0] == (expected_label, "测试合成内容。")
    assert sections[1] == ("诊疗计划", "继续观察。")


def test_group1_colons_numbering_brackets_html_and_additional_headings() -> None:
    # 7. 半角冒号 / 8. 全角冒号 / 9. 连续冒号
    assert explicit_sections("入院记录 主 诉:反复咳嗽3天。 现 病 史：:发热伴咳痰。") == (
        ("主诉", "反复咳嗽3天。"),
        ("现病史", "发热伴咳痰。"),
    )
    assert explicit_sections("首次病程 病 例 特 点:：老年男性，急性起病。 体 格 检 查：:双肺呼吸音粗。") == (
        ("病例特点", "老年男性，急性起病。"),
        ("体格检查", "双肺呼吸音粗。"),
    )

    # 10. 中文编号与数字编号
    numbered = (
        "一、主 诉：右下腹痛2天。\n"
        "二、现 病 史：患者2天前起腹痛。\n"
        "1.病 例 特 点：青年男性，转移性右下腹痛。\n"
        "（2）初 步 诊 断：急性阑尾炎。"
    )
    assert explicit_sections(numbered) == (
        ("主诉", "右下腹痛2天。"),
        ("现病史", "患者2天前起腹痛。"),
        ("病例特点", "青年男性，转移性右下腹痛。"),
        ("初步诊断", "急性阑尾炎。"),
    )

    # 11. 方括号标题（含括号内侧空白与字间空白）
    bracketed = "入院记录 【主 诉】右下腹痛2天。 [ 病 例 特 点 ]：青年男性，急性起病。 【 既 往 史 】：否认手术史。"
    assert explicit_sections(bracketed) == (
        ("主诉", "右下腹痛2天。"),
        ("病例特点", "青年男性，急性起病。"),
        ("既往史", "否认手术史。"),
    )

    # 12. HTML 标签内的标题 & 13. HTML 不换行空格 (&nbsp; / \u00a0)
    html_doc = (
        "<div><p>主&nbsp;诉：反复胸闷3天。</p>"
        "<p><span>病&nbsp;例&nbsp;特&nbsp;点：</span>中年男性，劳力性胸闷。</p>"
        "<table><tr><td>出&nbsp;院&nbsp;医&nbsp;嘱：阿司匹林 100 mg po qd。</td></tr></table></div>"
    )
    assert explicit_sections(html_doc) == (
        ("主诉", "反复胸闷3天。"),
        ("病例特点", "中年男性，劳力性胸闷。"),
        ("出院医嘱", "阿司匹林 100 mg po qd。"),
    )
    assert explicit_sections("入院记录 主\u00a0诉：胸闷3天。 现\u00a0病\u00a0史：劳累后加重。") == (
        ("主诉", "胸闷3天。"),
        ("现病史", "劳累后加重。"),
    )

    # 14. 多个不同栏目在同一连续单行正文中
    single_line = (
        f"入院记录 主 诉：反复咳嗽咳痰3天。 现 病 史：{SHARED_HPI} "
        "既 往 史：否认高血压。 初 步 诊 断：1.社区获得性肺炎。 诊 疗 计 划：抗感染治疗。"
    )
    assert [k for k, _ in explicit_sections(single_line)] == [
        "主诉", "现病史", "既往史", "初步诊断", "诊疗计划",
    ]

    # 15. additional_headings 的内部空白
    adm_with_extra = (
        f"入院记录 主 诉：咳嗽3天。 现 病 史：{SHARED_HPI} "
        "个 人 史：否认吸烟史。 婚 育 史：已婚已育。 家 族 史：否认遗传病史。"
    )
    secs = explicit_sections(adm_with_extra, additional_headings=_RULE_016_ADMISSION_HEADINGS)
    assert secs == (
        ("主诉", "咳嗽3天。"),
        ("现病史", SHARED_HPI),
        ("个人史", "否认吸烟史。"),
        ("婚育史", "已婚已育。"),
        ("家族史", "否认遗传病史。"),
    )

    # 16. 标题内部空白与栏目外部空白同时存在
    outer_and_inner = "   主 诉   ：   咳嗽3天。   \t  病 例 特 点  ：:   老年男性。  "
    assert explicit_sections(outer_and_inner) == (
        ("主诉", "咳嗽3天。"),
        ("病例特点", "老年男性。"),
    )


# ===========================================================================
# 第二组：防止误识别与安全边界（13 项 + #210 反例 + _RULE_016_UNRESOLVED_HEADING 对照）
# ===========================================================================


def test_group2_anti_false_positive_and_no_cross_line_splicing() -> None:
    # 1. 正文自然提及（无冒号或正文紧贴）
    prose = "患者既往主 诉胸痛已缓解，此次病 例 特 点与前次不同，未见新发症状。"
    assert explicit_sections(prose) == ()
    glued = "患者陈述主 诉：胸痛3天，复述病 例 特 点：发热。"
    assert explicit_sections(glued) == ()

    # 2. 外院病历引用 & 6. 嵌套冒号（含普通/方括号/换行/内部空白全部组合）
    for nested_text in (
        f"外院病历摘录：现 病 史：{SHARED_HPI}",
        f"外院病历摘录：【现 病 史】：{SHARED_HPI}",
        f"外院病历摘录：\n现 病 史：{SHARED_HPI}",
        f"外院病历摘录：\n【现 病 史】{SHARED_HPI}",
        "外院病历摘录：主 诉：右下腹痛3天。",
        "外院病历摘录：【主 诉】：右下腹痛3天。",
        "外院病历摘录：\n主 诉：右下腹痛3天。",
        "外院病历摘录：&nbsp;主&nbsp;诉：右下腹痛3天。",
    ):
        assert explicit_sections(nested_text) == (), f"nested heading leaked: {nested_text!r}"

    # 3. 引号中的栏目
    assert explicit_sections("上级医师指出“主 诉：右下腹痛3天”需进一步核实。") == ()
    assert explicit_sections('病程提及"病 例 特 点：发热3天"字样。') == ()
    assert explicit_sections("引用「现 病 史：咳嗽3天」片段。") == ()

    # 4. 括号中的栏目
    assert explicit_sections("入院评估（主 诉：胸痛3天）待补充。") == ()
    assert explicit_sections("记录说明(病 例 特 点：老年男性)仅作参考。") == ()

    # 5. 上级医师引述
    assert explicit_sections("主任医师查房引述外院记录：主 诉：发热2天。") == ()
    assert explicit_sections("副主任医师复核旧病历：“现 病 史：咳嗽1周”。") == ()

    # 7. 不同段落中的文字严禁跨行拼成标题
    assert explicit_sections("第一段末尾主\n诉：右下腹痛3天。") == ()
    assert explicit_sections("前文提及病\r\n例特点：老年男性。") == ()
    assert explicit_sections("患者病例\n特点：慢性病程。") == ()
    assert explicit_sections("患者现病\n史：反复咳嗽。") == ()

    # 8. 空栏目（不吞并后续栏目）
    assert explicit_sections("入院记录 主 诉：   现 病 史：咳嗽3天。 既 往 史：无。") == (
        ("主诉", ""),
        ("现病史", "咳嗽3天。"),
        ("既往史", "无。"),
    )

    # 9. 重复栏目 & 10. 正常标题与内部空白标题重复（均归入同一标准名称，保留全部候选）
    dup_spaced = "入院记录 主 诉：咳嗽3天。 现病史：略。 主 诉：发热2天。"
    assert [k for k, _ in explicit_sections(dup_spaced)].count("主诉") == 2

    dup_mixed = "入院记录 主诉：咳嗽3天。 现病史：略。 主 诉：发热2天。"
    assert [k for k, _ in explicit_sections(dup_mixed)].count("主诉") == 2

    dup_case_char = f"首次病程 病例特点：{SHARED_HPI} 病 例 特 点：{DIFFERENT_CASE_CHAR}"
    assert [k for k, _ in explicit_sections(dup_case_char)].count("病例特点") == 2

    # 11. 正文中的药物剂量、数字、英文与单位严禁被改写
    dosage_body = "予头孢呋辛 1.5 g ivgtt q12h，氨溴索 30 mg iv bid，阿司匹林肠溶片 100 mg po qd（0.5 片 qod）。"
    doc_with_dose = f"出院记录 出 院 医 嘱：{dosage_body} 随 访 计 划：2周后门诊复查。"
    secs = dict(explicit_sections(doc_with_dose))
    assert secs["出院医嘱"] == dosage_body
    assert "1.5 g ivgtt q12h" in secs["出院医嘱"]
    assert "0.5 片 qod" in secs["出院医嘱"]

    # 12. 主诉不能吞并后续现病史
    doc_boundary = f"入院记录 主 诉：反复咳嗽咳痰3天。 现 病 史：{SHARED_HPI} 既 往 史：无。"
    secs_b = dict(explicit_sections(doc_boundary))
    assert secs_b["主诉"] == "反复咳嗽咳痰3天。"
    assert "现病史" not in secs_b["主诉"]
    assert secs_b["现病史"] == SHARED_HPI


def test_group2_rule016_unresolved_heading_guard_preserved_boundaries() -> None:
    """补充要求 #4：保留 _RULE_016_UNRESOLVED_HEADING 保护，用合成样本验证五类边界。"""
    # (a) 正常叙述（无未识别子标题）-> 成对提取成功
    adm_clean = {
        "document_id": "ADM_CLEAN",
        "history_of_present_illness": None,
        "record_content": f"入院记录 主 诉：咳嗽3天。 现 病 史：{SHARED_HPI} 既 往 史：否认高血压。",
    }
    fc_clean = {
        "document_id": "FC_CLEAN",
        "case_characteristic": None,
        "record_content": f"首次病程 主 诉：咳嗽3天。 病 例 特 点：{SHARED_HPI} 体 格 检 查：双肺呼吸音粗。",
    }
    snap, store = _build_snapshot_and_store({"admission_record": [adm_clean], "first_course_record": [fc_clean]})
    with material_review():
        res_clean = _rule_016_frozen_sections(snap, store)
    assert res_clean is not None

    # (b) 真实已定义的下一栏目（带内部空白，如 体 格 检 查 / 辅 助 检 查 / 既 往 史）-> 正确切分，不触发未解析栏目拒绝
    fc_next_known = {
        "document_id": "FC_NEXT",
        "case_characteristic": None,
        "record_content": (
            f"首次病程 主 诉：咳嗽3天。 病 例 特 点：{SHARED_HPI} "
            "辅 助 检 查：血常规白细胞升高。 初 步 诊 断：社区获得性肺炎。"
        ),
    }
    snap_n, store_n = _build_snapshot_and_store({"admission_record": [adm_clean], "first_course_record": [fc_next_known]})
    with material_review():
        res_next = _rule_016_frozen_sections(snap_n, store_n)
    assert res_next is not None
    assert "辅助检查" not in res_next[0]["first_course_record"][0]["case_characteristic"]

    # (c) 未识别内部子标题（如 。门诊查： / 。查体： / 。拟诊讨论：）-> 保护保留，仍保守拒绝
    fc_inner_sub = {
        "document_id": "FC_SUB",
        "case_characteristic": None,
        "record_content": (
            f"首次病程 病 例 特 点：{SHARED_HPI}拟诊讨论：患者老年男性，考虑肺炎。 初 步 诊 断：肺炎。"
        ),
    }
    extracted_sub = [v for k, v in explicit_sections(fc_inner_sub["record_content"]) if k == "病例特点"]
    assert len(extracted_sub) == 1
    assert _RULE_016_UNRESOLVED_HEADING.search(extracted_sub[0]) is not None
    snap_s, store_s = _build_snapshot_and_store({"admission_record": [adm_clean], "first_course_record": [fc_inner_sub]})
    with material_review():
        assert _rule_016_frozen_sections(snap_s, store_s) is None

    # (d) 重复标题（正常 + 内部空白）-> 保守拒绝
    fc_dup = {
        "document_id": "FC_DUP",
        "case_characteristic": None,
        "record_content": f"首次病程 病例特点：{SHARED_HPI} 病 例 特 点：{DIFFERENT_CASE_CHAR}",
    }
    snap_d, store_d = _build_snapshot_and_store({"admission_record": [adm_clean], "first_course_record": [fc_dup]})
    with material_review():
        assert _rule_016_frozen_sections(snap_d, store_d) is None

    # (e) 正文引用（外院病历摘录）-> 不提取、保守拒绝
    adm_quote = {
        "document_id": "ADM_Q",
        "history_of_present_illness": None,
        "record_content": f"入院记录 外院病历摘录：现 病 史：{SHARED_HPI}",
    }
    snap_q, store_q = _build_snapshot_and_store({"admission_record": [adm_quote], "first_course_record": [fc_clean]})
    with material_review():
        assert _rule_016_frozen_sections(snap_q, store_q) is None


# ===========================================================================
# 第三组：真实业务规则消费验证（LX0609-12-01-01 & LX0609-01-01-02）
# ===========================================================================


@pytest.mark.asyncio
async def test_group3_rule_12_01_01_end_to_end_consumption(monkeypatch: pytest.MonkeyPatch) -> None:
    scopes = {
        "admission_record": _unknown_scope("available", 1),
        "first_course_record": _unknown_scope("available", 1),
    }

    # 1. 结构化字段为空，正文栏目完整（病 例 特 点）且完全相同 -> non_compliant
    adm_same = {
        "document_id": "ADM-1",
        "document_title": "入院记录",
        "record_time": _ts(3600),
        "history_of_present_illness": None,
        "record_content": (
            f"入院记录 主 诉：反复咳嗽咳痰3天。 现病史：{SHARED_HPI} "
            "既往史：否认高血压糖尿病。 初步诊断：1.社区获得性肺炎。"
        ),
    }
    fc_same = {
        "document_id": "FC-1",
        "document_title": "首次病程记录",
        "record_time": _ts(7200),
        "case_characteristic": None,
        "record_content": (
            f"首次病程记录 主 诉：反复咳嗽咳痰3天。 病 例 特 点：{SHARED_HPI} "
            "体格检查：双肺呼吸音粗。 初步诊断：1.社区获得性肺炎。 诊疗计划：抗感染治疗。"
        ),
    }
    snap, store = _build_snapshot_and_store({"admission_record": [adm_same], "first_course_record": [fc_same]})
    with material_review():
        paired = _rule_016_frozen_sections(snap, store)
    assert paired is not None
    assert paired[0]["admission_record"][0]["history_of_present_illness"] == SHARED_HPI
    assert paired[0]["first_course_record"][0]["case_characteristic"] == SHARED_HPI

    res_copy = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-12-01-01",),
        tables={"admission_record": [adm_same], "first_course_record": [fc_same]},
        scopes=scopes,
    )
    assert res_copy["LX0609-12-01-01"]["status"] == "non_compliant"
    assert res_copy["LX0609-12-01-01"]["reason_code"] == "requirement_violated"

    # 2. 结构化字段为空，正文栏目完整但内容不同 -> compliant
    fc_diff = {
        **fc_same,
        "document_id": "FC-2",
        "record_content": (
            f"首次病程记录 主 诉：反复咳嗽咳痰3天。 病 例 特 点：{DIFFERENT_CASE_CHAR} "
            "体格检查：双肺呼吸音粗。 初步诊断：1.社区获得性肺炎。"
        ),
    }
    res_ok = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-12-01-01",),
        tables={"admission_record": [adm_same], "first_course_record": [fc_diff]},
        scopes=scopes,
    )
    assert res_ok["LX0609-12-01-01"]["status"] == "compliant"
    assert res_ok["LX0609-12-01-01"]["reason_code"] == "requirement_satisfied"

    # 3. 只有主诉而无病例特点 -> data_gap
    fc_no_char = {
        **fc_same,
        "document_id": "FC-3",
        "record_content": "首次病程记录 主 诉：反复咳嗽咳痰3天。 体格检查：双肺呼吸音粗。 初步诊断：肺炎。",
    }
    res_no_char = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-12-01-01",),
        tables={"admission_record": [adm_same], "first_course_record": [fc_no_char]},
        scopes=scopes,
    )
    assert res_no_char["LX0609-12-01-01"]["status"] == "data_gap"
    assert res_no_char["LX0609-12-01-01"]["reason_code"] == "required_field_missing"

    # 4. 缺少现病史 -> data_gap
    adm_no_hpi = {
        **adm_same,
        "document_id": "ADM-2",
        "record_content": "入院记录 主 诉：反复咳嗽咳痰3天。 既往史：无。 初步诊断：肺炎。",
    }
    res_no_hpi = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-12-01-01",),
        tables={"admission_record": [adm_no_hpi], "first_course_record": [fc_same]},
        scopes=scopes,
    )
    assert res_no_hpi["LX0609-12-01-01"]["status"] == "data_gap"
    assert res_no_hpi["LX0609-12-01-01"]["reason_code"] == "required_field_missing"

    # 5. 同名栏目重复（病例特点 + 病 例 特 点）产生歧义 -> 保守 data_gap
    fc_dup = {
        **fc_same,
        "document_id": "FC-4",
        "record_content": (
            f"首次病程记录 病例特点：{SHARED_HPI} 病 例 特 点：{DIFFERENT_CASE_CHAR} 初步诊断：肺炎。"
        ),
    }
    res_dup = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-12-01-01",),
        tables={"admission_record": [adm_same], "first_course_record": [fc_dup]},
        scopes=scopes,
    )
    assert res_dup["LX0609-12-01-01"]["status"] == "data_gap"
    assert res_dup["LX0609-12-01-01"]["reason_code"] == "required_field_missing"

    # 6. 作废或截断文书不能用于比较 -> data_gap
    fc_void = {**fc_same, "document_id": "FC-5", "document_status": "作废"}
    res_void = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-12-01-01",),
        tables={"admission_record": [adm_same], "first_course_record": [fc_void]},
        scopes=scopes,
    )
    assert res_void["LX0609-12-01-01"]["status"] == "data_gap"

    fc_trunc = {
        **fc_same,
        "document_id": "FC-6",
        "record_content": f"首次病程记录 病 例 特 点：{SHARED_HPI}...[内容截断]",
    }
    res_trunc = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-12-01-01",),
        tables={"admission_record": [adm_same], "first_course_record": [fc_trunc]},
        scopes=scopes,
    )
    assert res_trunc["LX0609-12-01-01"]["status"] == "data_gap"


@pytest.mark.asyncio
async def test_group3_rule_01_01_02_end_to_end_consumption(monkeypatch: pytest.MonkeyPatch) -> None:
    scopes_ok = {
        "admission_record": _unknown_scope("available", 1),
        "diagnosis": _unknown_scope("empty_unconfirmed", 0),
    }

    # 1. 结构化主诉为空，入院记录存在 "主 诉" + "初 步 诊 断" -> 读取真实主诉并调用确定性模型替身
    adm_spaced = {
        "document_id": "ADM-18-1",
        "document_title": "入院记录",
        "record_time": _ts(3600),
        "chief_complaint": None,
        "record_content": (
            f"入院记录 主 诉：右下腹痛3天。 现 病 史：{SHARED_HPI} "
            "既 往 史：否认手术史。 初 步 诊 断：1.急性阑尾炎。"
        ),
    }
    assert _lx018_complaint_text({"admission_record": [adm_spaced]}) == "右下腹痛3天"

    stub_ok = _StubModelDouble(relation="supports")
    res_ok = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-01-01-02",),
        tables={"admission_record": [adm_spaced], "diagnosis": []},
        scopes=scopes_ok,
        missing_tables=frozenset({"admission_record_diagnosis"}),
        llm_client=stub_ok,
    )
    assert len(stub_ok.calls) == 1
    assert "右下腹痛3天" in stub_ok.calls[0]
    assert res_ok["LX0609-01-01-02"]["status"] == "compliant"
    assert res_ok["LX0609-01-01-02"]["reason_code"] == "requirement_satisfied"

    # 2. 入院记录没有主诉、只有首次病程存在 "主 诉" -> 绝不允许跨文书借用
    adm_no_cc = {
        "document_id": "ADM-18-2",
        "document_title": "入院记录",
        "record_time": _ts(3600),
        "chief_complaint": None,
        "record_content": f"入院记录 现 病 史：{SHARED_HPI} 初 步 诊 断：1.急性阑尾炎。",
    }
    fc_has_cc = {
        "document_id": "FC-18-2",
        "document_title": "首次病程记录",
        "record_time": _ts(7200),
        "record_content": "首次病程记录 主 诉：右下腹痛3天。 病 例 特 点：青年男性。",
    }
    stub_no_borrow = _StubModelDouble(relation="supports")
    res_no_borrow = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-01-01-02",),
        tables={
            "admission_record": [adm_no_cc],
            "first_course_record": [fc_has_cc],
            "diagnosis": [],
        },
        scopes={**scopes_ok, "first_course_record": _unknown_scope("available", 1)},
        missing_tables=frozenset({"admission_record_diagnosis"}),
        llm_client=stub_no_borrow,
    )
    assert len(stub_no_borrow.calls) == 0
    assert res_no_borrow["LX0609-01-01-02"]["status"] == "data_gap"
    assert res_no_borrow["LX0609-01-01-02"]["reason_code"] == "required_field_missing"

    # 3. 有 "主 诉" 但缺少必要诊断来源 -> 不得强制恢复明确结论
    adm_no_diag = {
        "document_id": "ADM-18-3",
        "document_title": "入院记录",
        "record_time": _ts(3600),
        "chief_complaint": None,
        "record_content": f"入院记录 主 诉：右下腹痛3天。 现 病 史：{SHARED_HPI}",
    }
    stub_no_diag = _StubModelDouble(relation="supports")
    res_no_diag = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-01-01-02",),
        tables={"admission_record": [adm_no_diag], "diagnosis": []},
        scopes=scopes_ok,
        missing_tables=frozenset({"admission_record_diagnosis"}),
        llm_client=stub_no_diag,
    )
    assert len(stub_no_diag.calls) == 0
    assert res_no_diag["LX0609-01-01-02"]["status"] == "data_gap"
    assert res_no_diag["LX0609-01-01-02"]["reason_code"] == "source_unavailable"

    # 4. 入院记录同时存在 "主诉" 与 "主 诉" 重复 -> 保守 data_gap，不调用模型
    adm_dup_cc = {
        **adm_spaced,
        "document_id": "ADM-18-4",
        "record_content": "入院记录 主诉：腹痛2天。 主 诉：腹痛3天。 初 步 诊 断：1.急性阑尾炎。",
    }
    stub_dup = _StubModelDouble(relation="supports")
    res_dup = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-01-01-02",),
        tables={"admission_record": [adm_dup_cc], "diagnosis": []},
        scopes=scopes_ok,
        missing_tables=frozenset({"admission_record_diagnosis"}),
        llm_client=stub_dup,
    )
    assert len(stub_dup.calls) == 0
    assert res_dup["LX0609-01-01-02"]["status"] == "data_gap"
    assert res_dup["LX0609-01-01-02"]["reason_code"] == "required_field_missing"


# ===========================================================================
# 第四组：其他现有栏目消费者回归
# ===========================================================================


def test_group4_other_section_consumers_and_standard_format_invariance() -> None:
    # 1. 入院诊断 / 初步诊断 / 出院诊断（含内部空白与 matches_document_diagnoses 闭环）
    adm_doc = {
        "document_id": "ADM-D1",
        "record_content": "入院记录 主 诉：咳嗽3天。 入 院 诊 断：1.社区获得性肺炎 2.原发性高血压。",
    }
    adm_diags = document_diagnoses("admission_record_diagnosis", (adm_doc,))
    assert [r["diagnosis_name"] for r in adm_diags] == ["社区获得性肺炎", "原发性高血压。"]
    assert all(r["source_section"] == "入院诊断" for r in adm_diags)
    assert matches_document_diagnoses("admission_record_diagnosis", adm_doc, adm_diags)

    dis_doc = {
        "document_id": "DIS-D1",
        "record_content": (
            "出院记录 出 院 诊 断：1.社区获得性肺炎。 "
            "诊 疗 经 过：抗感染治疗后好转。 "
            "出 院 医 嘱：阿司匹林肠溶片 100 mg po qd，连服30天。 "
            "随 访 计 划：2周后心内科门诊复查。"
        ),
    }
    dis_diags = document_diagnoses("discharge_record_diagnosis", (dis_doc,))
    assert [r["diagnosis_name"] for r in dis_diags] == ["社区获得性肺炎。"]
    assert dis_diags[0]["source_section"] == "出院诊断"
    assert matches_document_diagnoses("discharge_record_diagnosis", dis_doc, dis_diags)

    # 2. 出院医嘱 / 出院带药（enrich_discharge_document）
    enriched_order = enrich_discharge_document(dis_doc)
    assert enriched_order["discharge_order"] == "阿司匹林肠溶片 100 mg po qd，连服30天。"
    assert enriched_order["discharge_order_source"] == "record_content:出院医嘱"

    dis_med = {
        "document_id": "DIS-D2",
        "record_content": "出院记录 出 院 带 药：氯吡格雷 75 mg po qd，14天。 医 师 签 名：王医师",
    }
    enriched_med = enrich_discharge_document(dis_med)
    assert enriched_med["discharge_order"] == "氯吡格雷 75 mg po qd，14天。"
    assert enriched_med["discharge_order_source"] == "record_content:出院带药"

    # 正常与带空白同现出院医嘱 -> 视为重复歧义，不猜选
    dis_dup_order = {
        "document_id": "DIS-D3",
        "record_content": "出院记录 出院医嘱：低盐饮食。 出 院 医 嘱：阿司匹林 100 mg po qd。",
    }
    assert "discharge_order" not in enrich_discharge_document(dis_dup_order)

    # 3. 诊疗计划 / 既往史 / 标准无空白文书结果完全不变
    standard_doc = (
        "主诉：反复胸闷1周。\n"
        f"现病史：{SHARED_HPI}\n"
        "既往史：高血压病史5年。\n"
        "初步诊断：1.冠心病\n"
        "诊疗计划：1.完善心电图；2.口服阿司匹林 100 mg qd。"
    )
    assert explicit_sections(standard_doc) == (
        ("主诉", "反复胸闷1周。"),
        ("现病史", SHARED_HPI),
        ("既往史", "高血压病史5年。"),
        ("初步诊断", "1.冠心病"),
        ("诊疗计划", "1.完善心电图；2.口服阿司匹林 100 mg qd。"),
    )


# ===========================================================================
# 第五组（R2-FINAL）：多栏目外层冒号嵌套、跨句闭合括号引用与闭合后恢复（真实规则入口）
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_label", "adm_text", "expected_labels", "expected_status", "expected_reason"),
    [
        # Codex-PR212-d16342ef7-probe.py 原始四场景（输入与预期原样固化）
        (
            "codex_probe_1_normal_hospital",
            f"入院记录 主 诉：咳嗽。 现 病 史：{SHARED_HPI} 既 往 史：无。",
            ["主诉", "现病史", "既往史"],
            "non_compliant",
            "requirement_violated",
        ),
        (
            "codex_probe_2_outer_colon_multi_section",
            f"外院病历摘录：主 诉：咳嗽 现 病 史：{SHARED_HPI} 既 往 史：无。",
            [],
            "data_gap",
            "required_field_missing",
        ),
        (
            "codex_probe_3_chinese_paren_multi_section_with_period",
            f"入院记录（外院资料 主 诉：咳嗽。 现 病 史：{SHARED_HPI} 既 往 史：无。）",
            [],
            "data_gap",
            "required_field_missing",
        ),
        (
            "codex_probe_4_quote_multi_section",
            f"入院记录“主 诉：咳嗽。 现 病 史：{SHARED_HPI} 既 往 史：无。”",
            [],
            "data_gap",
            "required_field_missing",
        ),
        # 同类结构扩展对照：同行带句号的外层冒号多栏目、英文括号跨句多栏目、引号括号互嵌
        (
            "outer_colon_multi_section_with_period",
            f"外院病历摘录：主 诉：咳嗽。 现 病 史：{SHARED_HPI} 既 往 史：无。",
            [],
            "data_gap",
            "required_field_missing",
        ),
        (
            "ascii_paren_multi_section_with_period",
            f"入院记录(外院资料 主 诉：咳嗽。 现 病 史：{SHARED_HPI} 既 往 史：无。)",
            [],
            "data_gap",
            "required_field_missing",
        ),
        (
            "quote_nested_inside_paren_multi_section",
            f"入院记录（外院资料“主 诉：咳嗽。” 现 病 史：{SHARED_HPI} 既 往 史：无。）",
            [],
            "data_gap",
            "required_field_missing",
        ),
        (
            "paren_nested_inside_quote_multi_section",
            f"入院记录“外院资料（主 诉：咳嗽。） 现 病 史：{SHARED_HPI} 既 往 史：无。”",
            [],
            "data_gap",
            "required_field_missing",
        ),
        # 引用明确闭合后，正常本院顶层栏目必须恢复识别（不同正文 -> 合规）
        (
            "closed_paren_quote_then_real_sections_compliant",
            (
                f"入院记录（外院资料 主 诉：旧咳嗽。 现 病 史：{SHARED_HPI} 既 往 史：无。） "
                f"主 诉：反复咳嗽咳痰3天。 现 病 史：{DIFFERENT_CASE_CHAR} 既 往 史：否认高血压。"
            ),
            ["主诉", "现病史", "既往史"],
            "compliant",
            "requirement_satisfied",
        ),
        (
            "closed_quote_then_real_sections_compliant",
            (
                f"入院记录“主 诉：旧咳嗽。 现 病 史：{SHARED_HPI}” "
                f"主 诉：反复咳嗽咳痰3天。 现 病 史：{DIFFERENT_CASE_CHAR} 既 往 史：否认高血压。"
            ),
            ["主诉", "现病史", "既往史"],
            "compliant",
            "requirement_satisfied",
        ),
        # 单个未闭合异常括号不得废弃整篇文书其余有效内容
        (
            "stray_unclosed_paren_before_sentence_end_does_not_wipe_document",
            (
                f"姓名：合成甲（男 年龄：52岁。 "
                f"主 诉：反复咳嗽咳痰3天。 现 病 史：{DIFFERENT_CASE_CHAR} 既 往 史：否认高血压。"
            ),
            ["主诉", "现病史", "既往史"],
            "compliant",
            "requirement_satisfied",
        ),
        # 正常本院单行连续栏目（不同正文 -> 正常合规）
        (
            "normal_single_line_different_body_compliant",
            f"入院记录 主 诉：反复咳嗽咳痰3天。 现 病 史：{DIFFERENT_CASE_CHAR} 既 往 史：无。",
            ["主诉", "现病史", "既往史"],
            "compliant",
            "requirement_satisfied",
        ),
    ],
)
async def test_group5_r2_multi_section_quote_and_paren_attribution_rule_016(
    monkeypatch: pytest.MonkeyPatch,
    case_label: str,
    adm_text: str,
    expected_labels: list[str],
    expected_status: str,
    expected_reason: str,
) -> None:
    assert [label for label, _ in explicit_sections(adm_text)] == expected_labels, case_label
    tables = {
        "admission_record": [
            {
                "document_id": "ADM-R2-1",
                "document_title": "入院记录",
                "record_time": _ts(3600),
                "history_of_present_illness": None,
                "record_content": adm_text,
            }
        ],
        "first_course_record": [
            {
                "document_id": "FC-R2-1",
                "document_title": "首次病程记录",
                "record_time": _ts(7200),
                "case_characteristic": None,
                "record_content": f"首次病程记录 病 例 特 点：{SHARED_HPI} 体格检查：示例。",
            }
        ],
    }
    scopes = {k: _unknown_scope("available", 1) for k in tables}
    res = await _run_rules(monkeypatch, rule_ids=("LX0609-12-01-01",), tables=tables, scopes=scopes)
    item = res["LX0609-12-01-01"]
    assert (item["status"], item["reason_code"]) == (expected_status, expected_reason), case_label


@pytest.mark.asyncio
async def test_group5_r2_closed_quote_recovery_and_nested_block_rule_018(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scopes_ok = {
        "admission_record": _unknown_scope("available", 1),
        "diagnosis": _unknown_scope("empty_unconfirmed", 0),
    }

    # 1. 括号内多栏目外院引用闭合后，正常本院主诉与初诊恢复提取并正常进入 01-01-02
    adm_recovered = {
        "document_id": "ADM-R2-18-1",
        "chief_complaint": None,
        "record_content": (
            "入院记录（外院资料 主 诉：旧头痛1月。 现 病 史：外院病史。） "
            "主 诉：右下腹痛3天。 初 步 诊 断：1.急性阑尾炎。"
        ),
    }
    stub_ok = _StubModelDouble(relation="supports")
    res_ok = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-01-01-02",),
        tables={"admission_record": [adm_recovered], "diagnosis": []},
        scopes=scopes_ok,
        missing_tables=frozenset({"admission_record_diagnosis"}),
        llm_client=stub_ok,
    )
    assert len(stub_ok.calls) == 1
    assert res_ok["LX0609-01-01-02"]["status"] == "compliant"
    assert res_ok["LX0609-01-01-02"]["reason_code"] == "requirement_satisfied"

    # 2. 外层冒号多栏目引用在 01-01-02 中零模型调用且保持 data_gap
    adm_nested = {
        "document_id": "ADM-R2-18-2",
        "chief_complaint": None,
        "record_content": (
            "外院病历摘录：主 诉：咳嗽3天 现 病 史：外院治疗无好转。 初 步 诊 断：1.肺炎。"
        ),
    }
    stub_zero = _StubModelDouble(relation="supports")
    res_nested = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-01-01-02",),
        tables={"admission_record": [adm_nested], "diagnosis": []},
        scopes=scopes_ok,
        missing_tables=frozenset({"admission_record_diagnosis"}),
        llm_client=stub_zero,
    )
    assert len(stub_zero.calls) == 0
    assert res_nested["LX0609-01-01-02"]["status"] == "data_gap"
    assert res_nested["LX0609-01-01-02"]["reason_code"] in {
        "required_field_missing",
        "source_unavailable",
    }
