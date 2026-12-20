"""MDT-SIMPLIFY-03 端到端业务契约回归测试（无需数据库连接与真实模型）。

验证：
1. 彻底取消红黄灯与逐句/逐节审核（0 review_status、0 verification_issues、不自动写入 approved、410 退役旧确认接口）；
2. 检验标本经 labtest_master.test_id 正确关联，区分同名指标不同标本（如尿液 vs 痰培养），缺失标本显式标为未注明；
3. 原始结构化诊断按截止时点严格读取（绝不泄露截止后出院/首页诊断），并过滤鉴别诊断教科书定义/排除项/中医治法/纯手术名称；
4. 既往会诊严格区分正式会诊意见与会诊申请/拟请会诊/5字节空壳/联合查房抬头，并脱敏医师姓名；
5. 生成链仅调用 draft（0 supplement / 0 compress / 0 critic / 0 repair），支持 1 次 JSON 结构重试；
6. 医生自由编辑与第六部分 MDT 讨论意见保存/清空/导出，及历史已签署与历史草稿整篇签署兼容（不改写历史块为 approved）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services import case_material_snapshot as material
from app.services.mdt_material import export, pipeline, review, review_blocks, review_evidence, sources
from app.services.mdt_material.draft import DraftError
from app.services.mdt_material.snapshot import build_snapshot
from app.services.mdt_material.structured_projection import (
    build_diagnosis_cards,
    build_lab_trend_cards,
    build_prior_consult_cards,
    build_raw_consultations,
    render_lab_trend_text,
)

TZ = timezone(timedelta(hours=8))
CASE = dict(institute_id="SYN-I01", patient_id="SYN-P01", visit_id="SYN-V01")


def test_specimen_join_separates_urine_and_sputum_cultures_and_marks_unknown(monkeypatch):
    monkeypatch.setattr(material, "source_binding", lambda identity: "syn-binding")
    monkeypatch.setattr(sources.assembly, "default_source_schema", lambda: "cdm")
    cutoff = datetime(2025, 7, 15, 12, 0, tzinfo=TZ)
    capture = {
        "binding": "syn-binding",
        "identity": list(CASE.values()),
        "schema": "cdm",
        "tables": {
            "labtest_item_report": [
                {
                    **CASE,
                    "document_id": "D-U",
                    "test_id": "T-URINE",
                    "item_code": "AD015",
                    "item_name": "细菌结果（质谱法）1：",
                    "result": "粪肠球菌",
                    "report_time": "2025-07-08 10:00:00",
                },
                {
                    **CASE,
                    "document_id": "D-S",
                    "test_id": "T-SPUTUM",
                    "item_code": "AD015",
                    "item_name": "细菌结果（质谱法）1：",
                    "result": "流感嗜血杆菌",
                    "report_time": "2025-07-10 10:00:00",
                },
                {
                    **CASE,
                    "document_id": "D-UNK",
                    "test_id": "T-MISSING",
                    "item_code": "AD015",
                    "item_name": "细菌培养鉴定",
                    "result": "大肠埃希菌",
                    "report_time": "2025-07-11 10:00:00",
                },
            ],
            "labtest_master": [
                {**CASE, "test_id": "T-URINE", "specimen": "尿液", "labtest_subject": "微生物实验室"},
                {**CASE, "test_id": "T-SPUTUM", "specimen": "痰", "labtest_subject": "微生物实验室"},
            ],
            "exam_item_report": [],
            "pathology_exam_report": [],
            "inpat_drug_order": [],
        },
        "columns": {
            "labtest_item_report": tuple({*CASE, "document_id", "test_id", "item_code", "item_name", "result", "report_time"}),
            "labtest_master": tuple({*CASE, "test_id", "specimen", "labtest_subject"}),
            "exam_item_report": (),
            "pathology_exam_report": (),
            "inpat_drug_order": (),
        },
    }
    with material.activate(capture):
        src = sources.load_sources(**CASE, cutoff_time=cutoff)
    assert len(src.labs) == 3
    by_val = {row["value"]: row for row in src.labs}
    assert by_val["粪肠球菌"]["specimen"] == "尿液"
    assert by_val["流感嗜血杆菌"]["specimen"] == "痰"
    assert "specimen" not in by_val["大肠埃希菌"]

    # 趋势卡必须按标本独立拆卡，绝不将尿液和痰液混为同一卡片；缺失标本显式标为 [标本未注明]。
    lab_rows = [{**row, "fact_id": f"L{i:02d}"} for i, row in enumerate(src.labs, 1)]
    cards = build_lab_trend_cards(lab_rows)
    assert len(cards) == 3
    texts = [c["text"] for c in cards]
    assert any("[尿液]" in t and "粪肠球菌" in t for t in texts)
    assert any("[痰]" in t and "流感嗜血杆菌" in t for t in texts)
    assert any("[标本未注明]" in t and "大肠埃希菌" in t for t in texts)

    # 证据取证文本同样保留标本与未知标识。
    ev_u = review_evidence._structured("L01", "L01", by_val["粪肠球菌"])
    ev_unk = review_evidence._structured("L03", "L03", by_val["大肠埃希菌"])
    assert "[尿液]" in ev_u["quote"]
    assert "[标本未注明]" in ev_unk["quote"]


def test_structured_diagnoses_respect_cutoff_and_filter_differential_noise(monkeypatch):
    monkeypatch.setattr(material, "source_binding", lambda identity: "syn-binding")
    monkeypatch.setattr(sources.assembly, "default_source_schema", lambda: "cdm")
    adm = datetime(2025, 8, 1, 8, 0, tzinfo=TZ)
    cutoff = datetime(2025, 8, 5, 12, 0, tzinfo=TZ)
    discharge = datetime(2025, 8, 10, 10, 0, tzinfo=TZ)
    capture = {
        "binding": "syn-binding",
        "identity": list(CASE.values()),
        "schema": "cdm",
        "tables": {
            "labtest_item_report": [],
            "exam_item_report": [],
            "pathology_exam_report": [],
            "inpat_drug_order": [],
            "admission_record_diagnosis": [
                {
                    **CASE,
                    "document_id": "ADM-1",
                    "diagnosis_type": "初步诊断",
                    "diagnosis_name": "1、右肺上叶结节；2、高血压病",
                    "diagnosis_source": "入院记录",
                    "diagnosis_main": "是",
                    "is_deleted": "0",
                }
            ],
            "discharge_record_diagnosis": [
                {
                    **CASE,
                    "document_id": "DIS-1",
                    "diagnosis_type": "出院诊断",
                    "diagnosis_name": "右肺上叶腺癌（pT2N1M0）",
                    "diagnosis_source": "出院记录",
                    "is_deleted": "0",
                }
            ],
            "mr_diagnosis": [
                {
                    **CASE,
                    "document_id": "MR-1",
                    "diagnosis_type": "主要诊断",
                    "diagnosis_name": "右肺恶性肿瘤",
                    "is_deleted": "0",
                }
            ],
        },
        "columns": {
            "labtest_item_report": (),
            "exam_item_report": (),
            "pathology_exam_report": (),
            "inpat_drug_order": (),
            "admission_record_diagnosis": tuple({*CASE, "document_id", "diagnosis_type", "diagnosis_name", "diagnosis_source", "diagnosis_main", "is_deleted"}),
            "discharge_record_diagnosis": tuple({*CASE, "document_id", "diagnosis_type", "diagnosis_name", "diagnosis_source", "is_deleted"}),
            "mr_diagnosis": tuple({*CASE, "document_id", "diagnosis_type", "diagnosis_name", "is_deleted"}),
        },
    }
    # 截止在出院前（replay/live）：仅返回入院诊断，绝不泄露截止后的出院诊断或首页诊断！
    with material.activate(capture):
        src_before = sources.load_sources(
            **CASE,
            cutoff_time=cutoff,
            admission_time=adm,
            discharge_time=discharge,
            allowed_doc_ids={"ADM-1"},
        )
        src_after = sources.load_sources(
            **CASE,
            cutoff_time=datetime(2025, 8, 12, 0, 0, tzinfo=TZ),
            admission_time=adm,
            discharge_time=discharge,
            allowed_doc_ids={"ADM-1", "DIS-1"},
        )
    assert [d["diagnosis_name"] for d in src_before.diagnoses] == ["右肺上叶结节", "高血压病"]
    assert any("右肺上叶腺癌" in d["diagnosis_name"] for d in src_after.diagnoses)
    assert any("右肺恶性肿瘤" in d["diagnosis_name"] for d in src_after.diagnoses)

    # 文书摘录诊断必须过滤鉴别诊断教科书定义、阴性排除项、中医治法与纯手术名称。
    noisy_facts = [
        {"fact_id": "F001", "category": "诊断", "quote": "鉴别诊断：急性胆管炎常见于胆道梗阻，故暂不考虑"},
        {"fact_id": "F002", "category": "诊断", "quote": "无新发脑出血"},
        {"fact_id": "F003", "category": "诊断", "quote": "治法：清热利湿，方用茵陈蒿汤加减"},
        {"fact_id": "F004", "category": "诊断", "quote": "于2025-08-03行胸腔镜下右肺上叶切除术"},
        {"fact_id": "F005", "category": "诊断", "quote": "右肺上叶腺癌术后"},
    ]
    dx_cards, _ = build_diagnosis_cards(noisy_facts)
    assert [c["text"] for c in dx_cards] == ["右肺上叶腺癌术后"]


def test_prior_consultations_reject_requests_stubs_and_joint_rounds():
    dt = datetime(2025, 8, 8, 15, 0, tzinfo=TZ)
    docs = [
        {
            "document_id": "C-STUB",
            "category": "consultation",
            "document_type": "consultation_record",
            "dt": dt,
            "content": "无",
        },
        {
            "document_id": "C-REQ",
            "category": "consultation",
            "document_type": "consultation_record",
            "dt": dt,
            "content": "请呼吸内科会诊协助诊治。会诊目的：评估肺部感染方案。",
        },
        {
            "document_id": "C-OFFICIAL",
            "category": "consultation",
            "document_type": "consultation_record",
            "dt": dt,
            "content": "呼吸内科张某主任医师会诊查房：患者肺部感染较前好转。会诊意见：建议继续现有抗感染疗程并复查胸部CT。会诊医师：张某",
        },
    ]
    facts = [
        {"fact_id": "F01", "document_id": "C-REQ", "category": "会诊意见", "quote": "拟请心内科会诊协助诊治"},
        {"fact_id": "F02", "document_id": "ROUND-1", "category": "会诊意见", "quote": "今日随消化科联合查房"},
        {"fact_id": "F03", "document_id": "C-OFFICIAL", "category": "会诊意见", "quote": "建议继续现有抗感染疗程并复查胸部CT"},
    ]
    raw = build_raw_consultations(docs, facts=facts, scrub_fn=lambda s: s.replace("张某", ""))
    assert len(raw) == 2  # 5字节空壳被过滤
    by_id = {r["document_id"]: r for r in raw}
    assert by_id["C-REQ"]["status"] == "request_only" and by_id["C-REQ"]["has_official_opinion"] is False
    assert by_id["C-OFFICIAL"]["status"] == "official_opinion"
    assert by_id["C-OFFICIAL"]["department"] == "呼吸内科"
    assert "张某" not in by_id["C-OFFICIAL"]["opinion"]

    cards, _ = build_prior_consult_cards(facts, snapshot_docs=docs, scrub_fn=lambda s: s.replace("张某", ""))
    assert len(cards) == 1
    assert cards[0]["text"].startswith("2025-08-08 呼吸内科会诊意见：")
    assert "拟请心内科" not in cards[0]["text"]
    assert "联合查房" not in cards[0]["text"]


def test_pipeline_single_draft_call_and_bounded_schema_retry(monkeypatch):
    docs = [
        {
            "document_id": "D1",
            "document_type": "daily_course_record",
            "record_time": "2026-08-03 09:00:00",
            "content": "患者因胸闷入院，查肌酐 142 μmol/L。",
        }
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-08-02 08:00:00"}, now=datetime(2026, 8, 4))
    facts = [{"fact_id": "F001", "document_id": "D1", "quote": "患者因胸闷入院", "category": "病史"}]
    src = sources.SourceSet(
        {"lab": "empty", "exam": "empty", "drug_order": "empty"},
        [],
        [],
        [],
        "syn",
        diagnoses=[{"diagnosis_name": "高血压病", "diagnosis_type": "入院诊断", "diagnosis_source": "入院记录"}],
    )
    prepared = SimpleNamespace(
        department="心内科",
        warnings=[],
        gaps=SimpleNamespace(qc=[], department_checklist=[]),
    )
    inputs = {
        "discussion_points": [{"text": "下一步诊疗方向？", "origin": "doctor"}],
        "departments": ["心内科"],
        "length": "standard",
        "scene": "internal",
    }
    calls = []

    async def flaky_gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        calls.append(stage)
        if len(calls) == 1:
            return {"title": {"text": "胸闷", "fact_ids": ["F001"]}}  # 首次缺 summary/course/issues 触发结构重试
        return {
            "title": {"text": "胸闷待查", "fact_ids": ["F001"]},
            "summary": [{"text": "患者因胸闷入院。", "fact_ids": ["F001"], "inferred": True}],
            "course": [{"text": "2026-08-03 胸闷入院。", "fact_ids": ["F001"], "inferred": False}],
            "issues": [
                {
                    "point_index": 1,
                    "conflict": {"text": "病因待明确", "fact_ids": ["F001"], "inferred": True},
                    "evidence": [{"text": "患者因胸闷入院", "fact_ids": ["F001"], "inferred": False}],
                    "ask_departments": ["心内科"],
                }
            ],
        }

    monkeypatch.setattr(pipeline, "call_json", flaky_gateway)
    out = asyncio.run(
        pipeline.generate_draft(
            snapshot=snap,
            sources=src,
            prepared=prepared,
            inputs=inputs,
            facts=facts,
            nominations={"rules": [], "anomalies": []},
            identity=object(),
            client=object(),
            registration={"sex": "女", "age": "72岁", "admission_dept_name": "心内科"},
        )
    )
    assert calls == ["draft", "draft"]  # 仅 1 次结构重试，0 supplement / 0 compress / 0 repair / 0 critic
    assert out["model_info_json"]["draft_schema_retries"] == 1
    content = out["content_json"]
    assert content["schema_version"] == "mdt-v3"
    assert content["patient_info"]["sex"] == "女" and content["patient_info"]["age"] == "72岁"
    assert content["raw_diagnoses"][0]["diagnosis_name"] == "高血压病"
    assert content["mdt_opinion"]["block_id"] == "b-opinion-1" and content["mdt_opinion"]["text"] == ""
    assert out["stats_json"]["pending_count"] == 0
    assert out["stats_json"]["unread_alerts"] == 0


def test_legacy_draft_can_sign_whole_doc_without_auto_approving_old_blocks():
    # 模拟历史草稿：含旧 verification_issues 与 review_status=pending_review
    legacy_row = {
        "status": "draft",
        "content_json": {
            "title": {"block_id": "b-title-1", "text": "旧版标题", "fact_ids": ["F01"], "review_status": "pending_review", "verification_issues": ["wording_unverified"]},
            "summary": [{"block_id": "b-s-1", "text": "旧版摘要", "fact_ids": ["F01"], "review_status": "hard_conflict", "verification_issues": ["number_unverified"]}],
            "course": [{"block_id": "b-c-1", "text": "旧版病程", "fact_ids": ["F01"]}],
            "issues": [{"point_index": 1, "conflict": {"block_id": "b-i-1", "text": "旧版问题", "fact_ids": ["F01"]}, "evidence": [{"block_id": "b-e-1", "text": "旧版依据", "fact_ids": ["F01"]}]}],
        },
    }
    # 新契约下，整篇签署不再被旧 pending_review / hard_conflict 阻断，且不篡改历史块为 approved！
    assert review._blockers(legacy_row, False, None) == []
    assert legacy_row["content_json"]["title"]["review_status"] == "pending_review"
    assert legacy_row["content_json"]["summary"][0]["review_status"] == "hard_conflict"

    # 过时草稿仍严格阻断签署。
    assert len(review._blockers(legacy_row, True, None)) == 1


def test_combined_consult_reply_extraction_physician_scrub_and_bp_exam_guard():
    from app.services.mdt_material.draft import _scrub_physician_name
    from app.services.mdt_material.structured_projection import (
        is_consult_request_or_non_opinion,
        is_noise_or_differential_diagnosis,
    )

    dt = datetime(2025, 7, 10, 17, 20, tzinfo=TZ)
    docs = [
        {
            "document_id": "C-STUB-SIGN",
            "category": "consultation",
            "document_type": "consultation_record",
            "dt": dt,
            "content": "患者 医生签名:",
        },
        {
            "document_id": "C-COMBINED",
            "category": "consultation",
            "document_type": "consultation_record",
            "dt": dt,
            "content": "患者拟行手术，故请麻醉科会诊。麻醉科赵某主任医师会诊查房:建议暂停择期手术，控制血压平稳，氧疗。",
        },
        {
            "document_id": "C-REHAB",
            "category": "consultation",
            "document_type": "consultation_record",
            "dt": dt,
            "content": "患者脑梗死，故请会诊康复。康复科钱某副主任医师。结合病史,目前我科建议:给予电针、低频等康复治疗。",
        },
    ]
    raw = build_raw_consultations(docs, scrub_fn=lambda s: _scrub_physician_name(s, ()))
    assert len(raw) == 2
    by_id = {r["document_id"]: r for r in raw}
    assert by_id["C-COMBINED"]["status"] == "official_opinion"
    assert "暂停择期手术" in by_id["C-COMBINED"]["opinion"]
    assert "赵某" not in by_id["C-COMBINED"]["opinion"]
    assert by_id["C-REHAB"]["status"] == "official_opinion"
    assert "电针" in by_id["C-REHAB"]["opinion"]
    assert is_consult_request_or_non_opinion("康复科副主任医师")
    assert is_consult_request_or_non_opinion("呼吸与危重症医学科副主任医师会诊查房")
    assert "赵某" not in _scrub_physician_name("呼吸与危重症医学科赵某副主任医师会诊查房", ())

    assert is_noise_or_differential_diagnosis("全麻下行胸腔镜下右肺上叶切除术+纵隔淋巴结清扫术")
    assert is_noise_or_differential_diagnosis("患者无新发脑出血、脑梗死")
    assert not is_noise_or_differential_diagnosis("右肺上叶腺癌术后")
    assert pipeline._source_allowed_for_check("血压控制", "exams", "", "室间隔增厚，请结合血压") is False
