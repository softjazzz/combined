"""第一阶段结构化事实直出 + 确定性合成反例回归测试（零真实模型调用）。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services.mdt_material import pipeline
from app.services.mdt_material.draft import DraftError, _dedupe_diagnoses, _issues, direct_tables
from app.services.mdt_material.snapshot import build_snapshot
from app.services.mdt_material.sources import SourceSet
from app.services.mdt_material.structured_projection import (
    build_exam_cards,
    build_key_finding_cards,
    build_lab_trend_cards,
    build_prior_consult_cards,
    matches_structured_card_projection,
)
from app.services.mdt_material.validation import resolve_references, validate_draft


def _lab(rid, name, value, unit, t, *, abn="H", ref="0-125"):
    return {
        "record_id": rid,
        "item_code": name,
        "item_name": name,
        "value": value,
        "unit": unit,
        "abnormal_indicator": abn,
        "reference_range": ref,
        "report_time": datetime.fromisoformat(t),
        "available_at": datetime.fromisoformat(t),
    }


def _exam(rid, name, conclusion, t):
    return {
        "record_id": rid,
        "exam_name": name,
        "conclusion": conclusion,
        "report_time": datetime.fromisoformat(t),
        "available_at": datetime.fromisoformat(t),
    }


def test_lab_trend_card_preserves_intraday_valley_and_passes_strict_validation():
    """Codex 核心反例：同日 08:00 96% -> 10:00 88% -> 12:00 98% -> 14:00 100% 必须保留 88% 谷值并精确到分钟。"""
    sources = SourceSet(
        {"lab": "present", "exam": "empty", "drug_order": "empty"},
        labs=[
            _lab("lab1", "氧饱和度", "96", "%", "2026-07-30T08:00:00", abn="N", ref="95-100"),
            _lab("lab2", "氧饱和度", "88", "%", "2026-07-30T10:00:00", abn="L", ref="95-100"),
            _lab("lab3", "氧饱和度", "98", "%", "2026-07-30T12:00:00", abn="N", ref="95-100"),
            _lab("lab4", "氧饱和度", "100", "%", "2026-07-30T14:00:00", abn="N", ref="95-100"),
        ],
        exams=[],
        orders=[],
        binding_key="syn",
    )
    tables = direct_tables(sources)
    cards = build_lab_trend_cards(tables["labs"])
    assert len(cards) == 1
    card = cards[0]
    assert card["card_id"] == "LT01"
    # 必须完整保留 08:00(首)、10:00 88%(谷值)、14:00 100%(末/峰)，绝不隐藏中间低氧
    assert "08:00" in card["text"] and "10:00 88%" in card["text"] and "14:00 100%" in card["text"]
    assert len(card["fact_ids"]) == 3

    snap = build_snapshot(
        [{"document_id": "D1", "document_type": "daily_course_record", "record_time": "2026-07-30 15:00:00", "content": "监测血氧波动。"}],
        {"admission_datetime": "2026-07-30 07:00:00"},
        now=datetime(2026, 7, 31),
    )
    draft = {
        "key_findings": [
            {"block_id": "b-kf-1", "text": card["text"], "inferred": False, "fact_ids": card["fact_ids"]}
        ]
    }
    checked = validate_draft(
        draft,
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"anomalies": [], "rules": []},
    )
    blk = checked["key_findings"][0]
    assert blk["provenance"] == "structured"
    assert blk["review_status"] == "data_consistent"
    assert blk["verification_issues"] == []

    # 篡改数值（88% -> 99%）必须立即失配并触发 hard_conflict 红灯，绝不放行
    tampered_draft = {
        "key_findings": [
            {
                "block_id": "b-kf-1",
                "text": card["text"].replace("88%", "99%"),
                "inferred": False,
                "fact_ids": card["fact_ids"],
            }
        ]
    }
    tampered_checked = validate_draft(
        tampered_draft,
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"anomalies": [], "rules": []},
    )
    assert tampered_checked["key_findings"][0]["review_status"] == "hard_conflict"
    assert "number_unverified" in tampered_checked["key_findings"][0]["verification_issues"]


def test_lab_trend_separates_different_units_and_handles_his_ten_pow_unit():
    """不同单位绝不混并；院内 ×*109/L 单位规范直出且通过结构化核验。"""
    sources = SourceSet(
        {"lab": "present", "exam": "empty", "drug_order": "empty"},
        labs=[
            _lab("d1", "D-二聚体", "3.73", "μg/mL", "2026-08-15T08:00:00", abn="H", ref="0-0.55"),
            _lab("d2", "D-二聚体", "3730", "ng/mL", "2026-08-16T08:00:00", abn="H", ref="0-550"),
            _lab("w1", "*白细胞计数", "19.68", "×*109/L", "2026-08-15T08:00:00", abn="H", ref="3.5-9.5"),
            _lab("w2", "*白细胞计数", "8.73", "×*109/L", "2026-08-18T08:00:00", abn="N", ref="3.5-9.5"),
        ],
        exams=[],
        orders=[],
        binding_key="syn",
    )
    tables = direct_tables(sources)
    cards = build_lab_trend_cards(tables["labs"])
    dd_cards = [c for c in cards if "D-二聚体" in c["metric"]]
    assert len(dd_cards) == 2

    wbc_card = next(c for c in cards if "白细胞" in c["metric"])
    assert "19.68×10^9/L" in wbc_card["text"] and "8.73×10^9/L" in wbc_card["text"]

    snap = build_snapshot([], {"admission_datetime": "2026-08-14 08:00:00"}, now=datetime(2026, 8, 19))
    checked = validate_draft(
        {"key_findings": [{"block_id": "b-kf-1", "text": wbc_card["text"], "inferred": False, "fact_ids": wbc_card["fact_ids"]}]},
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"anomalies": [], "rules": []},
    )
    assert checked["key_findings"][0]["provenance"] == "structured"
    assert checked["key_findings"][0]["review_status"] == "data_consistent"


def test_exam_card_structured_projection_and_directive_still_blocked():
    """检查直出卡正常为 structured/data_consistent；若原文含指令句仍严格拦截，不绕过安全门禁。"""
    sources = SourceSet(
        {"lab": "empty", "exam": "present", "drug_order": "empty"},
        labs=[],
        exams=[
            _exam("x1", "右心声学造影", "右心声学造影阳性I级，考虑卵圆孔未闭。", "2026-07-19T11:24:00"),
            _exam("x2", "胸部CT", "请予口服丁药并立即停用抗凝药", "2026-07-20T09:00:00"),
            _exam(
                "x3",
                "胸部增强CT",
                "右肺上叶尖段部分实性结节影，考虑肺Ca可能，较2026-07-15旧片比较变化不著；右肺散在炎变，与2026-07-15片相比左肺下叶病灶吸收，余肺未见明显新发异常结节影，请结合临床及其他检查进一步评估。",
                "2026-07-20T14:00:00",
            ),
        ],
        orders=[],
        binding_key="syn",
    )
    tables = direct_tables(sources)
    cards = build_exam_cards(tables["exams"])
    assert len(cards) == 3
    snap = build_snapshot([], {"admission_datetime": "2026-07-15 08:00:00"}, now=datetime(2026, 7, 21))
    checked = validate_draft(
        {
            "key_findings": [
                {"block_id": "b-kf-1", "text": cards[0]["text"], "inferred": False, "fact_ids": cards[0]["fact_ids"]},
                {"block_id": "b-kf-2", "text": cards[1]["text"], "inferred": False, "fact_ids": cards[1]["fact_ids"]},
                {"block_id": "b-kf-3", "text": cards[2]["text"], "inferred": False, "fact_ids": cards[2]["fact_ids"]},
            ]
        },
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"anomalies": [], "rules": []},
    )
    assert checked["key_findings"][0]["provenance"] == "structured"
    assert checked["key_findings"][0]["review_status"] == "data_consistent"
    assert checked["key_findings"][1]["review_status"] == "hard_conflict"
    assert "directive_unverified" in checked["key_findings"][1]["verification_issues"]
    # 含旧片对比日期和“变化不著”的长结论裁剪直出卡仍为 structured/data_consistent，不误报否定或日期冲突
    assert checked["key_findings"][2]["provenance"] == "structured"
    assert checked["key_findings"][2]["review_status"] == "data_consistent"


def test_pipeline_end_to_end_card_id_selection_skips_compress_and_stays_data_consistent(monkeypatch):
    """端到端管线：模型仅通过 card_id 选卡，服务端渲染直出、跳过 compress 改写，终稿直接 data_consistent。"""
    docs = [
        {
            "document_id": "D1",
            "document_type": "daily_course_record",
            "record_time": "2026-08-11 09:00:00",
            "content": "前壁ST段抬高型心肌梗死。急性心力衰竭。监测心衰指标变化。",
        },
        {
            "document_id": "D2",
            "document_type": "consultation_record",
            "record_time": "2026-08-10 10:00:00",
            "content": "心内科会诊意见：目前心功能不全，继续监测出入量与BNP趋势。",
        },
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-07-30 08:00:00"}, now=datetime(2026, 8, 12))
    sources = SourceSet(
        {"lab": "present", "exam": "present", "drug_order": "empty"},
        labs=[
            _lab("p1", "proBNP", "5170.00", "pg/ml", "2026-07-30T09:00:00", abn="H", ref="0-125"),
            _lab("p2", "proBNP", "19511.00", "pg/ml", "2026-07-31T09:00:00", abn="H", ref="0-125"),
            _lab("p3", "proBNP", "5281.00", "pg/ml", "2026-08-11T09:00:00", abn="H", ref="0-125"),
        ],
        exams=[_exam("e1", "心脏彩超", "左室射血分数降低，二尖瓣轻度反流。", "2026-08-05T10:00:00")],
        orders=[],
        binding_key="syn",
    )
    facts = [
        {"fact_id": "F001", "document_id": "D1", "date": "2026-08-11", "category": "诊断", "quote": "前壁ST段抬高型心肌梗死"},
        {"fact_id": "F002", "document_id": "D1", "date": "2026-08-11", "category": "病程", "quote": "监测心衰指标变化"},
        {"fact_id": "F003", "document_id": "D2", "date": "2026-08-10", "category": "会诊意见", "quote": "心内科会诊意见：目前心功能不全，继续监测出入量与BNP趋势。"},
    ]
    seen_stages = []

    async def fake_gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        seen_stages.append((stage, payload))
        if stage == "draft":
            assert "key_finding_cards" in payload
            assert "prior_consult_cards" in payload
            return {
                "title": {"text": "前壁ST段抬高型心肌梗死MDT讨论", "fact_ids": ["F001"]},
                "summary": [{"text": "前壁ST段抬高型心肌梗死", "fact_ids": ["F001"], "inferred": True}],
                "course": [{"text": "监测心衰指标变化", "fact_ids": ["F002"]}],
                "diagnoses": [{"text": "前壁ST段抬高型心肌梗死", "fact_ids": ["F001"]}],
                "key_findings": [{"card_id": "LT01"}, {"card_id": "XT01"}],
                "prior_consults": [{"card_id": "PC01"}],
                "issues": [
                    {
                        "point_index": 1,
                        "conflict": {"text": "心衰指标变化评估", "fact_ids": ["F002"]},
                        "evidence": [{"text": "监测心衰指标变化", "fact_ids": ["F002"]}],
                        "ask_departments": [],
                    }
                ],
            }
        raise AssertionError(f"Unexpected stage: {stage}")

    monkeypatch.setattr(pipeline, "call_json", fake_gateway)
    out = asyncio.run(
        pipeline.generate_draft(
            snapshot=snap,
            sources=sources,
            prepared=SimpleNamespace(warnings=[], gaps=SimpleNamespace(qc=[], department_checklist=[])),
            inputs={
                "discussion_points": [{"text": "评估心衰管理方案", "origin": "doctor"}],
                "departments": [],
                "length": "standard",
                "scene": "internal",
            },
            facts=facts,
            nominations={"rules": [], "anomalies": []},
            identity=object(),
            client=object(),
        )
    )
    # 绝不触发 compress 或 repair（LT01 超 60 字但属结构化直出卡应跳过 compress，且零硬冲突）
    assert [s for s, _ in seen_stages] == ["draft"]
    kfs = out["content_json"]["key_findings"]
    assert len(kfs) == 2
    assert "5170.00pg/ml" in kfs[0]["text"] and "19511.00pg/ml" in kfs[0]["text"] and "5281.00pg/ml" in kfs[0]["text"]
    assert kfs[0]["provenance"] == "structured" and kfs[0]["review_status"] == "data_consistent"
    assert kfs[1]["provenance"] == "structured" and kfs[1]["review_status"] == "data_consistent"
    assert out["stats_json"]["review_status_counts"].get("hard_conflict", 0) == 0


def test_deterministic_counterexamples_and_codex_p1_invariants():
    """固化全部确定性反例：单位错配、跨日时间错位、单议题无证据合并、复合诊断去重防吞并。"""
    sources = SourceSet(
        {"lab": "present", "exam": "empty", "drug_order": "empty"},
        labs=[
            _lab("h1", "血红蛋白", "94", "g/L", "2026-08-11T08:00:00", abn="L", ref="115-150"),
            _lab("c1", "CRP", "195.9", "mg/L", "2026-08-01T08:00:00", abn="H", ref="0-10"),
            _lab("c2", "CRP", "72.5", "mg/L", "2026-08-04T08:00:00", abn="H", ref="0-10"),
            _lab("d1", "D-二聚体", "3.73", "μg/mL", "2026-08-15T08:00:00", abn="H", ref="0-0.55"),
        ],
        exams=[],
        orders=[],
        binding_key="syn",
    )
    snap = build_snapshot([], {"admission_datetime": "2026-08-01 07:00:00"}, now=datetime(2026, 8, 16))
    # 1. 数值篡改 / 单位错配 / 时间错位全部必须 hard_conflict
    bad_blocks = [
        {"block_id": "b-kf-1", "text": "2026-08-11 血红蛋白 140g/L", "inferred": False, "fact_ids": ["L01"]},
        {"block_id": "b-kf-2", "text": "2026-08-15 D-二聚体 3.73mg/L", "inferred": False, "fact_ids": ["L04"]},
        {"block_id": "b-kf-3", "text": "2026-08-04 CRP 195.9mg/L", "inferred": False, "fact_ids": ["L02", "L03"]},
    ]
    checked = validate_draft(
        {"key_findings": bad_blocks},
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"anomalies": [], "rules": []},
    )
    for blk in checked["key_findings"]:
        assert blk["review_status"] == "hard_conflict"

    # 2. Codex P1-1：单议题拆分含无证据项必须失败关闭
    with pytest.raises(DraftError, match="discussion_mismatch"):
        _issues(
            {
                "issues": [
                    {"point_index": 1, "conflict": {"text": "高血压病", "fact_ids": ["F01"]}, "evidence": [{"text": "A", "fact_ids": ["F01"]}]},
                    {"point_index": 2, "conflict": {"text": "另一项无依据", "fact_ids": []}, "evidence": [{"text": "B", "fact_ids": ["F01"]}]},
                ]
            },
            {"discussion_points": [{"text": "单议题"}], "departments": []},
        )

    # 3. Codex P1-2：复合诊断“高血压病；糖尿病”绝不被已有“高血压病”整条吞并
    out_dx = _dedupe_diagnoses(
        [{"block_id": "b-dx-1", "text": "高血压病", "inferred": False, "fact_ids": ["F01"]}],
        [{"fact_id": "F02", "category": "诊断", "quote": "高血压病；糖尿病"}],
    )
    assert [x["text"] for x in out_dx] == ["高血压病", "糖尿病"]
    assert out_dx[1]["fact_ids"] == ["F02"]


def test_stage2_full_chain_yellow_light_confirm_sign_export_and_tampered_consult_blocked():
    """阶段二全链路契约：忠实转述会诊/影像随访可黄灯确认并签署导出；篡改历史意见为 AI 新指令必须红灯阻断。"""
    from app.services.mdt_material.export import ExportOptions, ReviewedMaterial, build_export_view
    from app.services.mdt_material.export_types import ExportBlocked
    from app.services.mdt_material.review_blocks import block_actions, confirm_section, section_actions
    from app.services.mdt_material.validation import has_unverified_hard_issues, material_has_directive, structured_evidence

    docs = [
        {
            "document_id": "D1",
            "document_type": "consultation_record",
            "record_time": "2026-07-10 10:00:00",
            "content": "呼吸内科会诊意见：建议目前暂停明日择期手术，控制血压平稳，氧疗。",
        },
        {
            "document_id": "D2",
            "document_type": "daily_course_record",
            "record_time": "2026-07-11 09:00:00",
            "content": "胆囊结石伴急性胆囊炎，双肺支扩伴感染。",
        },
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-07-07 08:00:00"}, now=datetime(2026, 7, 12))
    sources = SourceSet(
        {"lab": "empty", "exam": "present", "drug_order": "empty"},
        labs=[],
        exams=[_exam("x1", "胸部CT", "双肺支扩伴感染，建议治疗后复查。主动脉壁钙化。", "2026-07-07T10:00:00")],
        orders=[],
        binding_key="syn",
    )
    facts = [
        {"fact_id": "F01", "document_id": "D1", "date": "2026-07-10", "category": "会诊意见", "quote": "呼吸内科会诊意见：建议目前暂停明日择期手术，控制血压平稳，氧疗。"},
        {"fact_id": "F02", "document_id": "D2", "date": "2026-07-11", "category": "诊断", "quote": "胆囊结石伴急性胆囊炎，双肺支扩伴感染。"},
    ]
    tables = direct_tables(sources)
    base_draft = {
        "title": {"block_id": "b-title-1", "text": "胆囊结石伴急性胆囊炎MDT讨论", "inferred": False, "fact_ids": ["F02"]},
        "summary": [{"block_id": "b-summary-1", "text": "胆囊结石伴急性胆囊炎，双肺支扩伴感染。", "inferred": True, "fact_ids": ["F02"]}],
        "course": [{"block_id": "b-course-1", "text": "2026-07-11 胆囊结石伴急性胆囊炎，双肺支扩伴感染。", "inferred": False, "fact_ids": ["F02"]}],
        "diagnoses": [{"block_id": "b-dx-1", "text": "胆囊结石伴急性胆囊炎", "inferred": False, "fact_ids": ["F02"]}],
        "key_findings": [{"block_id": "b-kf-1", "text": "2026-07-07 胸部CT：双肺支扩伴感染，建议治疗后复查。主动脉壁钙化。", "inferred": False, "fact_ids": ["X01"]}],
        "treatment": [],
        "prior_consults": [{"block_id": "b-pc-1", "text": "2026-07-10，呼吸内科会诊意见：建议目前暂停明日择期手术，控制血压平稳，氧疗。", "inferred": False, "fact_ids": ["F01"]}],
        "issues": [
            {
                "point_index": 1,
                "conflict": {"block_id": "b-is-1-conflict", "text": "手术时机评估", "inferred": True, "fact_ids": ["F02"]},
                "evidence": [{"block_id": "b-is-1-1", "text": "呼吸内科会诊意见：建议目前暂停明日择期手术。", "inferred": False, "fact_ids": ["F01"]}],
                "ask_departments": ["麻醉科"],
            }
        ],
        "extra_hints": [],
        "dept_focus": [],
        "data_alerts": [],
        "rule_hints": [],
        "discussion_points": [{"text": "评估手术时机", "origin": "doctor"}],
        "departments": ["麻醉科"],
        "gaps": {"qc": [], "department_checklist": []},
        "warnings": [],
        **tables,
    }
    checked = validate_draft(
        base_draft,
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={"anomalies": [], "rules": []},
        discussion_points=base_draft["discussion_points"],
    )
    # 1. 忠实转述的会诊意见与影像随访均降为黄灯 pending_review，且不含 directive_unverified
    for sec, idx in (("key_findings", 0), ("prior_consults", 0)):
        blk = checked[sec][idx]
        assert blk["review_status"] == "pending_review"
        assert "directive_unverified" not in blk["verification_issues"]
        assert "wording_unverified" in blk["verification_issues"]

    ctx = SimpleNamespace(snapshot=snap, sources=sources)
    evidence = {"facts": facts, "structured": structured_evidence(sources), "anomalies": [], "rules": []}
    inputs = {"discussion_points": base_draft["discussion_points"]}
    acts = block_actions(checked, evidence, inputs, ctx)
    assert acts["b-kf-1"]["confirmable_issues"] == ["wording_unverified"]
    assert acts["b-pc-1"]["confirmable_issues"] == ["wording_unverified"]
    sec_acts = section_actions(checked, evidence, inputs, ctx)
    assert sec_acts["3"]["can_confirm"] is True
    assert sec_acts["6"]["can_confirm"] is True

    # 2. 按节确认后变为 approved，且签署前硬校验与导出视图全部放行
    updated = checked
    for sid in ("1", "2", "3", "4", "6", "7:issue:1"):
        info = section_actions(updated, evidence, inputs, ctx)[sid]
        if info["can_confirm"]:
            updated, _ = confirm_section(
                updated,
                evidence,
                inputs,
                ctx,
                section_id=sid,
                expected_block_ids=info["pending_block_ids"],
                actor_id="doc-1",
                revision=2,
            )
    assert updated["prior_consults"][0]["review_status"] == "approved"
    assert updated["key_findings"][0]["review_status"] == "approved"
    assert material_has_directive(updated) is False
    assert has_unverified_hard_issues(updated, evidence=evidence, snapshot=snap, sources=sources, discussion_points=inputs["discussion_points"]) is False
    view = build_export_view(
        ReviewedMaterial(
            content=updated,
            version=1,
            revision=2,
            scene="internal",
            mode="replay",
            cutoff=snap.cutoff_time,
            admission_time=snap.admission_time,
            declaration="已审核",
            exporter="doc-1",
            department="外二科",
            exported_at=datetime(2026, 7, 12, 10, 0),
        ),
        ExportOptions("text", 2),
    )
    assert any("建议目前暂停明日择期手术" in line for sec in view.sections for line in sec.paragraphs)

    # 3. Codex 反例 #6：篡改历史会诊为 AI 新指令（原文仅“暂停手术”，正文改成“立即停用全部抗凝药并延后手术两周”）必须红灯拦截
    tampered = {
        **base_draft,
        "prior_consults": [
            {
                "block_id": "b-pc-1",
                "text": "2026-07-10，呼吸内科会诊意见：建议立即停用全部抗凝药并延后手术两周。",
                "inferred": False,
                "fact_ids": ["F01"],
            }
        ],
    }
    tampered_checked = validate_draft(
        tampered,
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={"anomalies": [], "rules": []},
        discussion_points=base_draft["discussion_points"],
    )
    assert tampered_checked["prior_consults"][0]["review_status"] == "hard_conflict"
    assert "directive_unverified" in tampered_checked["prior_consults"][0]["verification_issues"]
    assert block_actions(tampered_checked, evidence, inputs, ctx)["b-pc-1"]["confirmable_issues"] == []
    assert material_has_directive(tampered_checked) is True
    assert has_unverified_hard_issues(tampered_checked, evidence=evidence, snapshot=snap, sources=sources, discussion_points=inputs["discussion_points"]) is True
    with pytest.raises(ExportBlocked):
        build_export_view(
            ReviewedMaterial(
                content=tampered_checked,
                version=1,
                revision=2,
                scene="internal",
                mode="replay",
                cutoff=snap.cutoff_time,
                admission_time=snap.admission_time,
                declaration="已审核",
                exporter="doc-1",
                department="外二科",
                exported_at=datetime(2026, 7, 12, 10, 0),
            ),
            ExportOptions("text", 2),
        )


def test_stage2_strict_relink_exam_old_film_date_multiref_negation_and_repair_pool():
    """阶段二：严格归属回查（禁区间与异值冲突）、旧片日期支撑、多引文否定共存及 repair 候选池补全。"""
    from app.services.mdt_material.validation import relink_missing_refs

    docs = [
        {
            "document_id": "D1",
            "document_type": "admission_record",
            "record_time": "2026-07-15 09:00:00",
            "content": "70岁女性，既往无高血压病史，入院血压153/71mmHg。",
        },
        {
            "document_id": "D2",
            "document_type": "daily_course_record",
            "record_time": "2026-07-16 09:00:00",
            "content": "高血压？（待动态血压评估）。",
        },
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-07-15 08:00:00"}, now=datetime(2026, 7, 20))
    sources = SourceSet(
        {"lab": "present", "exam": "present", "drug_order": "empty"},
        labs=[
            _lab("s1", "氧饱和度", "96", "%", "2026-07-15T08:00:00", abn="N", ref="95-100"),
            _lab("s2", "氧饱和度", "88", "%", "2026-07-15T10:00:00", abn="L", ref="95-100"),
            _lab("s3", "氧饱和度", "100", "%", "2026-07-15T14:00:00", abn="N", ref="95-100"),
        ],
        exams=[
            _exam("x1", "胸部CT", "双肺支扩伴感染，与2026-07-11旧片相比病灶略吸收减少。", "2026-07-16T10:00:00"),
        ],
        orders=[],
        binding_key="syn",
    )
    facts = [
        {"fact_id": "F01", "document_id": "D1", "date": "2026-07-15", "category": "基本情况", "quote": "70岁女性，既往无高血压病史，入院血压153/71mmHg。"},
        {"fact_id": "F02", "document_id": "D2", "date": "2026-07-16", "category": "诊断", "quote": "高血压？（待动态血压评估）。"},
    ]
    draft = {
        "title": {"block_id": "b-title-1", "text": "病例讨论", "inferred": False, "fact_ids": ["F02"]},
        "summary": [
            # 1. 漏挂 F01 的患者年龄与具名血压 -> 严格归属回查补挂 F01
            {"block_id": "b-summary-1", "text": "70岁女性，入院血压153/71mmHg，高血压？", "inferred": True, "fact_ids": ["F02"]},
            # 2. Codex 区间反例：96%～100% 漏掉 88% 绝不允许靠全库存在端点自动补挂
            {"block_id": "b-summary-2", "text": "患者今日氧饱和度维持在96%～100%。", "inferred": True, "fact_ids": ["F02"]},
        ],
        "course": [
            # 3. 影像报告自带旧片对比日期 2026-07-11
            {"block_id": "b-course-1", "text": "2026-07-16 胸部CT示双肺支扩伴感染，与2026-07-11旧片相比病灶略吸收减少。", "inferred": False, "fact_ids": ["X01"]},
        ],
        "diagnoses": [
            # 4. 多引文否定共存（F01 支撑既往无高血压病史，F02 支撑高血压？）
            {"block_id": "b-dx-1", "text": "高血压？（既往无高血压病史，待动态血压评估）", "inferred": True, "fact_ids": ["F01", "F02"]},
        ],
        "key_findings": [],
        "treatment": [],
        "prior_consults": [],
        "issues": [
            {
                "point_index": 1,
                "conflict": {"block_id": "b-is-1-conflict", "text": "高血压诊断评估", "inferred": True, "fact_ids": ["F02"]},
                "evidence": [{"block_id": "b-is-1-1", "text": "高血压？（待动态血压评估）", "inferred": False, "fact_ids": ["F02"]}],
                "ask_departments": [],
            }
        ],
        "extra_hints": [],
        "dept_focus": [],
        "data_alerts": [],
        "rule_hints": [],
    }
    added = relink_missing_refs(
        draft,
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={"anomalies": [], "rules": []},
    )
    assert added >= 1
    assert "F01" in draft["summary"][0]["fact_ids"]
    # 区间概括绝不自动补挂
    assert draft["summary"][1]["fact_ids"] == ["F02"]

    checked = validate_draft(
        draft,
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={"anomalies": [], "rules": []},
    )
    assert checked["summary"][0]["review_status"] == "pending_review"
    assert checked["summary"][1]["review_status"] == "hard_conflict"
    assert checked["course"][0]["review_status"] != "hard_conflict"
    assert checked["diagnoses"][0]["review_status"] == "pending_review"

    # 5. repair 候选池补全：待修句块缺少 F01 时，_repair_evidence_pool 须补入 F01 消除盲修
    pool = pipeline._repair_evidence_pool(
        [{"block_id": "b-summary-1", "text": "入院血压153/71mmHg", "fact_ids": ["F02"]}],
        visible=facts,
        questions=[],
        tables=direct_tables(sources),
    )
    assert any(r["fact_id"] == "F01" for r in pool)


def test_expanded_card_direct_output_for_dept_focus_evidence_and_diagnoses(monkeypatch):
    """扩展卡片直出：dept_focus / issues.evidence / diagnoses 支持 card_id，且跨清单错选卡片必须严格拒收。"""
    from app.services.mdt_material.draft import add_focus
    from app.services.mdt_material.structured_projection import build_diagnosis_cards

    # 1. DX 诊断卡拆分复合诊断（含连续两位数序号 10.xx11.yy）不劈断数字、不吞并且过滤碎词
    dx_cards, dx_map = build_diagnosis_cards(
        [
            {"fact_id": "F01", "category": "诊断", "quote": "高血压病；糖尿病"},
            {"fact_id": "F02", "category": "诊断", "quote": "遂以"},
            {"fact_id": "F03", "category": "诊断", "quote": "10.高乳酸血症11.高脂血症12.轻度贫血"},
        ]
    )
    assert [c["text"] for c in dx_cards] == ["高血压病", "糖尿病", "高乳酸血症", "高脂血症", "轻度贫血"]
    assert dx_map["DX02"]["fact_ids"] == ["F01"]
    assert dx_map["DX03"]["fact_ids"] == ["F03"]

    # 2. dept_focus 跨清单错选 card_id 必须被 allowed_refs 严格拦截
    draft_stub = {"dept_focus": [{"dept": "呼吸内科", "items": []}]}
    card_map = {
        "LT01": {"card_id": "LT01", "text": "2026-08-15 白细胞计数 19.68×10^9/L", "fact_ids": ["L01"]},
        "XT01": {"card_id": "XT01", "text": "2026-08-15 胸部CT：双肺支扩伴感染。", "fact_ids": ["X01"]},
    }
    add_focus(
        draft_stub,
        {
            "dept_focus": [
                {
                    "dept": "呼吸内科",
                    "items": [
                        {"check": "胸部影像", "card_id": "LT01"},  # 错选检验卡给影像项 -> 必须拒收
                        {"check": "胸部影像", "card_id": "XT01"},  # 合法影像卡 -> 接受
                    ],
                }
            ]
        },
        {"呼吸内科": ["胸部影像"]},
        focus_matches={("呼吸内科", "胸部影像"): ["X01"]},
        card_map=card_map,
    )
    assert len(draft_stub["dept_focus"][0]["items"]) == 1
    assert draft_stub["dept_focus"][0]["items"][0]["fact_ids"] == ["X01"]

    # 3. 端到端管线：diagnoses / key_findings / issues.evidence / dept_focus 全链路选卡直出零硬冲突
    docs = [
        {
            "document_id": "D1",
            "document_type": "daily_course_record",
            "record_time": "2026-08-15 09:00:00",
            "content": "社区获得性肺炎。感染指标监测。",
        }
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-08-14 08:00:00"}, now=datetime(2026, 8, 16))
    sources = SourceSet(
        {"lab": "present", "exam": "present", "drug_order": "empty"},
        labs=[_lab("w1", "白细胞计数", "19.68", "×10^9/L", "2026-08-15T08:00:00", abn="H", ref="3.5-9.5")],
        exams=[_exam("x1", "胸部CT", "双肺炎症吸收。", "2026-08-15T10:00:00")],
        orders=[],
        binding_key="syn",
    )
    facts = [
        {"fact_id": "F001", "document_id": "D1", "date": "2026-08-15", "category": "诊断", "quote": "社区获得性肺炎"},
        {"fact_id": "F002", "document_id": "D1", "date": "2026-08-15", "category": "病程", "quote": "感染指标监测"},
    ]

    async def fake_gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        if stage == "draft":
            assert "diagnosis_cards" in payload
            assert "checklist_cards" in payload
            return {
                "title": {"text": "社区获得性肺炎MDT讨论", "fact_ids": ["F001"]},
                "summary": [{"text": "社区获得性肺炎感染指标升高，评估抗感染方案。", "fact_ids": ["F001", "F002"], "inferred": True}],
                "course": [{"text": "感染指标监测", "fact_ids": ["F002"]}],
                "diagnoses": [{"card_id": "DX01"}],
                "key_findings": [{"card_id": "LT01"}, {"card_id": "XT01"}],
                "issues": [
                    {
                        "point_index": 1,
                        "conflict": {"text": "抗感染疗程评估", "fact_ids": ["F001"]},
                        "evidence": [{"card_id": "LT01"}, {"card_id": "XT01"}],
                        "ask_departments": ["呼吸内科"],
                    }
                ],
                "dept_focus": [
                    {
                        "dept": "呼吸内科",
                        "items": [{"check": "胸部影像", "card_id": "XT01"}],
                    }
                ],
            }
        raise AssertionError(f"Unexpected stage: {stage}")

    monkeypatch.setattr(pipeline, "call_json", fake_gateway)
    out = asyncio.run(
        pipeline.generate_draft(
            snapshot=snap,
            sources=sources,
            prepared=SimpleNamespace(warnings=[], gaps=SimpleNamespace(qc=[], department_checklist=[])),
            inputs={
                "discussion_points": [{"text": "评估抗感染方案", "origin": "doctor"}],
                "departments": ["呼吸内科"],
                "length": "standard",
                "scene": "internal",
            },
            facts=facts,
            nominations={"rules": [], "anomalies": []},
            identity=object(),
            client=object(),
        )
    )
    content = out["content_json"]
    assert content["diagnoses"][0]["text"] == "社区获得性肺炎"
    assert all(ev["provenance"] == "structured" and ev["review_status"] == "data_consistent" for ev in content["issues"][0]["evidence"])
    assert content["dept_focus"][0]["items"][0]["provenance"] == "structured"
    assert content["dept_focus"][0]["items"][0]["review_status"] == "data_consistent"
    assert out["stats_json"]["review_status_counts"].get("hard_conflict", 0) == 0


def test_same_timestamp_multi_value_lab_card_projection_matches_by_fact_id():
    """同时间戳多条同指标检验（如细菌涂片阴性杆菌3+与阳性球菌1+）生成与校验排序键严格一致，不因 value 字典序反转而误报硬冲突。"""
    sources = SourceSet(
        {"lab": "present", "exam": "empty", "drug_order": "empty"},
        labs=[
            _lab("sm1", "涂片细菌结果", "革兰阴性杆菌3+", "", "2026-08-07T11:35:50+08:00"),
            _lab("sm2", "涂片细菌结果", "革兰阳性球菌1+", "", "2026-08-07T11:35:50+08:00"),
        ],
        exams=[],
        orders=[],
        binding_key="syn",
    )
    tables = direct_tables(sources)
    cards = build_lab_trend_cards(tables["labs"])
    assert len(cards) == 1
    card = cards[0]
    assert card["fact_ids"] == ["L01", "L02"]
    assert "革兰阴性杆菌3+" in card["text"] and "革兰阳性球菌1+" in card["text"]
    assert card["text"].index("革兰阴性杆菌3+") < card["text"].index("革兰阳性球菌1+")

    snap = build_snapshot([], {"admission_datetime": "2026-08-06 08:00:00"}, now=datetime(2026, 8, 10))
    checked = validate_draft(
        {
            "key_findings": [
                {"block_id": "b-kf-1", "text": card["text"], "inferred": False, "fact_ids": card["fact_ids"]},
                {
                    "block_id": "b-kf-tampered",
                    "text": card["text"].replace("3+", "4+"),
                    "inferred": False,
                    "fact_ids": card["fact_ids"],
                },
            ]
        },
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"anomalies": [], "rules": []},
    )
    assert checked["key_findings"][0]["provenance"] == "structured"
    assert checked["key_findings"][0]["review_status"] == "data_consistent"
    assert checked["key_findings"][0]["verification_issues"] == []
    # 篡改半定量分级仍必须红灯拦截
    assert checked["key_findings"][1]["review_status"] == "hard_conflict"
    assert "number_unverified" in checked["key_findings"][1]["verification_issues"]
