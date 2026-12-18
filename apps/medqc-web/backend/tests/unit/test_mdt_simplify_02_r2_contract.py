"""MDT-SIMPLIFY-02-R2 新契约永久回归测试。

覆盖：
1. Codex PR #219 复审 13 项后端案例（保留全部原始输入，校验 A 类硬冲突 / C 类专项待审禁按节确认 / 正对照放行）；
2. 专项待审（数值区间概括、自由文本用药状态、否定/阴阳性改写）与普通按节确认的隔离与解锁流程；
3. A 类确定性结构化行校验（医嘱时间+药名、多日期逐日核验、中文项目名内嵌数字、括号零空格缩写、CO 8.5 严拦）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.mdt_material.length import block_stats
from app.services.mdt_material.review import _blockers
from app.services.mdt_material.review_blocks import (
    apply_block,
    confirm_section,
    section_actions,
)
from app.services.mdt_material.validation import (
    ROUTINE_AI_SUMMARY_NOTE,
    SPECIALIZED_DRUG_NOTE,
    SPECIALIZED_POLARITY_NOTE,
    SPECIALIZED_RANGE_NOTE,
    has_unverified_hard_issues,
    requires_individual_review,
    validate_draft,
)

TZ = timezone(timedelta(hours=8))
DT1 = datetime(2026, 8, 2, 9, 0, tzinfo=TZ)
DT2 = datetime(2026, 8, 4, 9, 0, tzinfo=TZ)


def _run_codex_case(src, draft_text: str):
    docs = (
        [
            {"document_id": "D1", "dt": DT1, "content": src[0], "aliases": []},
            {"document_id": "D2", "dt": DT2, "content": src[1], "aliases": []},
        ]
        if isinstance(src, list)
        else [{"document_id": "D1", "dt": DT1, "content": src, "aliases": []}]
    )
    facts = (
        [
            {"fact_id": "F01", "document_id": "D1", "date": "2026-08-02", "quote": src[0]},
            {"fact_id": "F02", "document_id": "D2", "date": "2026-08-04", "quote": src[1]},
        ]
        if isinstance(src, list)
        else [{"fact_id": "F01", "document_id": "D1", "date": "2026-08-02", "quote": src}]
    )
    fids = [f["fact_id"] for f in facts]
    docs.append({"document_id": "D99", "dt": DT1, "content": "病例讨论", "aliases": []})
    facts.append({"fact_id": "F99", "document_id": "D99", "date": "2026-08-02", "quote": "病例讨论"})
    snap = SimpleNamespace(documents=docs)
    sources = SimpleNamespace(labs=[], exams=[], orders=[])

    def _neutral(bid: str) -> dict:
        return {"block_id": bid, "text": "病例讨论", "fact_ids": ["F99"], "inferred": False}

    raw = {
        "title": _neutral("b-t"),
        "summary": [_neutral("b-sum")],
        "course": [_neutral("b-course")],
        "key_findings": [],
        "data_alerts": [],
        "diagnoses": [_neutral("b-dx")],
        "treatment": [{"block_id": "b-x", "text": draft_text, "fact_ids": fids, "inferred": True}],
        "prior_consults": [],
        "issues": [{"point_index": 1, "conflict": _neutral("b-is"), "evidence": [_neutral("b-ev")]}],
        "extra_hints": [],
        "rule_hints": [],
        "dept_focus": [],
        "labs": [],
        "exams": [],
        "orders": [],
    }
    checked = validate_draft(raw, snapshot=snap, sources=sources, facts=facts, nominations={}, discussion_points=[])
    evidence = {"facts": facts, "structured": {}, "anomalies": [], "rules": []}
    inputs = {"discussion_points": []}
    ctx = SimpleNamespace(snapshot=snap, sources=sources)
    sec5 = section_actions(checked, evidence, inputs, ctx)["5"]
    blk = checked["treatment"][0]
    confirm_code: int | str
    try:
        updated, _ = confirm_section(
            checked,
            evidence,
            inputs,
            ctx,
            section_id="5",
            expected_block_ids=sec5["pending_block_ids"] or ["b-x"],
            actor_id="doc-1",
            revision=2,
        )
        confirm_code = updated["treatment"][0]["review_status"]
        target = updated
    except HTTPException as exc:
        confirm_code = exc.status_code
        target = checked
    blockers = _blockers(
        {"content_json": target, "evidence_json": evidence, "inputs_json": inputs, "revision": 2},
        block_stats(target),
        False,
        ctx,
    )
    return blk, sec5, confirm_code, blockers


@pytest.mark.parametrize(
    ("name", "src", "draft_text", "expected_status", "expected_issue"),
    [
        ("number", "心排量CO 3.1", "心排量CO 8.5", "hard_conflict", "number_unverified"),
        ("date", ["心率63次/分", "心率88次/分"], "2026-08-02 与 2026-08-04 心率均为88次/分", "hard_conflict", "number_unverified"),
        ("cross", "会诊意见：建议暂停手术，继续抗感染治疗。", "会诊建议暂停抗感染治疗。", "hard_conflict", "directive_unverified"),
        ("unrelated", "会诊意见：建议复查血常规。", "会诊建议加用阿司匹林。", "hard_conflict", "directive_unverified"),
        ("opposite", "心内科会诊建议暂停阿司匹林。", "遵心内科会诊建议加用阿司匹林。", "hard_conflict", "directive_unverified"),
        ("faithful", "会诊建议目前暂停明日择期手术。", "会诊建议暂停择期手术。", "hard_conflict", "directive_unverified"),
    ],
)
def test_codex_pr219_class_a_deterministic_hard_blocks(name, src, draft_text, expected_status, expected_issue):
    blk, sec5, confirm_code, blockers = _run_codex_case(src, draft_text)
    assert blk["review_status"] == expected_status, (name, blk)
    assert expected_issue in blk["verification_issues"], (name, blk)
    assert sec5["can_confirm"] is False
    assert confirm_code == 422
    assert len(blockers) >= 1


@pytest.mark.parametrize(
    ("name", "src", "draft_text", "expected_note"),
    [
        ("range", "住院期间心率63次/分，心率120次/分，心率88次/分", "住院期间心率63～88次/分", SPECIALIZED_RANGE_NOTE),
        ("flip", "有胸痛但无发热", "无胸痛但有发热", SPECIALIZED_POLARITY_NOTE),
        ("direct_no", "无胸痛", "有胸痛", SPECIALIZED_POLARITY_NOTE),
        ("neg", "无胸痛，无发热", "有胸痛但无发热", SPECIALIZED_POLARITY_NOTE),
        ("drug", "已停用心电监护。", "停用心电监护及华法林。", SPECIALIZED_DRUG_NOTE),
        ("past", "病历记录停用莫西沙星。", "病历记录持续使用莫西沙星。", SPECIALIZED_DRUG_NOTE),
    ],
)
def test_codex_pr219_class_c_routed_to_specialized_review_blocking_batch_confirm(name, src, draft_text, expected_note):
    blk, sec5, confirm_code, blockers = _run_codex_case(src, draft_text)
    assert blk["review_status"] == "pending_review", (name, blk)
    assert requires_individual_review(blk) is True, (name, blk)
    assert expected_note in blk["verification_notes"], (name, blk)
    assert sec5["can_confirm"] is False
    assert "专项核实" in sec5["blocked_reason"]
    assert confirm_code == 422
    assert len(blockers) >= 1


def test_codex_pr219_same_verbatim_control_passes_cleanly():
    src = "2.高血压？ ：患者既往无高血压病史，入院BP151/79mmHg"
    blk, sec5, confirm_code, blockers = _run_codex_case(src, src)
    assert blk["review_status"] == "pending_review"
    assert requires_individual_review(blk) is False
    assert blk["verification_notes"] == [ROUTINE_AI_SUMMARY_NOTE]
    assert sec5["can_confirm"] is True
    assert confirm_code == "approved"
    assert blockers == []


def test_specialized_item_individual_confirm_unlocks_routine_section_batch_confirm():
    """同一章节既有专项待审句又有普通 AI 归纳句时，先阻止整节批量确认（422）；
    医生逐条单独确认专项待审句后，其余普通归纳句自动恢复可按节确认。"""
    docs = [
        {"document_id": "D1", "dt": DT1, "content": "已停用阿司匹林。入院时精神一般。", "aliases": []},
    ]
    facts = [
        {"fact_id": "F01", "document_id": "D1", "date": "2026-08-02", "quote": "已停用阿司匹林"},
        {"fact_id": "F02", "document_id": "D1", "date": "2026-08-02", "quote": "入院时精神一般"},
    ]
    snap = SimpleNamespace(documents=docs)
    sources = SimpleNamespace(labs=[], exams=[], orders=[])
    raw = {
        "title": {"block_id": "b-t", "text": "入院时精神一般", "fact_ids": ["F02"]},
        "summary": [
            {"block_id": "b-spec", "text": "继续使用阿司匹林", "fact_ids": ["F01"], "inferred": True},
            {"block_id": "b-routine", "text": "入院时一般情况尚可", "fact_ids": ["F02"], "inferred": True},
        ],
        "course": [],
        "key_findings": [],
        "data_alerts": [],
        "diagnoses": [],
        "treatment": [],
        "prior_consults": [],
        "issues": [],
        "extra_hints": [],
        "rule_hints": [],
        "dept_focus": [],
    }
    checked = validate_draft(raw, snapshot=snap, sources=sources, facts=facts, nominations={}, discussion_points=[])
    evidence = {"facts": facts, "structured": {}, "anomalies": [], "rules": []}
    inputs = {"discussion_points": []}
    ctx = SimpleNamespace(snapshot=snap, sources=sources)

    sec1 = section_actions(checked, evidence, inputs, ctx)["1"]
    assert sec1["can_confirm"] is False
    assert "专项核实" in sec1["blocked_reason"]
    with pytest.raises(HTTPException) as exc:
        confirm_section(checked, evidence, inputs, ctx, section_id="1", expected_block_ids=sec1["pending_block_ids"])
    assert exc.value.status_code == 422

    # 医生核对原文后逐条单独确认专项句（或手改）
    after_one = apply_block(
        checked,
        evidence,
        inputs,
        ctx,
        block_id="b-spec",
        action="confirm",
        issue="wording_unverified",
        actor_id="doc-1",
        revision=2,
    )
    sec1_after = section_actions(after_one, evidence, inputs, ctx)["1"]
    assert sec1_after["can_confirm"] is True
    assert sec1_after["pending_block_ids"] == ["b-routine"]
    final, ids = confirm_section(
        after_one,
        evidence,
        inputs,
        ctx,
        section_id="1",
        expected_block_ids=["b-routine"],
        actor_id="doc-1",
        revision=3,
    )
    assert ids == ["b-routine"]
    assert final["summary"][1]["review_status"] == "approved"
    assert has_unverified_hard_issues(final, evidence=evidence, snapshot=snap, sources=sources, discussion_points=[]) is False


def test_structured_chinese_item_embedded_digits_and_multi_date_comma_clause():
    """结构化项目名内嵌中文数字（人附睾蛋白4、细胞角蛋白19片段）与双日期逗号子句不误报红灯，篡改数值仍严拦。"""
    docs = [
        {"document_id": "D1", "dt": DT1, "content": "患者BNP较前明显下降，治疗有效", "aliases": []},
        {"document_id": "D2", "dt": DT2, "content": "患者复查BNP较前下降", "aliases": []},
    ]
    facts = [
        {"fact_id": "F01", "document_id": "D1", "date": "2026-08-02", "quote": "患者BNP较前明显下降，治疗有效"},
        {"fact_id": "F02", "document_id": "D2", "date": "2026-08-04", "quote": "患者复查BNP较前下降"},
    ]
    sources = SimpleNamespace(
        labs=[
            dict(record_id="L1", item_name="人附睾蛋白4测定", value="716.028", unit="pmol/L", reference_range="0.00-140.00", abnormal_indicator="H", report_time=DT1),
            dict(record_id="L2", item_name="细胞角蛋白19片段测定", value="4.138", unit="ng/ml", reference_range="0.00-3.30", abnormal_indicator="H", report_time=DT1),
        ],
        exams=[],
        orders=[],
    )
    snap = SimpleNamespace(documents=docs)
    out = validate_draft(
        {
            "labs_ok": {
                "block_id": "b1",
                "text": "2026-08-02 人附睾蛋白4测定716.028pmol/L（参考0.00-140.00）、细胞角蛋白19片段测定4.138ng/ml（参考0.00-3.30）均升高。",
                "fact_ids": ["L01", "L02"],
            },
            "labs_bad": {
                "block_id": "b2",
                "text": "2026-08-02 人附睾蛋白4测定999.0pmol/L升高。",
                "fact_ids": ["L01"],
            },
            "multi_date_enum_ok": {
                "block_id": "b3",
                "text": "2026-08-02 与 2026-08-04 病程记为BNP较前下降、治疗有效。",
                "fact_ids": ["F01", "F02"],
            },
        },
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={},
    )
    assert out["labs_ok"]["review_status"] != "hard_conflict"
    assert out["labs_bad"]["review_status"] == "hard_conflict"
    assert out["multi_date_enum_ok"]["review_status"] != "hard_conflict"
