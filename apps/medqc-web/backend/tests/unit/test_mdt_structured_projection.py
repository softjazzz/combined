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
    # 自动 repair 及其专属候选池已从主链移除
    assert not hasattr(pipeline, "_repair_evidence_pool")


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


def test_card_id_expansion_in_fact_ids_and_unknown_card_rejected(monkeypatch):
    """MDT-SIMPLIFY-01 回归：conflict/rule_hints/extra_hints/dept_focus 在 fact_ids 中引用有效 LT/XT/PC/DX 卡时确定性展开到底层 fact_ids；未知/越界卡严格拒绝为 evidence_stale。"""
    docs = [
        {
            "document_id": "D1",
            "document_type": "daily_course_record",
            "record_time": "2026-08-18 09:00:00",
            "content": "右肺上叶结节术后。术后血象波动。",
        }
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-08-06 08:00:00"}, now=datetime(2026, 8, 19))
    sources = SourceSet(
        {"lab": "present", "exam": "empty", "drug_order": "empty"},
        labs=[
            _lab("h1", "血红蛋白", "128", "g/L", "2026-08-06T09:00:00", ref="115-150"),
            _lab("h2", "血红蛋白", "104", "g/L", "2026-08-18T09:00:00", abn="L", ref="115-150"),
            _lab("w1", "白细胞计数", "19.68", "*10^9/L", "2026-08-15T09:00:00", abn="H", ref="4-10"),
        ],
        exams=[],
        orders=[],
        binding_key="syn",
    )
    facts = [
        {"fact_id": "F001", "document_id": "D1", "date": "2026-08-18", "category": "诊断", "quote": "右肺上叶结节术后"},
        {"fact_id": "F002", "document_id": "D1", "date": "2026-08-18", "category": "病情变化", "quote": "术后血象波动"},
    ]
    seen_stages: list[str] = []

    async def fake_gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        seen_stages.append(stage)
        if stage == "draft":
            kf_cards = payload["key_finding_cards"]
            hb_cid = next(c["card_id"] for c in kf_cards if "血红蛋白" in c["text"])
            wbc_cid = next(c["card_id"] for c in kf_cards if "白细胞" in c["text"])
            return {
                "title": {"text": "右肺上叶结节术后讨论", "fact_ids": ["DX01"]},
                "summary": [{"text": "右肺上叶结节术后，术后血象波动", "fact_ids": ["F001", "F002"], "inferred": True}],
                "course": [{"text": "术后血象波动", "fact_ids": ["F002"]}],
                "diagnoses": [{"card_id": "DX01"}],
                "key_findings": [{"card_id": hb_cid}, {"card_id": wbc_cid}],
                "issues": [
                    {
                        "point_index": 1,
                        "conflict": {"text": "术后血象波动需核对白细胞变化", "fact_ids": ["F002", wbc_cid]},
                        "evidence": [{"card_id": wbc_cid}],
                        "ask_departments": ["感染科"],
                    }
                ],
                "extra_hints": [
                    {"text": "血红蛋白呈下降趋势", "reason": "需关注贫血变化", "fact_ids": [hb_cid]},
                    {"text": "引用不存在卡片应被拒收", "reason": "测试越界卡片", "fact_ids": ["LT99"]},
                ],
                "rule_hints": [
                    {
                        "rule": "R01",
                        "applicable": True,
                        "text": "血红蛋白下降需核对",
                        "reason": "结合检验趋势复核",
                        "fact_ids": [hb_cid],
                    }
                ],
                "dept_focus": [
                    {
                        "dept": "感染科",
                        "items": [{"check": "感染指标", "text": "白细胞计数明显升高", "fact_ids": [wbc_cid]}],
                    }
                ],
            }
        raise AssertionError(f"Unexpected stage: {stage}")

    monkeypatch.setattr(pipeline, "call_json", fake_gateway)
    monkeypatch.setenv("MEDQC_MDT_CRITIC_MODE", "assist")
    out = asyncio.run(
        pipeline.generate_draft(
            snapshot=snap,
            sources=sources,
            prepared=SimpleNamespace(warnings=[], gaps=SimpleNamespace(qc=[], department_checklist=[])),
            inputs={
                "discussion_points": [{"text": "评估术后感染", "origin": "doctor"}],
                "departments": ["感染科"],
                "length": "standard",
                "scene": "internal",
            },
            facts=facts,
            nominations={"rules": [{"rule_id": "R01", "document_ids": ["D1"]}], "anomalies": []},
            identity=object(),
            client=object(),
        )
    )
    assert seen_stages == ["draft"]
    assert "repair" not in seen_stages and "critic" not in seen_stages
    content = out["content_json"]
    # 1. 有效 LT/DX 卡在 fact_ids 中展开为原始 F/L 编号，绝不留临时卡号也不报 evidence_stale
    assert content["title"]["fact_ids"] == ["F001"]
    assert content["title"]["review_status"] != "evidence_stale"
    assert "L03" in content["issues"][0]["conflict"]["fact_ids"]
    assert content["issues"][0]["conflict"]["review_status"] != "evidence_stale"
    assert content["rule_hints"][0]["fact_ids"] == ["L01", "L02"]
    assert content["rule_hints"][0]["review_status"] != "evidence_stale"
    assert content["extra_hints"][0]["fact_ids"] == ["L01", "L02"]
    assert content["extra_hints"][0]["review_status"] != "evidence_stale"
    # 2. 不存在的 LT99 严禁展开或模糊补挂，必须保持 evidence_stale
    assert content["extra_hints"][1]["fact_ids"] == ["LT99"]
    assert content["extra_hints"][1]["review_status"] == "evidence_stale"


def test_title_empty_fact_ids_deterministic_dx_binding_and_unmatched_rejected():
    """MDT-SIMPLIFY-01 回归：标题缺 fact_ids 时仅按已装配诊断的精确完整诊断名关联；无法精确匹配时仍标 evidence_stale。"""
    from app.services.mdt_material.draft import assemble

    docs = [
        {
            "document_id": "D1",
            "document_type": "admission_record",
            "record_time": "2026-07-07 09:00:00",
            "content": "急性胆囊炎；支气管扩张伴感染。",
        }
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-07-07 08:00:00"}, now=datetime(2026, 7, 10))
    sources = SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, labs=[], exams=[], orders=[], binding_key="syn")
    facts = [
        {"fact_id": "F001", "document_id": "D1", "date": "2026-07-07", "category": "诊断", "quote": "急性胆囊炎"},
        {"fact_id": "F002", "document_id": "D1", "date": "2026-07-07", "category": "诊断", "quote": "支气管扩张伴感染"},
    ]
    base_raw = {
        "summary": [{"text": "急性胆囊炎", "fact_ids": ["F001"]}],
        "course": [{"text": "急性胆囊炎", "fact_ids": ["F001"]}],
        "diagnoses": [
            {"text": "急性胆囊炎", "fact_ids": ["F001"]},
            {"text": "支气管扩张伴感染", "fact_ids": ["F002"]},
        ],
        "issues": [{"point_index": 1, "conflict": {"text": "手术时机评估", "fact_ids": ["F001"]}, "evidence": [{"text": "急性胆囊炎", "fact_ids": ["F001"]}], "ask_departments": []}],
    }
    inputs = {"discussion_points": [{"text": "评估手术时机", "origin": "doctor"}], "departments": [], "length": "standard"}

    # 1. 标题包含完整诊断名但模型漏传 fact_ids → 确定性绑定 ['F001', 'F002']
    d_matched = assemble({**base_raw, "title": {"text": "急性胆囊炎合并支气管扩张伴感染的手术时机评估", "fact_ids": []}}, inputs, {"rules": [], "anomalies": []}, {}, facts)
    assert d_matched["title"]["fact_ids"] == ["F001", "F002"]
    v_matched = validate_draft(d_matched, snapshot=snap, sources=sources, facts=facts, nominations={"rules": [], "anomalies": []})
    assert v_matched["title"]["review_status"] != "evidence_stale"

    # 2. 标题不含任何已装配完整诊断名且缺 fact_ids → 不模糊猜测，仍严格报 evidence_stale
    d_unmatched = assemble({**base_raw, "title": {"text": "围术期多学科综合讨论", "fact_ids": []}}, inputs, {"rules": [], "anomalies": []}, {}, facts)
    assert d_unmatched["title"]["fact_ids"] == []
    v_unmatched = validate_draft(d_unmatched, snapshot=snap, sources=sources, facts=facts, nominations={"rules": [], "anomalies": []})
    assert v_unmatched["title"]["review_status"] == "evidence_stale"


def test_consultation_department_attribution_isolated_and_pc_card_in_evidence():
    """MDT-SIMPLIFY-01 回归：会诊科室严格取自该篇会诊自身，不受正文中“遵他科会诊意见”干扰，无抬头时保持未知不从邻篇猜测。"""
    from app.services.mdt_material.structured_projection import (
        build_prior_consult_cards,
        extract_consultation_department,
    )

    doc_resp = {
        "document_id": "C1",
        "document_type": "consultation_record",
        "record_time": "2026-07-10 17:15:00",
        "title": "故请呼吸内科会诊。呼吸与危重症医学科甲某副主任医师会诊查房",
        "content": "故请呼吸内科会诊。呼吸与危重症医学科甲某副主任医师会诊查房：建议完善肺功能，7-14天复查胸部CT。",
    }
    doc_anes = {
        "document_id": "C2",
        "document_type": "consultation_record",
        "record_time": "2026-07-10 17:24:00",
        "title": "故请麻醉科会诊。麻醉科乙某主任医师会诊查房",
        "content": "故请麻醉科会诊。麻醉科乙某主任医师会诊查房：建议目前暂停明日择期手术,氧疗,遵呼吸内科会诊意见治疗后复查胸片。",
    }
    doc_unknown = {
        "document_id": "C3",
        "document_type": "consultation_record",
        "record_time": "2026-07-11 09:00:00",
        "title": "会诊记录",
        "content": "会诊意见：目前暂继续观察。",
    }
    doc_invite_prefix = {
        "document_id": "C4",
        "document_type": "consultation_record",
        "record_time": "2026-08-06 10:00:00",
        "title": "请呼吸与危重症医学科会诊",
        "content": "请呼吸与危重症医学科甲某副主任医师会诊查房：可继续抗感染治疗。",
    }
    assert extract_consultation_department(doc_resp) == "呼吸与危重症医学科"
    assert extract_consultation_department(doc_anes) == "麻醉科"
    assert extract_consultation_department(doc_unknown) == ""
    assert extract_consultation_department(doc_invite_prefix) == "呼吸与危重症医学科"

    doc_depts = {d["document_id"]: extract_consultation_department(d) for d in (doc_resp, doc_anes, doc_unknown)}
    facts = [
        {"fact_id": "F01", "document_id": "C1", "date": "2026-07-10", "category": "会诊意见", "quote": "建议完善肺功能，7-14天复查胸部CT"},
        {"fact_id": "F02", "document_id": "C2", "date": "2026-07-10", "category": "会诊意见", "quote": "建议目前暂停明日择期手术,氧疗,遵呼吸内科会诊意见治疗后复查胸片"},
        {"fact_id": "F03", "document_id": "C3", "date": "2026-07-11", "category": "会诊意见", "quote": "目前暂继续观察"},
    ]
    pc_cards, _ = build_prior_consult_cards(facts, doc_depts=doc_depts)
    assert len(pc_cards) == 3
    c_anes = next(c for c in pc_cards if "F02" in c["fact_ids"])
    c_resp = next(c for c in pc_cards if "F01" in c["fact_ids"])
    c_unk = next(c for c in pc_cards if "F03" in c["fact_ids"])
    assert c_anes["text"].startswith("2026-07-10 麻醉科会诊意见：")
    assert c_resp["text"].startswith("2026-07-10 呼吸与危重症医学科会诊意见：")
    assert c_unk["text"].startswith("2026-07-11 会诊意见：") and "麻醉科" not in c_unk["text"] and "呼吸" not in c_unk["text"]

    # 麻醉科会诊直出卡用于 issues.evidence 时，因带明确“麻醉科会诊意见：”归属前缀且逐字匹配，按 pending_review 放行而非误判硬冲突。
    snap = build_snapshot([doc_resp, doc_anes, doc_unknown], {"admission_datetime": "2026-07-07 08:00:00"}, now=datetime(2026, 7, 12))
    sources = SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, labs=[], exams=[], orders=[], binding_key="syn")
    checked = validate_draft(
        {
            "prior_consults": [{"block_id": "b-pc-1", "text": c_anes["text"], "inferred": False, "fact_ids": c_anes["fact_ids"]}],
            "issues": [
                {
                    "point_index": 1,
                    "conflict": {"block_id": "b-is-1-conflict", "text": "手术时机待讨论", "inferred": True, "fact_ids": ["F02"]},
                    "evidence": [{"block_id": "b-is-1-1", "text": c_anes["text"], "inferred": False, "fact_ids": c_anes["fact_ids"]}],
                    "ask_departments": [],
                }
            ],
        },
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={"anomalies": [], "rules": []},
    )
    assert checked["prior_consults"][0]["review_status"] == "pending_review"
    assert checked["issues"][0]["evidence"][0]["review_status"] == "pending_review"
    assert "directive_unverified" not in checked["issues"][0]["evidence"][0]["verification_issues"]


