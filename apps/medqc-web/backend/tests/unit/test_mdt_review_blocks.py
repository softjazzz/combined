"""用二期组装与核验代码生成合成草稿，复核过程不得触发模型或读写数据库。"""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.mdt_material.draft import assemble
from app.services.mdt_material.review_blocks import acknowledge, apply_block, block_actions, recount
from app.services.mdt_material.validation import validate_draft


def sentence(text="查房时未诉胸闷", *refs):
    return {"text": text, "fact_ids": list(refs or ("F01",))}


@pytest.fixture
def draft():
    inputs = {"discussion_points": [{"text": "复核经过"}], "departments": ["心内科"]}
    facts = [
        {"fact_id": "F01", "document_id": "D1", "quote": "查房时未诉胸闷"},
        {"fact_id": "F02", "document_id": "D2", "quote": "肌酐 14.2 μmol/L"},
    ]
    evidence = {
        "facts": facts,
        "anomalies": [
            {"alert_id": "A01", "suspect_ids": ["D2"], "suspect_values": ["14.2"]},
            {"alert_id": "A02", "suspect_ids": ["D1"]},
        ],
        "rules": [{"rule_id": "R01"}],
    }
    ctx = SimpleNamespace(
        snapshot=SimpleNamespace(
            documents=[{"document_id": f["document_id"], "content": f["quote"]} for f in facts]
        ),
        sources=SimpleNamespace(labs=[], exams=[], orders=[]),
    )
    raw = {
        "title": sentence("近24小时诉胸闷"),
        "summary": [sentence()],
        "course": [sentence()],
        "diagnoses": [sentence(), sentence()],
        "issues": [{"point_index": 1, "conflict": sentence(), "evidence": [sentence(), sentence()]}],
        "key_findings": [sentence("肌酐 14.2 μmol/L", "F01", "F02")],
        "extra_hints": [{**sentence("应立即停药"), "inferred": True}],
        "data_alerts": [
            {**sentence("肌酐 14.2 μmol/L", "F02"), "alert": "A01", "is_error": True, "reason": "有疑问"},
            {**sentence(), "alert": "A02", "is_error": False, "reason": "已核实"},
        ],
        "rule_hints": [{**sentence(), "rule": "R01", "applicable": False, "reason": "未记录"}],
        "dept_focus": [{"dept": "心内科", "items": [{**sentence(), "check": "症状"}]}],
    }
    content = validate_draft(
        assemble(raw, inputs, evidence, {"心内科": ["症状"]}, facts),
        snapshot=ctx.snapshot,
        sources=ctx.sources,
        facts=facts,
        nominations=evidence,
        discussion_points=inputs["discussion_points"],
    )
    content["discussion_points"] = inputs["discussion_points"]
    return content, evidence, inputs, ctx


