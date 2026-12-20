"""MDT 医生编辑与删除单元测试（MDT-SIMPLIFY-03）。不触发模型、不跑语义正则、不写库。"""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.mdt_material.draft import assemble
from app.services.mdt_material.review_blocks import (
    MDT_OPINION_BLOCK_ID,
    acknowledge,
    apply_block,
    block_actions,
    recount,
)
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
        "extra_hints": [{**sentence("补充讨论项"), "inferred": True}],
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


def test_doctor_can_freely_edit_without_semantic_regex_revalidation(draft):
    content, *args = draft
    before = deepcopy(content)
    # 新生成句块不带任何旧红黄灯 review_status，也不自动写入 approved。
    assert "review_status" not in content["title"]
    assert content["title"]["verification_issues"] == []
    assert content["title"]["verification_status"] == ""

    # 医生直接编辑任意医学文本（含数字、否定词或治疗方案表述）均直接保存，不再触发语义正则报错。
    edited = apply_block(
        content,
        *args,
        block_id="b-title-1",
        action="edit",
        text="近3小时无胸闷，经讨论后可考虑调整抗凝方案【F01】",
    )
    assert edited["title"]["text"] == "近3小时无胸闷，经讨论后可考虑调整抗凝方案"
    assert edited["title"]["provenance"] == "doctor"
    assert edited["title"]["edited_by_doctor"] is True
    assert edited["title"]["verification_issues"] == []
    assert "review_status" not in edited["title"]
    assert content == before


def test_retired_per_block_confirm_returns_410_gone(draft):
    with pytest.raises(HTTPException) as exc:
        apply_block(*draft, block_id="b-title-1", action="confirm", issue="wording_unverified")
    assert exc.value.status_code == 410


def test_actions_protect_required_structures_and_allow_mdt_opinion_edit(draft):
    content, *args = draft
    actions = block_actions(content)
    assert actions["b-title-1"]["confirmable_issues"] == []
    for key in ("b-title-1", "b-summary-1", "b-course-1", "b-is-1-conflict"):
        assert not actions[key]["can_delete"]
        with pytest.raises(HTTPException):
            apply_block(*draft, block_id=key, action="delete")

    # 仅清洗后仍为空白的普通句块被拒绝。
    for text in (" ", "【F001】", None):
        with pytest.raises(HTTPException):
            apply_block(*draft, block_id="b-title-1", action="edit", text=text)

    # 第六部分 MDT 讨论意见支持医生自由新建、保存与清空。
    with_opinion = apply_block(
        content,
        *args,
        block_id=MDT_OPINION_BLOCK_ID,
        action="edit",
        text="多学科讨论意见：建议先控制感染后复查胸部 CT 再评估手术时机。",
    )
    assert with_opinion["mdt_opinion"]["text"].startswith("多学科讨论意见")
    assert with_opinion["mdt_opinion"]["provenance"] == "doctor"
    cleared = apply_block(with_opinion, *args, block_id=MDT_OPINION_BLOCK_ID, action="edit", text="")
    assert cleared["mdt_opinion"]["text"] == ""
    assert cleared["mdt_opinion"]["edited_by_doctor"] is False

    # 讨论依据至少保留 1 条，删除多条中的 1 条后剩余 1 条不可再删。
    removed = apply_block(*draft, block_id="b-is-1-1", action="delete")
    assert removed["issues"][0]["evidence"][0]["block_id"] == "b-is-1-2"
    with pytest.raises(HTTPException):
        apply_block(removed, *draft[1:], block_id="b-is-1-2", action="delete")

    with pytest.raises(HTTPException) as exc:
        apply_block(*draft, block_id="secret-id", action="delete")
    assert exc.value.status_code == 404 and "secret-id" not in exc.value.detail


def test_recount_keeps_metadata_and_zero_traffic_light_counts(draft):
    stats = {"cache_hits": 5, "pending_count": 900, "unread_alerts": 900, "critic_shadow": {"mode": "shadow"}}
    counts = recount(draft[0], stats)
    assert counts["pending_count"] == 0
    assert counts["unread_alerts"] == 0
    assert "critic_shadow" not in counts
    assert counts["cache_hits"] == 5
    removed = apply_block(*draft, block_id="b-eh-1", action="delete")
    after = recount(removed, counts)
    assert after["total_blocks"] == counts["total_blocks"] - 1


def test_legacy_acknowledge_compat_preserved(draft):
    content, *_ = draft
    updated = acknowledge(content, "A01")
    assert updated["data_alerts"][0]["acknowledged"] is True
    for alert in ("A02", "unknown"):
        with pytest.raises(HTTPException):
            acknowledge(content, alert)