def test_retrospective_note_date_separated_from_event_date():
    """MDT-SIMPLIFY-01 回归：补录/查房回顾文书中的点分日期（2026.7.15）与带入院时刻的相对小时均取真实事件日，无时刻时绝不猜测。"""
    from datetime import date as dt_date
    from app.services.mdt_material.extraction import _resolve_fact_date

    content = (
        "1.患者为70岁女性，起病急；"
        "2.患者于入院前4+小时无明显诱因出现吐词不清伴口角歪斜，"
        "急诊接入排除静脉溶栓禁忌后，于2026.7.15 09:39予以阿替普酶45mg行静脉溶栓，以脑梗死收入我科。"
    )
    q_adm = "入院前4+小时无明显诱因出现吐词不清伴口角歪斜"
    q_tpa = "予以阿替普酶45mg行静脉溶栓"
    # 有明确入院时刻 09:42 时，入院前4+小时（04:42~05:42）不跨午夜，确定为 2026-07-15；无时刻时返回空串不猜测。
    d_adm = _resolve_fact_date(dt_date(2026, 7, 17), content, content.index(q_adm), q_adm, "病史", datetime(2026, 7, 15, 9, 42))
    d_adm_no_clock = _resolve_fact_date(dt_date(2026, 7, 17), content, content.index(q_adm), q_adm, "病史", dt_date(2026, 7, 15))
    d_tpa = _resolve_fact_date(dt_date(2026, 7, 17), content, content.index(q_tpa), q_tpa, "治疗用药", datetime(2026, 7, 15, 9, 42))
    assert d_adm == "2026-07-15"
    assert d_adm_no_clock == ""
    assert d_tpa == "2026-07-15"

    # 核验层同步验证：写真实发生日 2026-07-15 通过，错移成回顾落款日 2026-07-17 必须拦截！
    docs = [
        {
            "document_id": "D_RETRO",
            "document_type": "first_course_record",
            "record_time": "2026-07-17 15:55:00",
            "content": content,
        }
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-07-15 09:42:00"}, now=datetime(2026, 7, 20))
    sources = SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, labs=[], exams=[], orders=[], binding_key="syn")
    facts = [
        {"fact_id": "F01", "document_id": "D_RETRO", "date": "2026-07-15", "record_date": "2026-07-17", "category": "病史", "quote": q_adm},
        {"fact_id": "F02", "document_id": "D_RETRO", "date": "2026-07-15", "record_date": "2026-07-17", "category": "治疗用药", "quote": q_tpa},
    ]
    checked = validate_draft(
        {
            "course": [
                {"block_id": "b-course-ok", "text": "2026-07-15 入院前4+小时无明显诱因出现吐词不清伴口角歪斜", "inferred": False, "fact_ids": ["F01"]},
                {"block_id": "b-course-shifted", "text": "2026-07-17 入院前4+小时无明显诱因出现吐词不清伴口角歪斜", "inferred": False, "fact_ids": ["F01"]},
                {"block_id": "b-course-tpa-ok", "text": "2026-07-15 予以阿替普酶45mg行静脉溶栓", "inferred": False, "fact_ids": ["F02"]},
            ]
        },
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={"anomalies": [], "rules": []},
    )
    assert checked["course"][0]["review_status"] != "hard_conflict"
    assert checked["course"][1]["review_status"] == "hard_conflict"
    assert "number_unverified" in checked["course"][1]["verification_issues"]
    assert checked["course"][2]["review_status"] != "hard_conflict"