def test_confirm_one_problem_then_recheck_only_the_edited_block(draft):
    content, *args = draft
    before = deepcopy(content)
    title = {"block_id": "b-title-1"}
    # 硬矛盾（否定反转 + 未核实数值）禁止直接点击确认，必须改写或删除。
    assert block_actions(*draft)["b-title-1"]["confirmable_issues"] == []
    for hard_issue in ("number_unverified", "citation_unverified"):
        with pytest.raises(HTTPException) as exc:
            apply_block(*draft, **title, action="confirm", issue=hard_issue)
        assert exc.value.status_code == 422

    # 无硬矛盾的普通待核（如缺少共同词 / 自由归纳 / 超额讨论依据）允许逐项点击确认。
    soft_content = deepcopy(content)
    soft_content["summary"][0] = {
        **soft_content["summary"][0],
        "text": "病情总结归纳",
        "inferred": True,
        "verification_status": "citation_unverified",
        "verification_issues": ["citation_unverified", "wording_unverified"],
        "verification_notes": [
            "句子与所引原文缺少可核实的共同词",
            "自由改写或归纳表述未逐字命中原文，请医生核对原引文",
        ],
    }
    soft_block = {"block_id": soft_content["summary"][0]["block_id"]}
    assert block_actions(soft_content, *args)[soft_block["block_id"]]["confirmable_issues"] == [
        "citation_unverified",
        "wording_unverified",
    ]
    partial = apply_block(soft_content, *args, **soft_block, action="confirm", issue="wording_unverified")
    assert partial["summary"][0]["verification_issues"] == ["citation_unverified"]
    assert partial["summary"][0]["verification_status"] == "citation_unverified"
    confirmed = apply_block(partial, *args, **soft_block, action="confirm", issue="citation_unverified")
    assert confirmed["summary"][0]["verification_status"] == "confirmed_by_doctor"
    assert not confirmed["summary"][0]["verification_issues"]
    assert not confirmed["summary"][0]["verification_notes"]

    # 编辑另一句块不得影响其他句块已确认状态；医生手改且无硬矛盾直接记为 edited_by_doctor，改回硬矛盾会重新标错。
    edited = apply_block(confirmed, *args, block_id="b-eh-1", action="edit", text="查房时未诉胸闷")
    assert edited["extra_hints"][0]["verification_status"] == "edited_by_doctor"
    assert edited["summary"][0] == confirmed["summary"][0]
    assert edited["discussion_points"] == content["discussion_points"]
    # MDT-SIMPLIFY-02-R2：手改为“近3小时诉胸闷”时，确定性未核实数值（3小时）仍立即触发 number_unverified 硬冲突；
    # 自由文本否定词不再由正则下 citation_unverified 红灯。
    changed = apply_block(edited, *args, **title, action="edit", text="近3小时诉胸闷")
    assert changed["title"]["verification_issues"] == ["number_unverified"]
    assert content == before


def test_acknowledgement_does_not_release_suspect_evidence(draft):
    content, *args = draft
    updated = acknowledge(content, "A01")
    assert updated["data_alerts"][0]["acknowledged"] is True
    assert "acknowledged" not in content["data_alerts"][0]
    assert recount(updated, {})["unread_alerts"] == 0
    assert not block_actions(updated, *args)["b-kf-1"]["confirmable_issues"]
    with pytest.raises(HTTPException):
        apply_block(updated, *args, block_id="b-kf-1", action="confirm", issue="citation_unverified")
    changed = apply_block(updated, *args, block_id="b-kf-1", action="edit", text="肌酐14.2 μmol/L")
    assert "citation_unverified" in changed["key_findings"][0]["verification_issues"]
    fixed = apply_block(changed, *args, block_id="b-kf-1", action="edit", text="查房时未诉胸闷")
    assert fixed["key_findings"][0]["fact_ids"] == ["F01"]
    assert fixed["key_findings"][0]["verification_status"] == "edited_by_doctor"
    revised = apply_block(fixed, *args, block_id="b-alert-1", action="edit", text="肌酐14.2 μmol/L，待核")
    assert recount(revised, {})["unread_alerts"] == 1
    assert revised["data_alerts"][0]["is_error"] is True
    for alert in ("A02", "unknown"):
        with pytest.raises(HTTPException):
            acknowledge(content, alert)


def test_actions_protect_required_structures_and_never_confirm_directives(draft):
    actions = block_actions(*draft)
    assert not actions["b-eh-1"]["confirmable_issues"]
    for key in (
        "b-title-1",
        "b-summary-1",
        "b-course-1",
        "b-dx-1",
        "b-is-1-conflict",
        "b-alert-1",
        "b-alert-2",
        "b-rule-1",
        "b-df-1-1",
    ):
        assert not actions[key]["can_delete"]
        with pytest.raises(HTTPException):
            apply_block(*draft, block_id=key, action="delete")
    for key, issue in (
        ("b-eh-1", "directive_unverified"),
        ("b-title-1", "wording_unverified"),
        ("b-title-1", None),
        ("b-eh-1", "citation_unverified"),
    ):
        with pytest.raises(HTTPException):
            apply_block(*draft, block_id=key, action="confirm", issue=issue)
    for text in (" ", "【F001】", None):
        with pytest.raises(HTTPException):
            apply_block(*draft, block_id="b-title-1", action="edit", text=text)
    removed = apply_block(*draft, block_id="b-is-1-1", action="delete")
    assert removed["issues"][0]["evidence"][0]["block_id"] == "b-is-1-2"
    with pytest.raises(HTTPException):
        apply_block(removed, *draft[1:], block_id="b-is-1-2", action="delete")
    with pytest.raises(HTTPException) as exc:
        apply_block(*draft, block_id="secret-id", action="delete")
    assert exc.value.status_code == 404 and "secret-id" not in exc.value.detail


