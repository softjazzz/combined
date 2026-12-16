"""Step 2 减法重构与确定性工程安全回归（E1–E5、四大实施约束及 repair 收缩）。

全部使用纯合成数据与离线替身，不访问真实数据库，不调用真实付费模型。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.mdt_material import (
    critic,
    export_privacy,
    export_service,
    length,
    privacy,
    review,
    review_blocks,
    suggestions,
)
from app.services.mdt_material.export import ExportOptions, build_export_view, render_export
from app.services.mdt_material.export_types import ExportBlocked
from app.services.mdt_material.pipeline import generate_draft
from app.services.mdt_material.snapshot import Snapshot, build_snapshot
from app.services.mdt_material.sources import SourceSet
from app.services.mdt_material.validation import (
    has_unverified_hard_issues,
    material_has_directive,
    validate_draft,
)
from tests.unit import test_mdt_draft as d
from tests.unit.test_mdt_draft import setup  # noqa: F401
from tests.unit.test_mdt_export_view import material
from tests.unit.test_mdt_extraction import Fake, SCOPE

TZ = timezone(timedelta(hours=8))


def _snap(text: str, doc_id: str = "D1") -> Snapshot:
    return Snapshot(
        anchors=[],
        default_anchor_record_id=None,
        default_mode="live",
        mode="live",
        anchor=None,
        cutoff_time=datetime(2026, 8, 5, 12, 0, tzinfo=TZ),
        admission_time=datetime(2026, 8, 1, 8, 0, tzinfo=TZ),
        discharge_time=None,
        documents=[
            {
                "document_id": doc_id,
                "category": "course",
                "title": "病程记录",
                "dt": datetime(2026, 8, 3, 9, 0, tzinfo=TZ),
                "content": text,
                "tier": "intensive",
                "aliases": [],
            }
        ],
        warnings=[],
    )


def _empty_sources(**kwargs) -> SourceSet:
    return SourceSet(
        availability={"lab": "empty", "exam": "empty", "drug_order": "empty"},
        labs=kwargs.get("labs", []),
        exams=kwargs.get("exams", []),
        orders=kwargs.get("orders", []),
        binding_key="synthetic",
        missing_tables=(),
        stopped_orders=[],
    )


# ---------------------------------------------------------------------------
# E1：空格/换行断行标识号全链路拦截与脱敏 + 坐标白名单保留
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "leaked_tokens"),
    [
        ("病案号：AB CD 123，请核对。", ("AB", "CD", "123")),
        ("病案号：A123 CD，入院评估。", ("A123", "CD")),
        ("病案号：AB\nCD123，心悸。", ("AB", "CD123")),
        ("住院号：XY 9876，复查。", ("XY", "9876")),
    ],
)
def test_e1_spaced_and_multiline_record_ids_are_redacted_and_blocked(raw, leaked_tokens):
    redacted_model = privacy.redact_unregistered_identifiers(raw)
    redacted_export = export_privacy.redact_external(
        raw,
        admission_time=datetime(2026, 8, 1, 8, 0, tzinfo=TZ),
        patient_ids=("SYN-PATIENT",),
        staff_names=(),
    )
    assert "[已脱敏]" in redacted_model
    assert "[已脱敏]" in redacted_export
    for out in (redacted_model, redacted_export):
        for tok in leaked_tokens:
            assert tok not in out
    assert privacy.has_private_marker(raw) is True
    assert privacy.has_private_marker(redacted_model, allow_redaction_tags=True) is False
    # 孤立残留片段仍触发 fail-closed 拦截。
    assert privacy.has_private_marker("[已脱敏] CD 123", allow_redaction_tags=True) is True
    assert privacy.has_private_marker("[已隐藏编号] A123", allow_redaction_tags=True) is True

    # 院外导出 3 种格式均不残留断行/空格病案号片段。
    mat = replace(material(), scene="external")
    mat.content["summary"][0]["text"] = raw
    view = build_export_view(mat, ExportOptions("text", mat.revision))
    rendered_text = render_export(view, "text").decode("utf-8")
    for tok in leaked_tokens:
        assert tok not in rendered_text
    assert render_export(build_export_view(mat, ExportOptions("docx", mat.revision)), "docx").startswith(b"PK\x03\x04")
    assert render_export(build_export_view(mat, ExportOptions("pdf", mat.revision)), "pdf").startswith(b"%PDF-")


def test_e1_coordinate_allowlist_and_clinical_words_not_false_blocked():
    assert privacy._is_internal_coord("fact_id", "F1000") is True
    assert privacy._is_internal_coord("fact_ids", ["F1000", "L1000"]) is True
    assert privacy.has_private_marker("病案号[已脱敏]，Dose 10 mg", allow_redaction_tags=True) is False
    assert privacy.redact_unregistered_identifiers("病案号：AB CD 123 Dose 10 mg").endswith("Dose 10 mg")


# ---------------------------------------------------------------------------
# E2：含动态临床文本一律跳过 SUGGESTION_CACHE；仅纯计数线索允许缓存
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_e2_all_four_dynamic_sources_bypass_suggestion_cache():
    def _reply(payload):
        ref = payload["clues"][0]["fact_id"]
        return {
            "additions": [{"text": "是否需多学科评估？", "reason": "短改写建议", "fact_ids": [ref]}],
            "refinements": [],
            "departments": [],
        }

    base_selected = {"mode": "replay", "cutoff_time": "2026-08-05T12:00:00+08:00"}

    # 1) 病程摘录 2) 检查报告线索 3) 检验报告线索 4) 医生问题
    reg = {"admission_time": "2026-08-01 08:00", "discharge_time": "2026-08-09 08:00"}
    snap = build_snapshot(
        [
            {
                "document_id": "D1",
                "document_title": "查房",
                "document_type": "daily_course_record",
                "record_time": "2026-08-08 08:00:00",
                "content": "新发呼吸困难。",
            }
        ],
        reg,
        now=datetime(2026, 8, 10),
    )
    cases = [
        (
            "course_excerpt",
            {"selected": base_selected, "source_content_hash": "h1", "clues": [{"source": "近 72 小时病程", "text": "近 72 小时有 1 份文书提及病情变化或新发症状。"}]},
            [],
            snap,
        ),
        (
            "exam_clue",
            {"selected": base_selected, "source_content_hash": "h2", "clues": [{"source": "检查报告", "text": "胸部CT · 双肺渗出"}]},
            [],
            None,
        ),
        (
            "lab_clue",
            {"selected": base_selected, "source_content_hash": "h3", "clues": [{"source": "检验报告", "text": "肌酐 142 H μmol/L"}]},
            [],
            None,
        ),
        (
            "doctor_question",
            {"selected": base_selected, "source_content_hash": "h4", "clues": [{"source": "长期医嘱", "text": "截止时点有 2 项在用长期用药医嘱，实际执行情况需另核。"}]},
            ["患者为何血肌酐持续升高？"],
            None,
        ),
    ]
    for label, prep, points, case_snap in cases:
        suggestions.SUGGESTION_CACHE.clear()
        client = Fake(_reply)
        stats: dict = {}
        await suggestions.suggest(
            prepared=prep,
            discussion_points=points,
            identity=SCOPE,
            client=client,
            snapshot=case_snap,
            stats=stats,
        )
        await suggestions.suggest(
            prepared=prep,
            discussion_points=points,
            identity=SCOPE,
            client=client,
            snapshot=case_snap,
            stats=stats,
        )
        assert len(client.calls) == 2, label
        assert stats.get("suggestion_cache") == "skipped_dynamic", label
        assert not suggestions.SUGGESTION_CACHE._entries, label

    # 纯计数线索 + 无摘录 + 无医生问题：允许命中缓存。
    suggestions.SUGGESTION_CACHE.clear()
    client = Fake(_reply)
    stats = {}
    pure_count = {
        "selected": base_selected,
        "source_content_hash": "h-count",
        "clues": [{"source": "长期医嘱", "text": "截止时点有 2 项在用长期用药医嘱，实际执行情况需另核。"}],
    }
    await suggestions.suggest(prepared=pure_count, discussion_points=[], identity=SCOPE, client=client, stats=stats)
    assert stats["suggestion_cache"] == "miss"
    await suggestions.suggest(prepared=pure_count, discussion_points=[], identity=SCOPE, client=client, stats=stats)
    assert stats["suggestion_cache"] == "hit" and len(client.calls) == 1


# ---------------------------------------------------------------------------
# E3：_row_consistent 时间戳一致性校验（同值异时必须标 evidence_stale 并阻断导出）
# ---------------------------------------------------------------------------


def test_e3_timestamp_mutation_blocks_validation_and_export():
    snap = _snap("无")
    old_lab = {
        "record_id": "LAB-1",
        "item_name": "血钾",
        "value": "5.2",
        "unit": "mmol/L",
        "report_time": "2026-08-03T08:00:00+08:00",
    }
    same_instant_utc = {**old_lab, "report_time": "2026-08-03T00:00:00+00:00"}
    mutated_time_lab = {**old_lab, "report_time": "2026-08-04T08:00:00+08:00"}

    content = {
        "title": {"block_id": "b-title-1", "text": "血钾 5.2 mmol/L", "fact_ids": ["L01"], "verification_status": "verified", "verification_issues": [], "verification_notes": []},
        "summary": [{"block_id": "b-sum-1", "text": "血钾 5.2 mmol/L", "fact_ids": ["L01"], "verification_status": "verified", "verification_issues": [], "verification_notes": []}],
        "discussion_points": [],
        "departments": ["肾内科"],
        "course": [],
        "key_findings": [],
        "labs": [old_lab],
        "exams": [],
        "data_alerts": [],
        "diagnoses": [],
        "treatment": [],
        "orders": [],
        "prior_consults": [],
        "issues": [],
        "extra_hints": [],
        "rule_hints": [],
        "dept_focus": [],
        "gaps": {"qc": [], "department_checklist": []},
        "warnings": [],
    }
    evidence = {"facts": [], "structured": {"L01": old_lab}}

    # 等价时区表示同一瞬间：不误报。
    assert (
        has_unverified_hard_issues(
            content, evidence=evidence, snapshot=snap, sources=_empty_sources(labs=[same_instant_utc])
        )
        is False
    )
    # 时间戳被篡改：即便数值/单位/record_id 完全不变，也必须拦截为硬问题并阻断导出。
    assert (
        has_unverified_hard_issues(
            content, evidence=evidence, snapshot=snap, sources=_empty_sources(labs=[mutated_time_lab])
        )
        is True
    )
    row = {
        "content_json": content,
        "evidence_json": evidence,
        "inputs_json": {"scene": "internal"},
        "status": "reviewed",
        "signature": {},
        "created_by": "doc",
        "reviewed_by": "doc",
        "version": 1,
        "revision": 2,
        "mode": "live",
        "cutoff_time": snap.cutoff_time,
        "source_content_hash": "old",
    }
    ctx_mutated = SimpleNamespace(
        snapshot=snap,
        sources=_empty_sources(labs=[mutated_time_lab]),
        staff_names=[],
        prepared=SimpleNamespace(source_content_hash="new"),
    )
    service = SimpleNamespace(load_context=lambda *a, **kw: ctx_mutated, actor="doc", director=False)
    with pytest.raises(ExportBlocked):
        export_service._prepare(service, row)


# ---------------------------------------------------------------------------
# E4：旧版/已签稿声明的 fact_id 缺失时一律 fail-closed（移除 strict_missing_refs=False 豁免）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing_ref", ["F99", "L99", "X99", "O99"])
def test_e4_missing_declared_fact_id_blocks_legacy_export(missing_ref):
    snap = _snap("无")
    content = {
        "title": {"block_id": "b-title-1", "text": "合成摘要", "fact_ids": [missing_ref], "verification_status": "confirmed_by_doctor", "verification_issues": [], "verification_notes": []},
        "summary": [],
        "discussion_points": [],
        "departments": ["内科"],
        "course": [],
        "key_findings": [],
        "labs": [],
        "exams": [],
        "data_alerts": [],
        "diagnoses": [],
        "treatment": [],
        "orders": [],
        "prior_consults": [],
        "issues": [],
        "extra_hints": [],
        "rule_hints": [],
        "dept_focus": [],
        "gaps": {"qc": [], "department_checklist": []},
        "warnings": [],
    }
    row = {
        "content_json": content,
        "evidence_json": {"facts": [], "structured": {}},
        "inputs_json": {"scene": "internal"},
        "status": "reviewed",
        "signature": {},
        "created_by": "doc",
        "reviewed_by": "doc",
        "version": 1,
        "revision": 3,
        "mode": "live",
        "cutoff_time": snap.cutoff_time,
        "source_content_hash": "h",
    }
    ctx = SimpleNamespace(
        snapshot=snap,
        sources=_empty_sources(),
        staff_names=[],
        prepared=SimpleNamespace(source_content_hash="h"),
    )
    service = SimpleNamespace(load_context=lambda *a, **kw: ctx, actor="doc", director=False)
    with pytest.raises(ExportBlocked):
        export_service._prepare(service, row)


# ---------------------------------------------------------------------------
# E5：表格全列（含 orders.dose / labs.value / labs.reference_range / exams.conclusion）指令检查
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "field", "payload"),
    [
        ("orders", "dose", "立即停用甲药"),
        ("labs", "value", "建议改用乙药"),
        ("labs", "reference_range", "立即加用丙药"),
        ("exams", "conclusion", "请予口服丁药"),
    ],
)
@pytest.mark.parametrize("scene", ["internal", "remote", "external"])
def test_e5_directives_in_any_table_column_block_sign_and_export(table, field, payload, scene):
    mat = replace(material(), scene=scene)
    mat.content[table][0][field] = payload
    assert material_has_directive(mat.content) is True
    with pytest.raises(ExportBlocked):
        build_export_view(mat, ExportOptions("text", 1))
    # 原记录文本不得被篡改。
    assert mat.content[table][0][field] == payload


# ---------------------------------------------------------------------------
# 约束 1：excerpt 完整语义上下文要求 + 禁止模型伪造 provenance / review_status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source_text", "clipped_claim"),
    [
        ("否认胸痛及气促。", "气促"),
        ("不能排除肺炎。", "肺炎"),
        ("既往出现胸痛，目前已缓解。", "出现胸痛"),
        ("拟行胃镜检查。", "胃镜检查"),
        ("母亲有甲药过敏史。", "甲药过敏史"),
    ],
)
def test_constraint1_clipped_excerpt_falls_back_to_ai_summary_pending_review(source_text, clipped_claim):
    snap = _snap(source_text)
    facts = [{"fact_id": "F01", "document_id": "D1", "quote": source_text}]
    draft = {
        "summary": [
            {
                "text": clipped_claim,
                "fact_ids": ["F01"],
                # 模型尝试伪造 structured / approved 字段必须被服务端无视。
                "provenance": "structured",
                "origin_provenance": "structured",
                "review_status": "approved",
                "approved_by": "fake-doctor",
            }
        ]
    }
    checked = validate_draft(
        draft,
        snapshot=snap,
        sources=_empty_sources(),
        facts=facts,
        nominations={},
        discussion_points=[],
    )
    blk = checked["summary"][0]
    assert blk["provenance"] == "ai_summary"
    assert blk["origin_provenance"] == "ai_summary"
    assert blk["review_status"] == "pending_review"
    assert "approved_by" not in blk
    assert blk["verification_issues"] == ["wording_unverified"]


def test_constraint1_full_sentence_excerpt_achieves_data_consistent():
    source_text = "既往出现胸痛，目前已缓解。"
    snap = _snap(source_text)
    facts = [{"fact_id": "F01", "document_id": "D1", "quote": source_text}]
    checked = validate_draft(
        {"summary": [{"text": "既往出现胸痛，目前已缓解。", "fact_ids": ["F01"]}]},
        snapshot=snap,
        sources=_empty_sources(),
        facts=facts,
        nominations={},
        discussion_points=[],
    )
    blk = checked["summary"][0]
    assert blk["provenance"] == "excerpt"
    assert blk["origin_provenance"] == "excerpt"
    assert blk["review_status"] == "data_consistent"
    assert blk["verification_issues"] == []


# ---------------------------------------------------------------------------
# 约束 2：origin_provenance 不可变 + 按节审阅确认（409 / 422 / 200）
# ---------------------------------------------------------------------------


def test_constraint2_edit_preserves_origin_provenance_and_confirm_section_enforces_rules():
    snap = _snap("患者持续胸痛，心电图 ST 段抬高。")
    facts = [{"fact_id": "F01", "document_id": "D1", "quote": "患者持续胸痛，心电图 ST 段抬高。"}]
    evidence = {"facts": facts, "structured": {}}
    inputs = {"discussion_points": []}
    ctx = SimpleNamespace(snapshot=snap, sources=_empty_sources())

    content = {
        "title": {"block_id": "b-title-1", "text": "患者持续胸痛，心电图 ST 段抬高。", "fact_ids": ["F01"]},
        "summary": [
            {"block_id": "b-s1", "text": "患者存在急性冠脉综合征可能", "fact_ids": ["F01"]},
            {"block_id": "b-s2", "text": "建议进一步明确胸痛原因", "fact_ids": ["F01"]},
        ],
        "course": [
            {"block_id": "b-c1", "text": "患者持续胸痛，无心电图异常", "fact_ids": ["F01"]},
            {"block_id": "b-c2", "text": "病情仍需多学科评估", "fact_ids": ["F01"]},
        ],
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
    checked = validate_draft(content, snapshot=snap, sources=_empty_sources(), facts=facts, nominations={}, discussion_points=[])
    # 1) 医生轻度改写 ai_summary：provenance 变 doctor，origin_provenance 保持 ai_summary，ai_summary_total 不缩水。
    before_stats = length.block_stats(checked)
    assert before_stats["ai_summary_total"] >= 2 and before_stats["ai_summary_reviewed"] == 0
    edited = review_blocks.apply_block(
        checked,
        evidence,
        inputs,
        ctx,
        block_id="b-s1",
        action="edit",
        text="患者存在急性冠脉综合征可能（医生已核对）。",
        actor_id="doctor-a",
        revision=2,
    )
    b_s1 = edited["summary"][0]
    assert b_s1["provenance"] == "doctor"
    assert b_s1["origin_provenance"] == "ai_summary"
    assert b_s1["review_status"] == "approved"
    assert b_s1["approved_by"] == "doctor-a" and b_s1["approved_revision"] == 2
    after_edit_stats = length.block_stats(edited)
    assert after_edit_stats["ai_summary_total"] == before_stats["ai_summary_total"]
    assert after_edit_stats["ai_summary_reviewed"] == 1

    # 2) 按节确认：第 1 节剩余 b-s2 为 pending_review。
    sec_actions = review_blocks.section_actions(edited, evidence, inputs, ctx)
    assert sec_actions["1"]["can_confirm"] is True
    assert sec_actions["1"]["pending_block_ids"] == ["b-s2"]

    # 客户端传入陈旧/不完整 block_ids -> 409。
    with pytest.raises(HTTPException) as err_409:
        review_blocks.confirm_section(
            edited, evidence, inputs, ctx, section_id="1", expected_block_ids=["b-s1", "b-s2"], actor_id="doctor-a", revision=3
        )
    assert err_409.value.status_code == 409

    # 正确集合 -> 整节确认通过，保留 origin_provenance。
    confirmed, ids = review_blocks.confirm_section(
        edited, evidence, inputs, ctx, section_id="1", expected_block_ids=["b-s2"], actor_id="doctor-a", revision=3
    )
    assert ids == ["b-s2"]
    b_s2 = confirmed["summary"][1]
    assert b_s2["review_status"] == "approved"
    assert b_s2["origin_provenance"] == "ai_summary"
    assert b_s2["approved_by"] == "doctor-a" and b_s2["approved_revision"] == 3

    # 3) 含 hard_conflict（缺失引文 F99）的章节整节拒绝确认（422）。
    confirmed["course"][0]["fact_ids"] = ["F99"]
    sec_course = review_blocks.section_actions(confirmed, evidence, inputs, ctx)["2"]
    assert sec_course["can_confirm"] is False and sec_course["blocked_reason"]
    with pytest.raises(HTTPException) as err_422:
        review_blocks.confirm_section(
            confirmed,
            evidence,
            inputs,
            ctx,
            section_id="2",
            expected_block_ids=["b-c1", "b-c2"],
            actor_id="doctor-a",
            revision=4,
        )
    assert err_422.value.status_code == 422


# ---------------------------------------------------------------------------
# 约束 4：Critic 三态（off / shadow / assist）及视图隔离 + repair 仅触发于硬冲突
# ---------------------------------------------------------------------------


def test_constraint4_critic_three_modes_and_doctor_view_isolation(setup, monkeypatch):  # noqa: F811
    args, replies, calls = setup
    d.add_heart_fact(args, "F002", "患者胸痛症状较前无明显改善")
    replies["draft"]["summary"] = [{"text": "患者胸痛症状较前好转", "fact_ids": ["F002"]}]
    replies["critic"] = {
        "reviews": [
            {
                "block_id": "b-summary-1",
                "verdict": "issue",
                "issue_types": ["semantic_conflict"],
                "cited_refs": ["F002"],
                "note": "症状变化与原文相反",
            }
        ]
    }

    # 1) off：0 次 Critic 调用，且普通 pending_review 不触发 repair！
    monkeypatch.setenv("MEDQC_MDT_CRITIC_MODE", "off")
    calls.clear()
    out_off = d.run(setup)
    stages_off = [call[0] for call in calls]
    assert "repair" not in stages_off
    assert "critic" not in stages_off
    assert "critic_shadow" not in out_off["model_info_json"]
    assert review._critic_hints({"status": "draft", "revision": 1, "model_info_json": out_off["model_info_json"]}, outdated=False) == []

    # 2) shadow：运行 Critic，但医生端严格不可见（visible_to_doctor=False, assist_hints=[], _critic_hints=[]）。
    monkeypatch.setenv("MEDQC_MDT_CRITIC_MODE", "shadow")
    calls.clear()
    out_shadow = d.run(setup)
    stages_shadow = [call[0] for call in calls]
    assert "critic" in stages_shadow and "repair" not in stages_shadow
    shadow_report = out_shadow["model_info_json"]["critic_shadow"]
    assert shadow_report["mode"] == "shadow"
    assert shadow_report["visible_to_doctor"] is False
    assert shadow_report["assist_hints"] == []
    assert review._critic_hints({"status": "draft", "revision": 1, "model_info_json": out_shadow["model_info_json"]}, outdated=False) == []

    # 3) assist：透出非阻断 assist_hints，但不改写 review_status/verification_status，且版本变化后不再展示陈旧提示。
    monkeypatch.setenv("MEDQC_MDT_CRITIC_MODE", "assist")
    calls.clear()
    out_assist = d.run(setup)
    assist_report = out_assist["model_info_json"]["critic_shadow"]
    assert assist_report["mode"] == "assist"
    assert assist_report["visible_to_doctor"] is True
    assert len(assist_report["assist_hints"]) == 1
    assert out_assist["content_json"]["summary"][0]["review_status"] == "pending_review"
    hints_rev1 = review._critic_hints({"status": "draft", "revision": 1, "model_info_json": out_assist["model_info_json"]}, outdated=False)
    assert len(hints_rev1) == 1
    assert hints_rev1[0]["verdict"] == "issue" and hints_rev1[0]["issue_types"] == ["semantic_conflict"]
    assert review._critic_hints({"status": "draft", "revision": 2, "model_info_json": out_assist["model_info_json"]}, outdated=False) == []
    assert review._critic_hints({"status": "draft", "revision": 1, "model_info_json": out_assist["model_info_json"]}, outdated=True) == []


def test_repair_triggers_only_on_hard_conflict(setup, monkeypatch):  # noqa: F811
    args, replies, calls = setup
    monkeypatch.setenv("MEDQC_MDT_CRITIC_MODE", "off")
    # 构造硬冲突（缺失引文 F999）：应触发最多 1 次 repair。
    replies["draft"]["summary"] = [{"text": "肌酐 142 μmol/L", "fact_ids": ["F999"]}]
    replies["repair"] = {"patches": [{"block_id": "b-summary-1", "text": "肌酐 142 μmol/L", "fact_ids": ["L01"]}]}
    calls.clear()
    d.run(setup)
    stages = [call[0] for call in calls]
    assert stages.count("repair") == 1


# ---------------------------------------------------------------------------
# R1–R7：Codex 独立复审确定的 7 项确定性工程缺陷永久回归
# ---------------------------------------------------------------------------


def test_r1_same_report_multi_row_identity_reorder_duplicate_delete_and_time():
    from app.services.mdt_material.validation import resolve_structured_evidence

    k = {"record_id": "R", "item_id": "K", "item_name": "血钾", "value": "3", "unit": "mmol/L", "report_time": "2026-08-03T09:00:00+08:00"}
    na = {**k, "item_id": "Na", "item_name": "血钠", "value": "138"}
    k_dup_name = {**k, "item_id": "K2", "value": "3.5"}
    saved = {"L01": k, "L02": na}

    # 原序与倒序均稳定解析，互不覆盖。
    for rows in ([k, na], [na, k]):
        resolved = resolve_structured_evidence(_empty_sources(labs=rows), saved_structured=saved)
        assert resolved["L01"] and resolved["L01"]["item_id"] == "K"
        assert resolved["L02"] and resolved["L02"]["item_id"] == "Na"

    # 同名不同 item_id 仍唯一解析；相同稳定键重复出现则拒绝猜测（None）。
    resolved_same_name = resolve_structured_evidence(_empty_sources(labs=[k_dup_name, k, na]), saved_structured=saved)
    assert resolved_same_name["L01"]["item_id"] == "K"
    resolved_ambiguous = resolve_structured_evidence(_empty_sources(labs=[k, dict(k), na]), saved_structured=saved)
    assert resolved_ambiguous["L01"] is None and resolved_ambiguous["L02"]["item_id"] == "Na"

    # 删除 K 或仅篡改 K 的报告时间，L01 失效而 L02 保持有效。
    assert resolve_structured_evidence(_empty_sources(labs=[na]), saved_structured=saved)["L01"] is None
    k_shifted = {**k, "report_time": "2026-08-03T11:00:00+08:00"}
    resolved_shifted = resolve_structured_evidence(_empty_sources(labs=[k_shifted, na]), saved_structured=saved)
    assert resolved_shifted["L01"] is None and resolved_shifted["L02"]["item_id"] == "Na"


def test_r2_historical_missing_mapping_never_falls_back_to_current_order():
    from app.services.mdt_material.validation import resolve_structured_evidence

    na = {"record_id": "R", "item_id": "Na", "item_name": "血钠", "value": "138", "unit": "mmol/L"}
    # 缺 record_id 且当前来源为空 -> L01 必须为 None，禁止直接采信展示行。
    assert resolve_structured_evidence(
        _empty_sources(labs=[]),
        saved_structured={},
        saved_tables={"labs": [{"fact_id": "L01", "item_name": "血钾", "value": "3", "unit": "mmol/L"}]},
    ) == {"L01": None}
    # 历史复核且快照映射全空 -> 返回 {}，禁止按当前列表顺序重建 L01。
    assert resolve_structured_evidence(_empty_sources(labs=[na]), saved_structured={}, saved_tables={}) == {}
    # 首次生成（saved_structured=None, saved_tables=None）仍按序编号。
    fresh = resolve_structured_evidence(_empty_sources(labs=[na]))
    assert fresh["L01"]["item_id"] == "Na"


def test_r3_table_only_displayed_rows_are_verified_without_false_blocking_unrelated_rows():
    snap = _snap("常规查房。")
    fact = {"fact_id": "F01", "document_id": "D1", "quote": "常规查房。"}
    old_k = {"record_id": "R", "item_id": "K", "item_name": "血钾", "value": "3", "unit": "mmol/L", "report_time": "2026-08-03T09:00:00+08:00"}
    unrelated_na = {"record_id": "R2", "item_id": "Na", "item_name": "血钠", "value": "140", "unit": "mmol/L", "report_time": "2026-08-03T10:00:00+08:00"}
    content = {
        "title": {"block_id": "b-t", "text": "常规查房。", "fact_ids": ["F01"]},
        "summary": [{"block_id": "b-s", "text": "常规查房。", "fact_ids": ["F01"]}],
        "discussion_points": [],
        "departments": [],
        "course": [],
        "key_findings": [],
        "labs": [{**old_k, "fact_id": "L01"}],
        "exams": [],
        "data_alerts": [],
        "diagnoses": [],
        "treatment": [],
        "orders": [],
        "prior_consults": [],
        "issues": [],
        "extra_hints": [],
        "rule_hints": [],
        "dept_focus": [],
    }
    ev = {"facts": [fact], "structured": {"L01": old_k}}
    # 1) 展示行完整且无关新增行变动 -> 不误拦。
    assert has_unverified_hard_issues(content, evidence=ev, snapshot=snap, sources=_empty_sources(labs=[old_k, unrelated_na])) is False
    # 2) 表格独有展示行（正文未引用）被删或篡改报告时间 -> 必须阻断。
    assert has_unverified_hard_issues(content, evidence=ev, snapshot=snap, sources=_empty_sources(labs=[])) is True
    shifted = {**old_k, "report_time": "2026-08-03T11:00:00+08:00"}
    assert has_unverified_hard_issues(content, evidence=ev, snapshot=snap, sources=_empty_sources(labs=[shifted])) is True


def test_r4_question_cannot_be_clinical_evidence_and_s4_truncation_checks_full_doc():
    # 1) 仅引用讨论题面 Q01 的临床断言必须硬阻断，不得成为病历摘录。
    snap = _snap("心率平稳。")
    checked = validate_draft(
        {"summary": [{"text": "患者明确肺炎", "fact_ids": ["Q01"]}]},
        snapshot=snap,
        sources=_empty_sources(),
        facts=[],
        nominations={},
        discussion_points=[{"text": "患者明确肺炎"}],
    )
    blk = checked["summary"][0]
    assert blk["provenance"] == "ai_summary" and blk["review_status"] == "hard_conflict"
    assert "citation_unverified" in blk["verification_issues"]

    # 2) S4 抽取阶段截断（quote 仅抽到“气促”/“肺炎”/“出现胸痛”），沿原文坐标复核仍降入 ai_summary/pending_review。
    for full_doc, sliced in (
        ("否认胸痛及气促。", "气促"),
        ("不能排除肺炎。", "肺炎"),
        ("既往出现胸痛，目前已缓解。", "出现胸痛"),
    ):
        s = _snap(full_doc)
        start = full_doc.index(sliced)
        out = validate_draft(
            {"summary": [{"text": sliced, "fact_ids": ["F01"]}]},
            snapshot=s,
            sources=_empty_sources(),
            facts=[{"fact_id": "F01", "document_id": "D1", "quote": sliced, "start": start, "end": start + len(sliced)}],
            nominations={},
            discussion_points=[],
        )
        b = out["summary"][0]
        assert b["provenance"] == "ai_summary" and b["review_status"] == "pending_review", (full_doc, sliced)


def test_r5_mixed_section_preview_and_confirm_share_complete_evidence(setup):  # noqa: F811
    args, replies, _ = setup
    d.add_heart_fact(args, "F002", "胸痛缓解，头痛加重")
    replies["draft"]["summary"] = [{"text": "胸痛加重，头痛缓解", "fact_ids": ["F002"]}]
    out = d.run(setup)
    content = out["content_json"]
    ev = out["evidence_json"]
    ctx = SimpleNamespace(snapshot=args["snapshot"], sources=args["sources"])
    # 标题已核（F001）+ 摘要待审（F002）：预览与提交共享全量引文，均可一次通过。
    preview = review_blocks.section_actions(content, ev, args["inputs"], ctx)["1"]
    assert preview["can_confirm"] is True and preview["pending_block_ids"] == ["b-summary-1"]
    updated, confirmed_ids = review_blocks.confirm_section(
        content, ev, args["inputs"], ctx, section_id="1", expected_block_ids=preview["pending_block_ids"], actor_id="doc", revision=2
    )
    assert confirmed_ids == ["b-summary-1"]
    assert updated["summary"][0]["review_status"] == "approved"

    # 若同节内已核句块（title）引文失效，预览与提交均整节拒绝，且不发生部分提交。
    broken = {**content, "title": {**content["title"], "fact_ids": ["F999"]}}
    preview_bad = review_blocks.section_actions(broken, ev, args["inputs"], ctx)["1"]
    assert preview_bad["can_confirm"] is False and preview_bad["blocked_reason"]
    with pytest.raises(HTTPException) as err:
        review_blocks.confirm_section(broken, ev, args["inputs"], ctx, section_id="1", expected_block_ids=["b-summary-1"])
    assert err.value.status_code == 422


def test_r6_legacy_verified_draft_cannot_bypass_review_and_shadow_stats_hidden(setup):  # noqa: F811
    args, replies, _ = setup
    d.add_heart_fact(args, "F002", "胸痛缓解，头痛加重")
    replies["draft"]["summary"] = [{"text": "胸痛加重，头痛缓解", "fact_ids": ["F002"]}]
    out = d.run(setup)
    ctx = SimpleNamespace(snapshot=args["snapshot"], sources=args["sources"])
    blk = out["content_json"]["summary"][0]
    for k in ("provenance", "origin_provenance", "review_status"):
        blk.pop(k, None)
    blk.update(verification_status="verified", verification_issues=[], verification_notes=[])
    legacy_stats = review_blocks.recount(out["content_json"], out["stats_json"])
    reasons = review._blockers(out, legacy_stats, False, ctx)
    assert reasons and any("旧版" in r or "AI 归纳" in r for r in reasons)

    # shadow 模式统计对医生视图隐藏。
    row_shadow = {
        **out,
        "stats_json": {**out["stats_json"], "critic_shadow": {"mode": "shadow", "flagged_blocks": 1}},
    }
    assert "critic_shadow" not in review._stats(row_shadow, doctor_view=True)
    assert "critic_shadow" in review._stats(row_shadow, doctor_view=False)


def test_r7_explicit_block_ids_and_per_issue_per_dept_confirmation():
    snap = _snap("患者持续胸痛，心电图 ST 段抬高。")
    facts = [{"fact_id": "F01", "document_id": "D1", "quote": "患者持续胸痛，心电图 ST 段抬高。"}]
    ev = {"facts": facts, "structured": {}}
    inputs = {"discussion_points": [{"text": "问题一"}, {"text": "问题二"}]}
    ctx = SimpleNamespace(snapshot=snap, sources=_empty_sources())
    content = validate_draft(
        {
            "title": {"block_id": "b-t", "text": "患者持续胸痛，心电图 ST 段抬高。", "fact_ids": ["F01"]},
            "summary": [],
            "course": [],
            "key_findings": [],
            "data_alerts": [],
            "diagnoses": [],
            "treatment": [],
            "prior_consults": [],
            "issues": [
                {"point_index": 1, "conflict": {"block_id": "b-i1", "text": "题一归纳待审", "fact_ids": ["F01"]}, "evidence": [], "ask_departments": ["心内科"]},
                {"point_index": 2, "conflict": {"block_id": "b-i2", "text": "题二归纳待审", "fact_ids": ["F01"]}, "evidence": [], "ask_departments": ["肾内科"]},
            ],
            "extra_hints": [{"block_id": "b-ex", "text": "补充提示待审", "fact_ids": ["F01"]}],
            "rule_hints": [],
            "dept_focus": [
                {"dept": "心内科", "items": [{"block_id": "b-d1", "check": "心电图", "text": "心内科归纳待审", "fact_ids": ["F01"]}]},
                {"dept": "肾内科", "items": [{"block_id": "b-d2", "check": "肾功能", "text": "肾内科归纳待审", "fact_ids": ["F01"]}]},
            ],
        },
        snapshot=snap,
        sources=_empty_sources(),
        facts=facts,
        nominations={},
        discussion_points=inputs["discussion_points"],
    )
    actions = review_blocks.section_actions(content, ev, inputs, ctx)
    assert actions["7:issue:1"]["can_confirm"] and actions["7:issue:1"]["pending_block_ids"] == ["b-i1"]
    assert actions["7:issue:2"]["can_confirm"] and actions["7:issue:2"]["pending_block_ids"] == ["b-i2"]
    assert actions["7:extra"]["can_confirm"] and actions["7:extra"]["pending_block_ids"] == ["b-ex"]
    assert actions["8:dept:心内科"]["pending_block_ids"] == ["b-d1"]
    assert actions["8:dept:肾内科"]["pending_block_ids"] == ["b-d2"]

    # 1) 漏传或空 block_ids -> 422；整章确认多题 "7" 或多科 "8" -> 422；跨组 block_ids -> 409。
    for bad_sec, bad_ids, code in (
        ("7:issue:1", None, 422),
        ("7:issue:1", [], 422),
        ("7", ["b-i1", "b-i2", "b-ex"], 422),
        ("8", ["b-d1", "b-d2"], 422),
        ("7:issue:1", ["b-i2"], 409),
        ("8:dept:心内科", ["b-d2"], 409),
    ):
        with pytest.raises(HTTPException) as err:
            review_blocks.confirm_section(content, ev, inputs, ctx, section_id=bad_sec, expected_block_ids=bad_ids)
        assert err.value.status_code == code, (bad_sec, bad_ids)

    # 2) 按题确认 7:issue:1 不影响 7:issue:2；按科确认 8:dept:心内科 不影响 8:dept:肾内科。
    after_q1, ids_q1 = review_blocks.confirm_section(
        content, ev, inputs, ctx, section_id="7:issue:1", expected_block_ids=["b-i1"], actor_id="doc", revision=2
    )
    assert ids_q1 == ["b-i1"]
    assert after_q1["issues"][0]["conflict"]["review_status"] == "approved"
    assert after_q1["issues"][1]["conflict"]["review_status"] == "pending_review"
    after_d1, ids_d1 = review_blocks.confirm_section(
        after_q1, ev, inputs, ctx, section_id="8:dept:心内科", expected_block_ids=["b-d1"], actor_id="doc", revision=3
    )
    assert ids_d1 == ["b-d1"]
    assert after_d1["dept_focus"][0]["items"][0]["review_status"] == "approved"
    assert after_d1["dept_focus"][1]["items"][0]["review_status"] == "pending_review"


def test_r4_mixed_question_and_clinical_ref_cannot_borrow_numbers_from_question():
    """Standards P1：病历仅含 Dose 10 mg，题面含血钾 9 mmol/L，混引 ['F001','Q01'] 必须硬阻断；有真实检验 L01 才放行。"""
    snap = _snap("Dose 10 mg。")
    facts = [{"fact_id": "F001", "document_id": "D1", "quote": "Dose 10 mg。"}]
    points = [{"text": "血钾 9 mmol/L 如何解释？"}]
    lab_k9 = {"record_id": "L-K9", "item_id": "K", "item_name": "血钾", "value": "9", "unit": "mmol/L"}

    for refs, expected_status, expected_issue in (
        (["Q01"], "hard_conflict", "citation_unverified"),
        (["F001"], "hard_conflict", "number_unverified"),
        (["F001", "Q01"], "hard_conflict", "number_unverified"),
    ):
        checked = validate_draft(
            {"summary": [{"text": "血钾 9 mmol/L", "fact_ids": refs}]},
            snapshot=snap,
            sources=_empty_sources(),
            facts=facts,
            nominations={},
            discussion_points=points,
        )
        blk = checked["summary"][0]
        assert blk["review_status"] == expected_status, refs
        assert expected_issue in blk["verification_issues"], refs

    # 正对照：同时引用真实检验 L01（血钾 9 mmol/L）与题面 Q01，无数值硬冲突。
    with_real_lab = validate_draft(
        {"summary": [{"text": "血钾 9 mmol/L", "fact_ids": ["L01", "Q01"]}]},
        snapshot=snap,
        sources=_empty_sources(labs=[lab_k9]),
        facts=facts,
        nominations={},
        discussion_points=points,
    )["summary"][0]
    assert with_real_lab["review_status"] in {"data_consistent", "pending_review"}
    assert "number_unverified" not in with_real_lab["verification_issues"]


def test_r1_exam_and_pathology_distinguished_by_source_table():
    """Standards P2：检查与病理报告同 record_id/同名/同结论但 source_table 不同时，禁止错绑。"""
    from app.services.mdt_material.validation import resolve_structured_evidence

    saved_exam = {"source_table": "exam_item_report", "record_id": "same", "exam_name": "合成检查", "conclusion": "合成结论"}
    cur_path = {"source_table": "pathology_exam_report", "record_id": "same", "exam_name": "合成检查", "conclusion": "合成结论"}
    assert resolve_structured_evidence(_empty_sources(exams=[cur_path]), saved_structured={"X01": saved_exam}) == {"X01": None}
    assert resolve_structured_evidence(_empty_sources(exams=[saved_exam, cur_path]), saved_structured={"X01": saved_exam})["X01"]["source_table"] == "exam_item_report"


def test_r6_approval_metadata_and_shadow_stats_sanitization(setup):  # noqa: F811
    """Spec P2：审定记录核验 approved_by / approved_revision（允许跨章编辑不重审），所有医生读路径过滤 shadow 统计。"""
    args, replies, _ = setup
    d.add_heart_fact(args, "F002", "胸痛缓解，头痛加重")
    replies["draft"]["summary"] = [{"text": "胸痛加重，头痛缓解", "fact_ids": ["F002"]}]
    out = d.run(setup)
    ctx = SimpleNamespace(snapshot=args["snapshot"], sources=args["sources"])
    blk = out["content_json"]["summary"][0]
    blk.update(
        review_status="approved",
        verification_status="confirmed_by_doctor",
        verification_issues=[],
        verification_notes=[],
    )
    # 1) 缺 approved_by 或未来修订号（approved_revision > revision）必须阻断。
    out["revision"] = 2
    assert review._blockers(out, review_blocks.recount(out["content_json"], out["stats_json"]), False, ctx)
    blk["approved_by"] = "doctor-a"
    blk["approved_revision"] = 5
    assert review._blockers(out, review_blocks.recount(out["content_json"], out["stats_json"]), False, ctx)
    # 2) 合法审定记录（含后续编辑其他章节导致 revision=3 >= approved_revision=2）正常放行。
    blk["approved_revision"] = 2
    out["revision"] = 3
    assert review._blockers(out, review_blocks.recount(out["content_json"], out["stats_json"]), False, ctx) == []

    # 3) sanitize_doctor_stats 在关闭/开启审核路径均剔除 shadow 统计，且不改动原始 dict。
    raw_stats = {"total_blocks": 5, "critic_shadow": {"mode": "shadow", "flagged_blocks": 2}}
    filtered = review.sanitize_doctor_stats(raw_stats)
    assert "critic_shadow" not in filtered and "critic_shadow" in raw_stats


def test_step3_privacy_clinical_range_exempt_while_phones_blocked():
    """Step 3 实测反例：带单位/标签的临床数值区间不误判隐私，真实电话号与病案号仍阻断。"""
    from app.services.mdt_material.privacy import has_private_marker

    assert has_private_marker("24小时尿量990-1230 mL", allow_redaction_tags=True) is False
    assert has_private_marker("24小时尿量1020-1230 mL", allow_redaction_tags=True) is False
    assert has_private_marker("血红蛋白参考范围1000-2000", allow_redaction_tags=True) is False
    # 负面对照：真实电话号与病案号变体必须继续阻断。
    assert has_private_marker("138-1234-5678", allow_redaction_tags=True) is True
    assert has_private_marker("888-1234", allow_redaction_tags=True) is True
    assert has_private_marker("电话990-1230mL", allow_redaction_tags=True) is True
    assert has_private_marker("病案 No. A-12345", allow_redaction_tags=True) is True


def test_step3_validator_real_model_false_positives_and_controls():
    """Step 3 实测反例：参考范围/科学计数法/频次/趋势双值/尺寸/上下文停药/资料缺口不误报，错误数值与方向反转仍阻断。"""
    from datetime import datetime, timezone
    from app.services.mdt_material.validation import has_directive, validate_draft

    t1 = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 9, 3, 8, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 9, 4, 14, 0, tzinfo=timezone.utc)
    snap = SimpleNamespace(
        documents=[
            {
                "document_id": "D1",
                "dt": t1,
                "content": "入院后因黑便已停用华法林，予质子泵抑制剂抑酸护胃。近48小时体温峰值由 39.4℃降至 37.8℃。建议待循环稳定后评估内镜时机。",
                "aliases": (),
            }
        ],
        cutoff_time=t3,
    )
    sources = _empty_sources(
        labs=[
            {"record_id": "L1", "item_id": "HB1", "item_name": "血红蛋白", "value": "96", "unit": "g/L", "reference_range": "115-150", "abnormal_indicator": "L", "report_time": t1, "available_at": t1},
            {"record_id": "L2", "item_id": "HB2", "item_name": "血红蛋白", "value": "78", "unit": "g/L", "reference_range": "115-150", "abnormal_indicator": "L", "report_time": t2, "available_at": t2},
            {"record_id": "L3", "item_id": "WBC", "item_name": "白细胞", "value": "16.2", "unit": "×10^9/L", "reference_range": "3.5-9.5", "abnormal_indicator": "H", "report_time": t2, "available_at": t2},
            {"record_id": "L4", "item_id": "K", "item_name": "血钾", "value": "5.3", "unit": "mmol/L", "reference_range": "3.5-5.3", "abnormal_indicator": "N", "report_time": t2, "available_at": t2},
        ],
        exams=[
            {"record_id": "X1", "exam_id": "E1", "source_table": "exam_item_report", "exam_name": "胸部增强CT", "conclusion": "右肺上叶尖后段见 3.2 cm × 2.8 cm 分叶状软组织肿块", "report_time": t2, "available_at": t2},
        ],
        orders=[
            {"record_id": "O1", "drug_name": "甲硝唑", "dose": "0.5", "unit": "g", "frequency": "q8h", "route": "静滴", "prescribed_datetime": t2, "available_at": t2},
        ],
    )
    facts = [
        {"fact_id": "F01", "document_id": "D1", "quote": "入院后因黑便已停用华法林，予质子泵抑制剂抑酸护胃"},
        {"fact_id": "F02", "document_id": "D1", "quote": "近48小时体温峰值由 39.4℃降至 37.8℃"},
        {"fact_id": "F03", "document_id": "D1", "quote": "建议待循环稳定后评估内镜时机"},
    ]
    draft = {
        "summary": [
            {"block_id": "b1", "text": "血红蛋白96 g/L（参考范围115-150，偏低）。", "fact_ids": ["L01"]},
            {"block_id": "b2", "text": "白细胞 16.2 ×10^9/L（参考范围3.5-9.5），升高。", "fact_ids": ["L03"]},
            {"block_id": "b3", "text": "血钾5.3 mmol/L（参考范围3.5-5.3，报告标记未见异常）。", "fact_ids": ["L04"]},
            {"block_id": "b4", "text": "血红蛋白由96 g/L降至78 g/L。", "fact_ids": ["L01", "L02"]},
            {"block_id": "b5", "text": "甲硝唑0.5g q8h静滴。", "fact_ids": ["O01"]},
            {"block_id": "b6", "text": "胸部增强CT：右肺上叶尖后段 3.2 cm × 2.8 cm 分叶状软组织肿块。", "fact_ids": ["X01"]},
            {"block_id": "b7", "text": "入院后因黑便已停用华法林。", "fact_ids": ["F01"]},
            {"block_id": "b8", "text": "近48小时体温峰值由39.4℃降至37.8℃。", "fact_ids": ["F02"]},
            {"block_id": "b9", "text": "病历未见内镜安排及循环稳定评估记录。", "fact_ids": ["F03"]},
            # 负面对照：错误参考范围、错误频次、方向反转、用药状态反转仍须 hard_conflict。
            {"block_id": "bad_range", "text": "血红蛋白96 g/L（参考范围115-200，偏低）。", "fact_ids": ["L01"]},
            {"block_id": "bad_freq", "text": "甲硝唑0.5g q12h静滴。", "fact_ids": ["O01"]},
            {"block_id": "bad_dir", "text": "血红蛋白96 g/L，正常。", "fact_ids": ["L01"]},
            {"block_id": "bad_med", "text": "华法林仍在服。", "fact_ids": ["F01"]},
        ]
    }
    checked = validate_draft(draft, snapshot=snap, sources=sources, facts=facts, nominations={"anomalies": [], "rules": []})
    by_id = {b["block_id"]: b for b in checked["summary"]}
    for ok_id in ("b1", "b2", "b3", "b4", "b5", "b6", "b7", "b8", "b9"):
        assert by_id[ok_id]["review_status"] != "hard_conflict", f"{ok_id} unexpectedly hard_conflict: {by_id[ok_id]}"
    for bad_id in ("bad_range", "bad_freq", "bad_dir", "bad_med"):
        assert by_id[bad_id]["review_status"] == "hard_conflict", f"{bad_id} must remain hard_conflict: {by_id[bad_id]}"
    assert has_directive("建议核实外院抗感染治疗的具体方案与疗效。") is False
    assert has_directive("建议复查后立即停用丙药") is True


def test_step3_critic_enum_prompt_and_chinese_alias_normalization():
    """Step 3 实测反例：Critic 提示词显式声明英文枚举，解析器规范化中文同义标签同时拒绝未知垃圾值。"""
    from app.services.mdt_material import critic

    for code in critic._VALID_ISSUES:
        assert code in critic._CRITIC_INSTRUCTIONS
    batch = [
        {
            "block_id": "b1",
            "section": "dept_focus",
            "programmatic_status": "wording_unverified",
            "programmatic_issues": ["wording_unverified"],
            "evidence_complete": True,
            "evidence_spans": [{"fact_id": "F004"}],
            "sent_fact_ids": {"F004"},
        },
        {
            "block_id": "b2",
            "section": "dept_focus",
            "programmatic_status": "wording_unverified",
            "programmatic_issues": ["wording_unverified"],
            "evidence_complete": True,
            "evidence_spans": [{"fact_id": "F007"}],
            "sent_fact_ids": {"F007"},
        },
        {
            "block_id": "b3",
            "section": "summary",
            "programmatic_status": "wording_unverified",
            "programmatic_issues": ["wording_unverified"],
            "evidence_complete": True,
            "evidence_spans": [{"fact_id": "F001"}],
            "sent_fact_ids": {"F001"},
        },
    ]
    verdicts, _, _, invalid_batch = critic._validate_batch_response(
        batch,
        {
            "reviews": [
                {"block_id": "b1", "verdict": "issue", "issue_types": ["无依据推断"], "cited_refs": ["F004"], "note": "未见心电图"},
                {"block_id": "b2", "verdict": "issue", "issue_types": ["主体错位/事实偏差"], "cited_refs": ["F007"], "note": "主体偷换"},
                {"block_id": "b3", "verdict": "issue", "issue_types": ["未知乱码类别"], "cited_refs": ["F001"], "note": "非法"},
            ]
        },
    )
    assert invalid_batch is False
    assert verdicts["b1"]["verdict"] == "issue" and verdicts["b1"]["issue_types"] == ["unsupported_claim"] and verdicts["b1"]["reason_code"] == "ok"
    assert verdicts["b2"]["verdict"] == "issue" and verdicts["b2"]["issue_types"] == ["semantic_conflict"] and verdicts["b2"]["reason_code"] == "ok"
    assert verdicts["b3"]["verdict"] == "uncertain" and verdicts["b3"]["reason_code"] == "invalid_critic_verdict"


def test_step3_cardiology_ecg_checklist_not_triggered_by_afib_diagnosis():
    """Step 3 实测反例：仅提及房颤诊断不得触发心内科心电图核对项，避免补写捏造已行心电图。"""
    from app.services.mdt_material.extraction import DEPT_CHECKLIST

    ecg_keywords = dict(DEPT_CHECKLIST["心血管内科"])["心电图"]
    assert "房颤" not in ecg_keywords
    assert "心电图" in ecg_keywords and "ECG" in ecg_keywords


def test_step3_nomination_prompt_constraint_and_critic_batch_block_cap():
    """Step 3 第二轮新发现 A/B：禁止自编未提名 alert_id/rule_id 约束 + Critic 单批最大句块数上限。"""
    from app.services.mdt_material import critic, pipeline

    assert "严禁自行编造 nominations 中未列出的 alert_id 或 rule_id" in pipeline._INSTRUCTIONS
    assert "nominations.anomalies 为空时 data_alerts 必须为 []" in pipeline._INSTRUCTIONS

    items = [{"block_id": f"b-{i}", "chars": 100} for i in range(35)]
    batches, overflow = critic._pack_batches(items, max_batch_chars=18000, max_total_chars=72000, max_batch_blocks=16)
    assert not overflow
    assert [len(b) for b in batches] == [16, 16, 3]


def test_real_hospital_registration_null_fallback_and_snapshot_fallback(monkeypatch):
    """缺陷 1：inpat_registration 空值时从有效 admission_record/discharge_record 回退时间、科室与模型身份。"""
    from datetime import datetime, timedelta, timezone
    from app.services import case_material_snapshot as material
    from app.services.mdt_material import privacy, snapshot, sources

    case = dict(institute_id="SYN-I01", patient_id="SYN-P01", visit_id="SYN-V01")
    monkeypatch.setattr(material, "source_binding", lambda identity: "syn-bind")
    monkeypatch.setattr(sources.assembly, "default_source_schema", lambda: "cdm")
    capture = {
        "binding": "syn-bind",
        "identity": list(case.values()),
        "schema": "cdm",
        "tables": {
            "inpat_registration": [
                {**case, "admission_datetime": None, "discharge_datetime": None, "admission_dept_name": None, "name": None, "mr_no": None}
            ],
            "admission_record": [
                {**case, "admission_datetime": "2026-08-01 09:00:00", "dept_name": "作废科", "document_status": "已作废", "name": "作废名"},
                {**case, "admission_datetime": "2026-08-02 10:15:00", "dept_name": "神经内科", "document_status": "Save", "name": "合成甲", "mr_no": "MR9001"},
            ],
            "discharge_record": [
                {**case, "discharge_time": "2026-08-10 11:30:00", "dept_name": "神经内科", "document_status": "Save"},
            ],
        },
        "columns": {
            "inpat_registration": tuple({*case, "admission_datetime", "discharge_datetime", "admission_dept_name", "name", "mr_no"}),
            "admission_record": tuple({*case, "admission_datetime", "dept_name", "document_status", "name", "mr_no"}),
            "discharge_record": tuple({*case, "discharge_time", "dept_name", "document_status"}),
        },
    }
    with material.activate(capture):
        plain = sources.load_registration(**case, for_model=False)
        for_model = sources.load_registration(**case, for_model=True)
    assert plain["admission_datetime"] == "2026-08-02 10:15:00"
    assert plain["discharge_datetime"] == "2026-08-10 11:30:00"
    assert plain["admission_dept_name"] == "神经内科"
    assert "name" not in plain and "mr_no" not in plain
    assert for_model["name"] == "合成甲" and for_model["mr_no"] == "MR9001"
    # 回填真实患者标识后，privacy.identities 正常通过（不弱化三坐标禁代身份规则）。
    eff = privacy.identities(privacy.IdentityScope(tuple(case.values()), (for_model["name"], for_model["mr_no"]), "syn"))
    assert "合成甲" in eff and "MR9001" in eff

    # snapshot.build_snapshot 二级兜底：registration 缺时间时从有效 admission_record/discharge_record 回退。
    now = datetime(2026, 8, 12, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    docs = [
        {"document_id": "D-BAD", "doc_type": "admission_record", "material_selected": False, "admission_datetime": "2026-07-01 08:00:00", "record_time": "2026-07-01 09:00:00", "content": "作废入院"},
        {"document_id": "D1", "doc_type": "admission_record", "admission_datetime": "2026-08-02 10:15:00", "record_time": "2026-08-02 12:00:00", "content": "有效入院记录正文"},
        {"document_id": "D2", "doc_type": "discharge_record", "discharge_time": "2026-08-10 11:30:00", "record_time": "2026-08-10 11:00:00", "content": "有效出院记录正文"},
    ]
    snap = snapshot.build_snapshot(docs, {**case, "admission_datetime": None, "discharge_datetime": None}, now=now)
    assert snap.admission_time == datetime(2026, 8, 2, 10, 15, tzinfo=timezone(timedelta(hours=8)))
    assert snap.discharge_time == datetime(2026, 8, 10, 11, 30, tzinfo=timezone(timedelta(hours=8)))


def test_real_hospital_read_scope_captures_validation_material_for_pdf_copy(monkeypatch):
    """缺陷 2：pdfp_/pdfv_ 验证样本集副本在 read_scope 中自动调用 capture_validation_material。"""
    from contextlib import nullcontext
    from unittest.mock import MagicMock
    from app.services import case_material_snapshot as material
    from app.services.mdt_material import sources

    conn = MagicMock()
    conn.engine = MagicMock()
    captured_calls = []

    monkeypatch.setattr(sources.primary, "live_context", lambda identity: nullcontext())
    monkeypatch.setattr(sources, "material_source_schema", lambda **kw: "pdfmat_0123456789ab")
    monkeypatch.setattr(sources, "_connection", lambda schema: nullcontext(conn))
    monkeypatch.setattr(material, "source_binding", lambda identity: "pdf-bind")
    monkeypatch.setattr(
        sources,
        "capture_validation_material",
        lambda c, identity: (
            captured_calls.append(identity),
            {"identity": list(identity), "schema": "pdfmat_0123456789ab", "excluded_document_ids": {}},
        )[1],
    )

    pdf_id = ("SYN-I01", "pdfp_001", "pdfv_001")
    with sources.read_scope(pdf_id):
        ctx = material.context()
        assert ctx is not None
        assert ctx["schema"] == "pdfmat_0123456789ab"
        assert ctx["validation_material"]["identity"] == list(pdf_id)
    assert captured_calls == [pdf_id]

    # 非验证样本集副本零额外调用。
    real_id = ("SYN-I01", "PAT-001", "VIS-001")
    with sources.read_scope(real_id):
        ctx = material.context()
        assert ctx is not None and "validation_material" not in ctx
    assert captured_calls == [pdf_id]


def test_real_hospital_privacy_scrub_and_markers_without_weakening_pii():
    """缺陷 3：真实医院常见临床写法不再误拦，同时保留并强化真实 PII 拦截防线。"""
    from app.services.mdt_material.privacy import has_private_marker, preflight_document, scrub

    known = ("SYN-I01", "SYN-P01", "SYN-V01", "合成甲", "MR9001")
    real_hospital_notes = [
        "遵会诊意见执行。医生签名：模拟甲 /模拟乙",
        "医师签名：模拟丙          日期：2026-08-03",
        "主持人签名：\n记录者签名：",
        "心肌标志物 MYO 5036.27 ng/ml，proBNP测定:proBNP 5170.00 pg/ml，cTnT 5758.000 pg/ml。",
        "血气：SPO2 100%，pO2 100.00 mmHg，pH 7.48。",
        "咪达唑仑+舒芬太尼镇静镇痛，间羟胺维持血压。",
        "扫及鼻中隔偏曲。2026-\n08-28 腹部彩超(肝、胆、胰、脾)未见异常。",
        "于06:42床旁血气分析危急值报告，操作地点：ICU[当前3床]，ICU9床床旁复查。",
        "采用紧急输血，输入0231126014102B型Rh(D)阳性去白细胞悬浮红细胞。",
        "与患者家属电话沟通，患者电话中表示同意使用。接检验科电话危急值报告，电话请临床药学会诊后指示。NRS-2002评分≥3分，能量约1500-1600Kcal。",
        "查看患者：双侧基底节区及左侧侧脑室旁腔隙性脑梗死，左肩部及腋窝区软组织肿胀。",
        "患者自患病以来曾在当地乡镇卫生院治疗。较CT20251005008片比较未见增多，造影导管型号:11511012。",
        "姓名：\n合成甲\n入院日期：2026-08-01",
    ]
    for text in real_hospital_notes:
        safe = preflight_document(text, known)
        assert "合成甲" not in safe
        assert "0231126014102" not in safe
        assert "CT20251005008" not in safe
        assert "11511012" not in safe

    # 负面对照：真实 PII 绝不放行。
    assert has_private_marker("病案 No. A-12345", allow_redaction_tags=True) is True
    assert has_private_marker("MR12345", allow_redaction_tags=True) is True
    assert has_private_marker("住于合成县合成村三组", allow_redaction_tags=True) is True
    assert has_private_marker("电话：138-1234-5678", allow_redaction_tags=True) is True
    assert has_private_marker("电话990-1230mL", allow_redaction_tags=True) is True
    assert has_private_marker("ICU3床", allow_redaction_tags=True) is True
    assert "合成甲" not in scrub("姓名：\n合成甲\n入院日期：2026-08-01", known)

    # LIS 检验项目编码（item_code）如 AA0268 不被误判病案号，同时 Critic 投影不得透传 exam_id UUID。
    from app.services.mdt_material import critic as critic_mod, privacy as privacy_mod
    from app.services.mdt_material.validation import _Reference

    privacy_mod._assert_no_private_residue({"labs": [{"item_code": "AA0268", "item_name": "白细胞"}]})
    proj = critic_mod._project_reference(
        "X01",
        _Reference(
            "双肺未见异常",
            ("E1",),
            {"record_id": "E1", "exam_id": "53a9014b-e190-5095-88ee-80fe8ba759d1", "exam_name": "检查报告", "conclusion": "双肺未见异常"},
            kind="exams",
        ),
    )
    assert "exam_id" not in proj["payload"] and "record_id" not in proj["payload"]
    privacy_mod._assert_no_private_residue(proj["payload"])


def test_real_hospital_extraction_parse_tolerance_and_light_allowance():
    """缺陷 4 & 5：S4 _parse 容忍少量超长/未定位单条而不炸毁整段，light 档不再因低 token 截断。"""
    from app.services.mdt_material import extraction
    from app.services.mdt_material.validation import locate_quote

    # locate_quote 默认 80 字边界保持不变。
    assert locate_quote("A" * 81, "A" * 81) is None

    # light 档 392 字文档不再仅给 196 tokens，同时 1000 字文档保持 <= 600 兼容预算降级测试。
    assert extraction._allowance("检" * 392, "light") >= 550
    assert extraction._allowance("检" * 1000, "light") <= 600

    # _parse：5 条中 4 条逐字命中 + 1 条轻微改写未命中 -> 保留 4 条逐字命中事实。
    doc = "诊断：高血压病3级。心率78次/分。血压130/80mmHg。予氨氯地平5mg口服。血钾4.1mmol/L。"
    seg = extraction._Segment("D1.1", 0, doc, "intensive", doc)
    parsed = extraction._parse(
        [seg],
        {
            "segments": [
                {
                    "segment_id": "D1.1",
                    "facts": [
                        {"category": "诊断", "quote": "诊断：高血压病3级"},
                        {"category": "症状体征", "quote": "心率78次/分"},
                        {"category": "症状体征", "quote": "血压130/80mmHg"},
                        {"category": "治疗用药", "quote": "予氨氯地平5mg口服"},
                        {"category": "检验", "quote": "血钾四点一毫摩尔每升（轻微改写）"},
                    ],
                }
            ]
        },
    )
    assert "D1.1" in parsed and len(parsed["D1.1"]) == 4

    # 负面对照：大面积未命中（4/5 失效）或结构畸形（None）仍必须拒收整段触发重试。
    drift = extraction._parse(
        [seg],
        {
            "segments": [
                {
                    "segment_id": "D1.1",
                    "facts": [
                        {"category": "诊断", "quote": "诊断：高血压病3级"},
                        {"category": "症状体征", "quote": "不存在1"},
                        {"category": "症状体征", "quote": "不存在2"},
                        {"category": "症状体征", "quote": "不存在3"},
                        {"category": "症状体征", "quote": "不存在4"},
                    ],
                }
            ]
        },
    )
    assert drift == {}


def test_real_hospital_clinical_formats_lab_exam_and_drug_order():
    """缺陷 6：检验 *10~9/L 单位、referencevalue_max 区间串、空 exam_name 回退与集采/规格括号医嘱名匹配。"""
    from datetime import datetime, timezone
    from app.services.mdt_material import anomalies, sources
    from app.services.mdt_material.validation import validate_draft

    # 1) sources._lab 不再把 referencevalue_max='1.8-6.3' 拼成 '—-1.8-6.3'；sources._exam 空名回退 '检查报告'。
    lab_row = sources._lab(
        {
            "document_id": "L1",
            "item_code": "NEUT",
            "item_name": "中性粒细胞绝对值",
            "result": "7.5",
            "unit": "*10~9/L",
            "abnormal_indicator": "H",
            "reference_range": "",
            "referencevalue_min": "",
            "referencevalue_max": "1.8-6.3",
        }
    )
    assert lab_row["reference_range"] == "1.8-6.3"
    exam_row = sources._exam("exam_item_report", {"document_id": "E1", "exam_id": "X1", "exam_name": "", "exam_conclusion": "双肺未见明显异常"})
    assert exam_row["exam_name"] == "检查报告"

    # 2) anomalies 单位归一化：*10~9/L 与 ×10^9/L 统一。
    assert anomalies._norm_unit("*10~9/L") == anomalies._norm_unit("×10^9/L") == "×10^9/L"

    # 3) validation：*10~9/L 匹配 ×10^9/L，历史 —-1.8-6.3 正常解析，(JC)氯吡格雷(75mg*28片) 匹配通用名并拦错。
    t1 = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 9, 2, 10, 0, tzinfo=timezone.utc)
    snap = SimpleNamespace(documents=[], cutoff_time=t2)
    src = _empty_sources(
        labs=[
            {
                "record_id": "L1",
                "item_id": "NEUT",
                "item_name": "中性粒细胞绝对值",
                "value": "7.5",
                "unit": "*10~9/L",
                "reference_range": "—-1.8-6.3",
                "abnormal_indicator": "H",
                "report_time": t1,
                "available_at": t1,
            }
        ],
        orders=[
            {
                "record_id": "O1",
                "drug_name": "(JC)硫酸氢氯吡格雷片(75mg*28片)",
                "dose": "75",
                "unit": "mg",
                "frequency": "qd",
                "route": "口服",
                "prescribed_datetime": t1,
                "available_at": t1,
            }
        ],
    )
    draft = {
        "summary": [
            {"block_id": "ok_lab", "text": "中性粒细胞绝对值 7.5 ×10^9/L（参考范围1.8-6.3，偏高）。", "fact_ids": ["L01"]},
            {"block_id": "ok_drug_dose", "text": "硫酸氢氯吡格雷片 75 mg 口服。", "fact_ids": ["O01"]},
            {"block_id": "ok_drug_state", "text": "目前在用硫酸氢氯吡格雷片。", "fact_ids": ["O01"]},
            {"block_id": "bad_drug_dose", "text": "硫酸氢氯吡格雷片 150 mg 口服。", "fact_ids": ["O01"]},
            {"block_id": "bad_drug_stop", "text": "硫酸氢氯吡格雷片已停用。", "fact_ids": ["O01"]},
        ]
    }
    checked = validate_draft(draft, snapshot=snap, sources=src, facts=[], nominations={"anomalies": [], "rules": []})
    by_id = {b["block_id"]: b for b in checked["summary"]}
    assert by_id["ok_lab"]["review_status"] != "hard_conflict"
    assert by_id["ok_drug_dose"]["review_status"] != "hard_conflict"
    assert by_id["ok_drug_state"]["review_status"] != "hard_conflict"
    assert by_id["bad_drug_dose"]["review_status"] == "hard_conflict"
    assert by_id["bad_drug_stop"]["review_status"] == "hard_conflict"