def test_p1_1_consultation_department_counterexamples_and_conflicts():
    """MDT-SIMPLIFY-01-R2 P1-1：严禁将拟请/转述/申请科室误判为实际会诊科室；结构化与抬头冲突时保留未知。"""
    from app.services.mdt_material.structured_projection import (
        build_prior_consult_cards,
        extract_consultation_department,
    )
    # 反例一：正文中“拟请呼吸内科会诊”不得被当成当前出具意见的科室
    c1 = {
        "document_id": "C1",
        "document_type": "consultation_record",
        "title": "会诊记录",
        "content": "会诊意见：建议暂停手术，拟请呼吸内科会诊。",
    }
    # 反例二：正文中“遵呼吸内科会诊意见”不得提取出“遵呼吸内科”
    c2 = {
        "document_id": "C2",
        "document_type": "consultation_record",
        "title": "会诊记录",
        "content": "会诊意见：建议氧疗，遵呼吸内科会诊意见治疗后复查。",
    }
    # 反例三：标题为“请呼吸内科会诊”，正文实际为“麻醉科会诊记录：建议评估。”
    c3 = {
        "document_id": "C3",
        "document_type": "consultation_record",
        "title": "请呼吸内科会诊",
        "content": "麻醉科会诊记录：建议评估。",
    }
    # 冲突反例：结构化字段与文书实际抬头明确矛盾，绝不静默选其一
    c4_conflict = {
        "document_id": "C4",
        "document_type": "consultation_record",
        "consult_dept": "心血管内科",
        "title": "会诊记录",
        "content": "麻醉科会诊记录：建议暂停择期手术。",
    }
    # 文末签署归属与申请科室隔离
    c5_sig = {
        "document_id": "C5",
        "document_type": "consultation_record",
        "title": "会诊记录",
        "content": "申请科室：胸外科\n会诊意见：暂继续抗感染。\n会诊医师：甲某 神经内科",
    }
    # 多抬头冲突返回未知
    c6_multi = {
        "document_id": "C6",
        "document_type": "consultation_record",
        "title": "呼吸内科会诊记录",
        "content": "麻醉科会诊记录：建议暂缓手术。",
    }
    assert extract_consultation_department(c1) == ""
    assert extract_consultation_department(c2) == ""
    assert extract_consultation_department(c3) == "麻醉科"
    assert extract_consultation_department(c4_conflict) == ""
    assert extract_consultation_department(c5_sig) == "神经内科"
    assert extract_consultation_department(c6_multi) == ""

    doc_depts = {d["document_id"]: extract_consultation_department(d) for d in (c1, c2, c3, c4_conflict, c5_sig)}
    facts = [
        {"fact_id": "F01", "document_id": "C1", "date": "2026-07-10", "category": "会诊意见", "quote": "建议暂停手术，拟请呼吸内科会诊"},
        {"fact_id": "F02", "document_id": "C2", "date": "2026-07-10", "category": "会诊意见", "quote": "建议氧疗，遵呼吸内科会诊意见治疗后复查"},
        {"fact_id": "F03", "document_id": "C3", "date": "2026-07-10", "category": "会诊意见", "quote": "建议评估"},
        {"fact_id": "F04", "document_id": "C4", "date": "2026-07-10", "category": "会诊意见", "quote": "建议暂停择期手术"},
        {"fact_id": "F05", "document_id": "C5", "date": "2026-07-10", "category": "会诊意见", "quote": "暂继续抗感染"},
    ]
    cards, _ = build_prior_consult_cards(facts, doc_depts=doc_depts)
    by_fid = {c["fact_ids"][0]: c["text"] for c in cards}
    assert by_fid["F01"].startswith("2026-07-10 会诊意见：")
    assert by_fid["F02"].startswith("2026-07-10 会诊意见：") and "遵呼吸内科会诊" not in by_fid["F02"].split("：")[0]
    assert by_fid["F03"].startswith("2026-07-10 麻醉科会诊意见：")
    assert by_fid["F04"].startswith("2026-07-10 会诊意见：")
    assert by_fid["F05"].startswith("2026-07-10 神经内科会诊意见：")