def test_recount_counts_sentences_once_and_keeps_generation_metadata(draft):
    stats = {"cache_hits": 5, "pending_count": 900, "unread_alerts": 900}
    counts = recount(draft[0], stats)
    assert counts["pending_count"] == 3 and counts["unread_alerts"] == 1
    # MDT-SIMPLIFY-02-R2：b-title-1（近24小时诉胸闷）不再附加自由文本否定 citation_unverified，保留确定性 number_unverified；
    # 其余 b-kf-1（疑错记录）与 b-eh-1（指令表述）的 citation_unverified/directive_unverified 统计不变。
    assert counts["pending_by_status"] == {
        "citation_unverified": 2,
        "number_unverified": 2,
        "directive_unverified": 1,
    }
    assert counts["inferred_count"] == 1
    assert counts["alerts_answered"] == 2 and counts["rules_answered"] == 1
    removed = apply_block(*draft, block_id="b-eh-1", action="delete")
    after = recount(removed, counts)
    assert after["total_blocks"] == counts["total_blocks"] - 1
    assert after["pending_count"] == 2 and after["inferred_count"] == 0
    assert "directive_unverified" not in after["pending_by_status"]
    assert after["cache_hits"] == 5 and stats["pending_count"] == 900


def test_edit_keeps_extra_basis_pending_and_rejects_missing_alert_link(draft):
    content, evidence, *_ = draft
    basis = content["issues"][0]["evidence"]
    basis.extend({**basis[0], "block_id": f"basis-{i}"} for i in range(3, 7))
    edited = apply_block(*draft, block_id="basis-6", action="edit", text="未诉胸闷")
    extra = edited["issues"][0]["evidence"][-1]
    assert extra["verification_issues"] == ["wording_unverified"]
    assert "超过" in extra["verification_notes"][0]
    evidence["anomalies"] = []
    with pytest.raises(HTTPException) as exc:
        apply_block(*draft, block_id="b-kf-1", action="confirm", issue="citation_unverified")
    assert exc.value.status_code == 409


def test_state_reversal_requires_rewriting_even_if_another_issue_is_confirmed(draft):
    """MDT-SIMPLIFY-02-R2：自由文本“已停用甲药 -> 甲药在用”手改由医生负责（edited_by_doctor），
    确定性结构化在用医嘱（O01）被改为“已停用”仍必须硬阻断不可确认，必须改写。"""
    content, evidence, inputs, ctx = draft
    evidence["facts"][0]["quote"] = ctx.snapshot.documents[0]["content"] = "已停用甲药"
    ctx.sources = SimpleNamespace(
        labs=[],
        exams=[],
        orders=[{"record_id": "O1", "drug_name": "甲药", "dose": "10", "unit": "mg"}],
    )
    evidence["structured"] = {"O01": ctx.sources.orders[0]}
    args = (evidence, inputs, ctx)
    title = {"block_id": content["title"]["block_id"]}
    # 1) 原自由文本反例保留：医生手改后不再被正则误当硬冲突阻断
    changed_free = apply_block(content, *args, **title, action="edit", text="甲药在用")
    assert changed_free["title"]["verification_status"] == "edited_by_doctor"
    # 2) 结构化在用医嘱 O01 反例：写成已停用仍严格触发硬阻断不可确认
    content_struct = deepcopy(content)
    content_struct["title"]["fact_ids"] = ["O01"]
    changed_struct = apply_block(content_struct, *args, **title, action="edit", text="已停用甲药")
    assert changed_struct["title"]["review_status"] == "hard_conflict"
    assert block_actions(changed_struct, *args)[title["block_id"]]["confirmable_issues"] == []
    with pytest.raises(HTTPException) as exc:
        apply_block(changed_struct, *args, **title, action="confirm", issue="wording_unverified")
    assert exc.value.status_code == 422
    revised = apply_block(changed_struct, *args, **title, action="edit", text="甲药在用")
    assert revised["title"]["verification_status"] == "edited_by_doctor"