def test_p1_2_event_date_resolution_full_matrix_and_validation():
    """MDT-SIMPLIFY-01-R2 P1-2：全面区分事件发生日、文书记录日与相对时间，严禁“入院前”等同“入院当天”。"""
    from datetime import date as dt_date
    from app.services.mdt_material.extraction import _resolve_fact_date, _resolve_fact_time_info

    adm_dt = datetime(2026, 7, 15, 9, 42)
    doc_dt = dt_date(2026, 7, 17)

    # 1. 入院前若干天
    assert _resolve_fact_date(doc_dt, "患者入院前3天已停用该药。", 2, "入院前3天已停用该药", "治疗用药", adm_dt) == "2026-07-12"
    assert _resolve_fact_date(doc_dt, "患者入院前2天开始服药。", 2, "入院前2天开始服药", "治疗用药", adm_dt) == "2026-07-13"
    # 2. 入院前数小时（精确跨日、精确同日、模糊跨午夜歧义）
    assert _resolve_fact_date(doc_dt, "入院前4小时出现胸痛", 0, "入院前4小时出现胸痛", "病史", datetime(2026, 7, 15, 2, 0)) == "2026-07-14"
    assert _resolve_fact_date(doc_dt, "入院前4+小时出现吐词不清", 0, "入院前4+小时出现吐词不清", "病史", adm_dt) == "2026-07-15"
    amb_cross = _resolve_fact_time_info(doc_dt, "入院前4+小时出现胸痛", 0, "入院前4+小时出现胸痛", "病史", datetime(2026, 7, 15, 4, 30))
    assert amb_cross["date"] == "" and amb_cross["record_date"] == "2026-07-17" and amb_cross["relative_time"] == "入院前4+小时"
    # 3 & 4. 入院时 / 入院当天
    assert _resolve_fact_date(doc_dt, "入院时血压150/90mmHg", 0, "入院时血压150/90mmHg", "症状体征", adm_dt) == "2026-07-15"
    assert _resolve_fact_date(doc_dt, "入院当天开始服药", 0, "入院当天开始服药", "治疗用药", adm_dt) == "2026-07-15"
    # 5. 入院后若干天 / 入院第N天
    assert _resolve_fact_date(doc_dt, "入院后2天复查CT", 0, "入院后2天复查CT", "检查", adm_dt) == "2026-07-17"
    assert _resolve_fact_date(doc_dt, "入院第2天复查血象", 0, "入院第2天复查血象", "检验", adm_dt) == "2026-07-16"
    # 6. 模糊相对时间（不得伪造入院日或落款日）
    vague = _resolve_fact_time_info(doc_dt, "入院前数天已停用该药", 0, "入院前数天已停用该药", "治疗用药", adm_dt)
    assert vague["date"] == "" and vague["record_date"] == "2026-07-17" and "入院前数天" in vague["relative_time"]
    # 7 & 8. 同一文书多个事件日期
    multi_doc = "2026-07-15 急诊CT未见出血。2026-07-16 头颅MRI示脑梗死。今日加用双抗。"
    assert _resolve_fact_date(doc_dt, multi_doc, 0, "2026-07-15 急诊CT未见出血", "检查", adm_dt) == "2026-07-15"
    assert _resolve_fact_date(doc_dt, multi_doc, multi_doc.index("2026-07-16"), "2026-07-16 头颅MRI示脑梗死", "检查", adm_dt) == "2026-07-16"
    assert _resolve_fact_date(doc_dt, multi_doc, multi_doc.index("今日加用双抗"), "今日加用双抗", "治疗用药", adm_dt) == "2026-07-17"
    # 9. 多日期并列歧义
    amb_multi = _resolve_fact_time_info(doc_dt, "2026-07-15及2026-07-16均异常", 0, "2026-07-15及2026-07-16均异常", "检验", adm_dt)
    assert amb_multi["date"] == "" and amb_multi["record_date"] == "2026-07-17"

    # 10. 核验链全透传验证：相对时间精确计算为 07-12 时，写 07-12 放行，错写 07-15 或 07-17 拦截；模糊相对时间写落款日 07-17 必须拦截！
    docs = [
        {
            "document_id": "D_M",
            "document_type": "daily_course_record",
            "record_time": "2026-07-17 10:00:00",
            "content": "患者入院前3天已停用该药。患者入院前数天出现咳嗽。",
        }
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-07-15 09:42:00"}, now=datetime(2026, 7, 18))
    sources = SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, labs=[], exams=[], orders=[], binding_key="syn")
    facts = [
        {"fact_id": "F01", "document_id": "D_M", "date": "2026-07-12", "record_date": "2026-07-17", "relative_time": "入院前3天", "category": "治疗用药", "quote": "入院前3天已停用该药"},
        {"fact_id": "F02", "document_id": "D_M", "date": "", "record_date": "2026-07-17", "relative_time": "入院前数天", "category": "病史", "quote": "入院前数天出现咳嗽"},
    ]
    checked = validate_draft(
        {
            "course": [
                {"block_id": "b-ok-12", "text": "2026-07-12 已停用该药", "inferred": False, "fact_ids": ["F01"]},
                {"block_id": "b-bad-15", "text": "2026-07-15 已停用该药", "inferred": False, "fact_ids": ["F01"]},
                {"block_id": "b-bad-17", "text": "2026-07-17 已停用该药", "inferred": False, "fact_ids": ["F01"]},
                {"block_id": "b-vague-bad-17", "text": "2026-07-17 出现咳嗽", "inferred": False, "fact_ids": ["F02"]},
                {"block_id": "b-vague-ok-rel", "text": "入院前数天出现咳嗽", "inferred": False, "fact_ids": ["F02"]},
            ]
        },
        snapshot=snap,
        sources=sources,
        facts=facts,
        nominations={"anomalies": [], "rules": []},
    )
    assert "number_unverified" not in checked["course"][0]["verification_issues"]
    assert checked["course"][1]["review_status"] == "hard_conflict"
    assert checked["course"][2]["review_status"] == "hard_conflict"
    assert checked["course"][3]["review_status"] == "hard_conflict"
    assert checked["course"][4]["review_status"] != "hard_conflict"


def test_p1_3_lab_trend_preserves_intermediate_repeated_and_same_time_abnormalities():
    """MDT-SIMPLIFY-01-R2 P1-3：中间异常绝不因更极端值被静默丢弃；超长反复异常显式声明省略与异常次数且保留全量引用。"""
    # 1. Codex 反例：08:00 96% -> 10:00 88%(L) -> 12:00 98% -> 14:00 85%(L) -> 16:00 100%
    spo2_rows = [
        _lab("s1", "氧饱和度", "96", "%", "2026-07-15T08:00:00", abn="", ref="95-98"),
        _lab("s2", "氧饱和度", "88", "%", "2026-07-15T10:00:00", abn="L", ref="95-98"),
        _lab("s3", "氧饱和度", "98", "%", "2026-07-15T12:00:00", abn="", ref="95-98"),
        _lab("s4", "氧饱和度", "85", "%", "2026-07-15T14:00:00", abn="L", ref="95-98"),
        _lab("s5", "氧饱和度", "100", "%", "2026-07-15T16:00:00", abn="", ref="95-98"),
    ]
    sources = SourceSet({"lab": "present", "exam": "empty", "drug_order": "empty"}, labs=spo2_rows, exams=[], orders=[], binding_key="syn")
    tables = direct_tables(sources)
    cards = build_lab_trend_cards(tables["labs"])
    assert len(cards) == 1
    assert "10:00 88%" in cards[0]["text"] and "14:00 85%" in cards[0]["text"]
    assert "L02" in cards[0]["fact_ids"] and "L04" in cards[0]["fact_ids"]
    snap = build_snapshot([], {"admission_datetime": "2026-07-15 07:00:00"}, now=datetime(2026, 7, 16))
    checked = validate_draft(
        {
            "key_findings": [
                {"block_id": "b-ok", "text": cards[0]["text"], "inferred": False, "fact_ids": cards[0]["fact_ids"]},
                # 篡改丢掉 10:00 88% 必须被拦截（不再判 data_consistent）
                {"block_id": "b-drop", "text": "2026-07-15 08:00 氧饱和度 96%，2026-07-15 14:00 85%，2026-07-15 16:00 100%（参考95-98）", "inferred": False, "fact_ids": cards[0]["fact_ids"]},
            ]
        },
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"anomalies": [], "rules": []},
    )
    assert checked["key_findings"][0]["review_status"] == "data_consistent"
    assert checked["key_findings"][1]["review_status"] != "data_consistent"

    # 2. 多次反复异常超出 6 点：必须显式声明省略与异常次数，保留全部异常 fact_ids，并通过标准投影核验
    many_rows = [
        _lab(f"m{i}", "氧饱和度", str(val), "%", f"2026-07-15T{8+i:02d}:00:00", abn=("L" if val < 95 else ""), ref="95-98")
        for i, val in enumerate([96, 89, 97, 87, 96, 86, 98, 84, 90, 99])
    ]
    # 同时加入同时间不同值 & 不同单位，验证互不覆盖、互不合并
    same_time_diff_val = [
        _lab("st1", "钾测定", "3.1", "mmol/L", "2026-07-15T08:00:00", abn="L", ref="3.5-5.3"),
        _lab("st2", "钾测定", "3.4", "mmol/L", "2026-07-15T08:00:00", abn="L", ref="3.5-5.3"),
        _lab("du1", "D-二聚体", "1.2", "mg/L", "2026-07-15T08:00:00", abn="H", ref="0-0.5"),
        _lab("du2", "D-二聚体", "2400", "ng/mL", "2026-07-15T09:00:00", abn="H", ref="0-500"),
    ]
    sources2 = SourceSet({"lab": "present", "exam": "empty", "drug_order": "empty"}, labs=many_rows + same_time_diff_val, exams=[], orders=[], binding_key="syn")
    tables2 = direct_tables(sources2)
    cards2 = build_lab_trend_cards(tables2["labs"])
    spo2_card = next(c for c in cards2 if c["metric"] == "氧饱和度")
    assert "5次异常" in spo2_card["text"] and "略去" in spo2_card["text"] and "完整依据见引用" in spo2_card["text"]
    # 5 个异常点（L02,L04,L06,L08,L09）必须全部在 fact_ids 中可追溯
    for abn_fid in ("L02", "L04", "L06", "L08", "L09"):
        assert abn_fid in spo2_card["fact_ids"]
    checked2 = validate_draft(
        {"key_findings": [{"block_id": "b-sum", "text": spo2_card["text"], "inferred": False, "fact_ids": spo2_card["fact_ids"]}]},
        snapshot=snap,
        sources=sources2,
        facts=[],
        nominations={"anomalies": [], "rules": []},
    )
    assert checked2["key_findings"][0]["review_status"] == "data_consistent"
    # 同时间不同值全部保留
    k_card = next(c for c in cards2 if c["metric"] == "钾测定")
    assert "3.1mmol/L" in k_card["text"] and "3.4mmol/L" in k_card["text"]
    # 不同单位分卡不合并
    dd_cards = [c for c in cards2 if c["metric"] == "D-二聚体"]
    assert len(dd_cards) == 2


def test_p1_4_compound_diagnoses_coverage_and_semantic_distinction():
    """MDT-SIMPLIFY-01-R2 P1-4：已用 fact_id 与尾部带分号的复合诊断必须先拆分再按语义签名逐项判重，绝不漏诊。"""
    from app.services.mdt_material.draft import assemble

    def _run_assemble(model_dx, facts):
        raw = {
            "title": {"text": "高血压病讨论", "fact_ids": ["F001"]},
            "summary": [{"text": "高血压病", "fact_ids": ["F001"]}],
            "course": [{"text": "入院", "fact_ids": ["F001"]}],
            "key_findings": [{"text": "血压高", "fact_ids": ["F001"]}],
            "diagnoses": model_dx,
            "treatment": [{"text": "降压", "fact_ids": ["F001"]}],
            "prior_consults": [],
            "issues": [{"point_index": 1, "conflict": {"text": "评估", "fact_ids": ["F001"]}, "evidence": [{"text": "高血压病", "fact_ids": ["F001"]}], "ask_departments": []}],
            "dept_focus": [],
            "rule_hints": [],
            "extra_hints": [],
        }
        return assemble(raw, {"discussion_points": [{"text": "讨论"}], "departments": []}, {"rules": [], "anomalies": []}, {}, facts)["diagnoses"]

    # 反例一：同 fact_id 内多个诊断（模型只取了第一个）
    out1 = _run_assemble([{"text": "高血压病", "fact_ids": ["F001"]}], [{"fact_id": "F001", "category": "诊断", "quote": "高血压病；糖尿病"}])
    assert [(d["text"], d["fact_ids"]) for d in out1] == [("高血压病", ["F001"]), ("糖尿病", ["F001"])]

    # 反例二：尾部分号（高血压病；糖尿病；）绝不被误判残片整条丢弃
    out2 = _run_assemble(
        [{"text": "高血压病", "fact_ids": ["F001"]}],
        [
            {"fact_id": "F001", "category": "诊断", "quote": "高血压病"},
            {"fact_id": "F002", "category": "诊断", "quote": "高血压病；糖尿病；"},
        ],
    )
    assert [(d["text"], d["fact_ids"]) for d in out2] == [("高血压病", ["F001"]), ("糖尿病", ["F002"])]

    # 语义区分：确诊 vs 待排、现病 vs 既往、肯定 vs 否定、普通 vs 带限定条件、两位数编号
    out3 = _run_assemble(
        [{"text": "高血压病", "fact_ids": ["F001"]}],
        [
            {"fact_id": "F001", "category": "诊断", "quote": "1.高血压病"},
            {"fact_id": "F002", "category": "诊断", "quote": "高血压病？"},
            {"fact_id": "F003", "category": "诊断", "quote": "既往高血压病史"},
            {"fact_id": "F004", "category": "诊断", "quote": "无高血压病史"},
            {"fact_id": "F005", "category": "诊断", "quote": "高血压病3级（极高危）"},
            {"fact_id": "F006", "category": "诊断", "quote": "11.高脂血症 12.轻度贫血"},
        ],
    )
    texts3 = [d["text"] for d in out3]
    assert "高血压病" in texts3
    assert "高血压病？" in texts3
    assert "既往高血压病史" in texts3
    assert "无高血压病史" in texts3
    assert "高血压病3级（极高危）" in texts3
    assert any("高脂血症" in t for t in texts3) and any("12.轻度贫血" in t or "轻度贫血" in t for t in texts3)
    # 编号不同但语义完全相同的“1.高血压病”与“高血压病”不重复出现
    assert sum(1 for t in texts3 if t in {"高血压病", "1.高血压病"}) == 1


def test_r3_p1_2_relative_time_never_falls_back_to_record_date():
    """PR #214 R3 P1-2：无法精确解析的相对时间（周/月/年、后置余/+/左右、约/近、中文数词）绝不回落为文书落款日。"""
    from datetime import date
    from app.services.mdt_material.extraction import _resolve_fact_time_info

    adm_dt = datetime(2026, 7, 15, 8, 0, 0)
    doc_dt = date(2026, 7, 17)

    for quote in (
        "入院前1周开始服药",
        "入院前3天余开始服药",
        "入院前3+天开始服药",
        "入院前约3天开始服药",
        "入院前两天开始服药",
        "入院前2个月停药",
        "入院前1年确诊高血压",
        "入院后2周复查CT",
        "3天余前发热",
        "半月前出现咳嗽",
        "2周前停用抗凝药",
    ):
        info = _resolve_fact_time_info(doc_dt, quote, 0, quote, "治疗用药", adm_dt)
        assert info["date"] == "", (quote, info)
        assert info["record_date"] == "2026-07-17", (quote, info)
        assert info["relative_time"], (quote, info)

    # 精确可算偏移及当日记录仍保持精确
    assert _resolve_fact_time_info(doc_dt, "入院前3天开始服药", 0, "入院前3天开始服药", "治疗用药", adm_dt)["date"] == "2026-07-12"
    assert _resolve_fact_time_info(doc_dt, "入院当天开始服药", 0, "入院当天开始服药", "治疗用药", adm_dt)["date"] == "2026-07-15"
    assert _resolve_fact_time_info(doc_dt, "今日继续观察", 0, "今日继续观察", "治疗用药", adm_dt)["date"] == "2026-07-17"


def test_r3_p1_3_lab_trend_distinguishes_total_tests_and_rejects_underreported_counts():
    """PR #214 R3 P1-3：区分实际检测总次数、实际异常次数、页面展示次数与引用次数，且校验器按全病例检验独立复算阻断错报。"""
    vals = [96, 88, 92, 97, 91, 85, 94, 93, 90, 89, 100]
    rows = [
        {
            "record_id": f"lab{i}",
            "item_code": "SpO2",
            "item_name": "氧饱和度",
            "value": str(v),
            "unit": "%",
            "abnormal_indicator": "L" if v < 95 else "N",
            "reference_range": "95-100",
            "report_time": datetime(2026, 7, 16 + i, 8, 0, 0),
            "available_at": datetime(2026, 7, 16 + i, 8, 0, 0),
        }
        for i, v in enumerate(vals)
    ]
    sources = SourceSet({"lab": "present", "exam": "empty", "drug_order": "empty"}, labs=rows, exams=[], orders=[], binding_key="syn")
    tables = direct_tables(sources)
    card = build_lab_trend_cards(tables["labs"])[0]

    # 四个口径严格清晰且一致：11 次检测、8 次异常、6 次页面展示、11 条全量可追溯引用
    assert card["total_test_count"] == 11
    assert card["total_abnormal_count"] == 8
    assert card["displayed_count"] == 6
    assert card["citation_count"] == 11
    assert len(card["fact_ids"]) == 11
    assert "共11次检测、8次异常，略去4次异常，完整依据见引用" in card["text"]

    snap = build_snapshot([], {"admission_time": "2026-07-15 08:00:00"}, now=datetime(2026, 7, 31))
    valid_out = validate_draft(
        {"key_findings": [{"block_id": "b-kf-1", "text": card["text"], "inferred": False, "fact_ids": card["fact_ids"]}]},
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"rules": [], "anomalies": []},
    )["key_findings"][0]
    assert valid_out["review_status"] == "data_consistent"

    # 反例：只引 10 条（漏掉正常点 97%）并谎称“共10次检测”，必须被校验器按全病例检验阻断，绝不能标绿
    subset_10_ids = [r["fact_id"] for r in tables["labs"] if r["value"] != "97"]
    assert len(subset_10_ids) == 10
    wrong_text = card["text"].replace("共11次检测", "共10次检测")
    tampered_out = validate_draft(
        {"key_findings": [{"block_id": "b-kf-bad", "text": wrong_text, "inferred": False, "fact_ids": subset_10_ids}]},
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"rules": [], "anomalies": []},
    )["key_findings"][0]
    assert tampered_out["review_status"] != "data_consistent", tampered_out

    # 反例：漏掉任意异常点（如 88%）的裁剪文本也绝不能通过结构化直出绿灯校验
    no_88_ids = [r["fact_id"] for r in tables["labs"] if r["value"] != "88"]
    tampered_drop_abn = validate_draft(
        {"key_findings": [{"block_id": "b-kf-drop", "text": card["text"], "inferred": False, "fact_ids": no_88_ids}]},
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"rules": [], "anomalies": []},
    )["key_findings"][0]
    assert tampered_drop_abn["review_status"] != "data_consistent", tampered_drop_abn

    # R4 P2：保持文案“共11次检测、8次异常”不变，仅删除未展示的正常点引用 L04(97%)，也绝不能返回 data_consistent
    no_97_ids = [r["fact_id"] for r in tables["labs"] if r["value"] != "97"]
    tampered_drop_normal = validate_draft(
        {"key_findings": [{"block_id": "b-kf-drop-norm", "text": card["text"], "inferred": False, "fact_ids": no_97_ids}]},
        snapshot=snap,
        sources=sources,
        facts=[],
        nominations={"rules": [], "anomalies": []},
    )["key_findings"][0]
    assert tampered_drop_normal["review_status"] != "data_consistent", tampered_drop_normal


def test_r4_p1_1_relative_time_fallback_principle_and_complete_phrase():
    """PR #214 R4 P1-1：任何无法精确计算的相对时间（含空格/约/个星期/区间/左右/未预期锚点）均保留完整原文且绝不回落文书日。"""
    from datetime import date
    from app.services.mdt_material.extraction import _resolve_fact_time_info

    adm_dt = datetime(2026, 7, 15, 8, 0, 0)
    doc_dt = date(2026, 7, 17)

    for phrase in (
        "入院第2天左右",
        "入院前约 3 天",
        "入院前1个星期",
        "入院前3天左右",
        "入院前 3 至 5 天",
        "入院前3天余",
        "入院前1周",
        "入院后 2~3 天",
        "约入院前半个月",
    ):
        info = _resolve_fact_time_info(doc_dt, phrase + "开始服药", 0, phrase + "开始服药", "治疗用药", adm_dt)
        assert info["date"] == "", (phrase, info)
        assert info["record_date"] == "2026-07-17", (phrase, info)
        assert info["relative_time"].strip() == phrase, (phrase, info)

    # 未预期口语锚点兜底：同样绝不回落文书落款日
    unforeseen = _resolve_fact_time_info(doc_dt, "入院前不久出现乏力", 0, "入院前不久出现乏力", "症状体征", adm_dt)
    assert unforeseen["date"] == "" and unforeseen["record_date"] == "2026-07-17" and unforeseen["relative_time"]


def test_r4_p1_2_server_evidence_query_limit_preserved_and_chunked_batches_succeed():
    """PR #214 R4 P1-2：后端 /evidence 路由保留单次 64 条上限（65 条单次 422），按客户端 64 条拆批序列均返回 200。"""
    import inspect
    from datetime import timedelta
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers.mdt_materials import evidence as evidence_route

    api = FastAPI()

    @api.get("/evidence")
    def validate_query(fact_ids: str = inspect.signature(evidence_route).parameters["fact_ids"].default):
        return {"count": len(fact_ids.split(","))}

    rows = [
        {
            "record_id": f"lab{i}",
            "item_code": "SpO2",
            "item_name": "氧饱和度",
            "value": str(88 if 1 <= i <= 8 else 98),
            "unit": "%",
            "abnormal_indicator": "L" if 1 <= i <= 8 else "N",
            "reference_range": "95-100",
            "report_time": datetime(2026, 7, 16, 8, 0, 0) + timedelta(hours=i),
            "available_at": datetime(2026, 7, 16, 8, 0, 0) + timedelta(hours=i),
        }
        for i in range(65)
    ]
    sources = SourceSet({"lab": "present", "exam": "empty", "drug_order": "empty"}, labs=rows, exams=[], orders=[], binding_key="syn")
    card = build_lab_trend_cards(direct_tables(sources)["labs"])[0]
    ids = card["fact_ids"]
    assert len(ids) == 65

    client = TestClient(api)
    # 后端单次 64 条硬上限保持不变
    assert client.get("/evidence", params={"fact_ids": ",".join(ids[:64])}).status_code == 200
    assert client.get("/evidence", params={"fact_ids": ",".join(ids)}).status_code == 422
    # 按前端服务层 64 条拆批序列请求：全部 200 且总数等于 65
    merged = 0
    for offset in range(0, len(ids), 64):
        resp = client.get("/evidence", params={"fact_ids": ",".join(ids[offset : offset + 64])})
        assert resp.status_code == 200
        merged += resp.json()["count"]
    assert merged == 65
