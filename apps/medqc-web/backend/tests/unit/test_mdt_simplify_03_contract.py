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
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services import case_material_snapshot as material
from app.services.mdt_material import (
    clues,
    context,
    export,
    pipeline,
    review,
    review_blocks,
    review_evidence,
    sources,
    validation,
)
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


def test_r2_p1_2_ai_narrative_not_promoted_to_structured_and_export_tracks_treatment_edits():
    """P1-2：仅引用结构化行且 inferred=False 不得将 AI 自由归纳升级为 structured；treatment 归入第三部分且编辑/删除后 DOCX 与 PDF 同步反映。"""
    from io import BytesIO
    import fitz
    from docx import Document
    from tests.unit.test_mdt_export_view import material as make_export

    cutoff = datetime(2026, 8, 4, 12, 0, tzinfo=TZ)
    snap = build_snapshot(
        [dict(document_id="D1", document_type="daily_course_record", record_time="2026-08-03 09:00:00", content="合成记录")],
        {"admission_datetime": "2026-08-02 08:00:00"},
        now=cutoff,
    )
    src = sources.SourceSet(
        {"lab": "available", "exam": "empty", "drug_order": "empty"},
        labs=[
            dict(
                record_id="LR-1",
                source_table="labtest_item_report",
                report_time=datetime(2026, 8, 3, 10, 0, tzinfo=TZ),
                available_at=datetime(2026, 8, 3, 10, 0, tzinfo=TZ),
                item_code="HGB",
                item_name="血红蛋白",
                value="104",
                unit="g/L",
                abnormal_indicator="L",
                reference_range="115-150",
            )
        ],
        exams=[],
        orders=[],
        binding_key="syn-binding",
    )
    ai_draft = {
        "title": {"block_id": "b-title-1", "text": "合成病例标题", "inferred": False, "fact_ids": ["L01"]},
        "summary": [{"block_id": "b-s-1", "text": "AI 自由描述血红蛋白情况", "inferred": False, "fact_ids": ["L01"]}],
        "course": [{"block_id": "b-c-1", "text": "病程进展", "inferred": False, "fact_ids": ["L01"]}],
        "key_findings": [{"block_id": "b-kf-1", "text": "2026-08-03 血红蛋白 104 g/L", "inferred": False, "fact_ids": ["L01"]}],
        "diagnoses": [],
        "treatment": [{"block_id": "b-tx-2", "text": "AI 治疗归纳旧日期2026-04-02", "inferred": False, "fact_ids": ["L01"]}],
        "prior_consults": [],
        "issues": [],
        "dept_focus": [],
        "extra_hints": [],
        "data_alerts": [],
        "rule_hints": [],
    }
    checked = validation.validate_draft(
        ai_draft,
        snapshot=snap,
        sources=src,
        facts=[],
        structured_block_ids={"b-kf-1"},
    )
    assert checked["summary"][0]["provenance"] == "ai_summary"
    assert checked["treatment"][0]["provenance"] == "ai_summary"
    assert checked["key_findings"][0]["provenance"] == "structured"

    # 编辑 b-tx-2 后，第五部分不包含 AI 治疗归纳，第三部分与 DOCX/PDF 均反映修改后文本且不残留旧日期
    x = replace(make_export(), scene="internal")
    x.content.update(
        schema_version="mdt-v3",
        patient_info={"department": "胸外科"},
        raw_diagnoses=[],
        course=[{"block_id": "b-c-1", "text": "合成病程", "fact_ids": ["F01"], "provenance": "ai_summary"}],
        treatment=[{"block_id": "b-tx-2", "text": "合成手术日期2026-04-02", "fact_ids": ["F01"], "provenance": "ai_summary"}],
        mdt_opinion={"block_id": "b-opinion-1", "text": "已核对其他段落"},
    )
    edited = review_blocks.apply_block(x.content, block_id="b-tx-2", action="edit", text="已修正手术日期2026-04-01")
    for fmt in ("docx", "pdf"):
        view = export.build_export_view(replace(x, content=edited), export.ExportOptions(fmt, x.revision))
        part3 = next(s for s in view.sections if s.heading == "三、AI 诊疗经过")
        part5 = next(s for s in view.sections if s.heading == "五、原始临床资料")
        assert any("已修正手术日期2026-04-01" in p for p in part3.paragraphs)
        assert not any("2026-04-02" in p for p in part5.paragraphs)
        payload = export.render_export(view, fmt)
        if fmt == "docx":
            text = "".join(p.text for p in Document(BytesIO(payload)).paragraphs)
        else:
            with fitz.open(stream=payload, filetype="pdf") as doc:
                text = "".join(p.get_text() for p in doc)
        flat = "".join(text.split())
        assert "已修正手术日期2026-04-01" in flat
        assert "2026-04-02" not in flat
        assert "已核对其他段落" in flat


def test_r2_p1_3_diagnosis_cutoff_discharge_gating_hash_and_legacy_compat():
    """P1-3：同快照文书不得覆盖越界诊断时间；出院/首页表在出院前禁用；诊断/基本信息变化反映到指纹；兼容历史旧材料。"""
    case = dict(institute_id="SYN-I", patient_id="SYN-P", visit_id="SYN-V")
    snap = build_snapshot(
        [dict(document_id="D1", document_type="daily_course_record", record_time="2026-08-03 09:00:00", content="合成记录")],
        {"admission_datetime": "2026-08-02 08:00:00"},
        now=datetime(2026, 8, 4, tzinfo=TZ),
    )
    # 1. 未来诊断即使挂在快照 D1 上也必须拒绝
    future_dx = sources._extract_structured_diagnoses(
        {"admission_record_diagnosis": [dict(document_id="D1", diagnosis_name="合成新诊断", diagnosis_time="2026-08-05 10:00:00")]},
        cutoff_time=snap.cutoff_time,
        allowed_doc_ids={"D1"},
    )
    assert not future_dx
    # 正对照：截止前诊断允许
    early_dx = sources._extract_structured_diagnoses(
        {"admission_record_diagnosis": [dict(document_id="D1", diagnosis_name="合成早期诊断", diagnosis_time="2026-08-03 10:00:00")]},
        cutoff_time=snap.cutoff_time,
        allowed_doc_ids={"D1"},
    )
    assert len(early_dx) == 1

    # 2. 出院诊断表即使 diagnosis_type 叫“主要诊断”且时间较早，出院前也禁止进入
    dis_dx = sources._extract_structured_diagnoses(
        {
            "discharge_record_diagnosis": [
                dict(document_id="D2", diagnosis_name="合成出院诊断", diagnosis_type="主要诊断", diagnosis_time="2026-08-03 10:00:00")
            ],
            "medical_record_frontpage_diagnosis": [
                dict(diagnosis_name="合成首页主诊", diagnosis_type="主要诊断")
            ],
        },
        cutoff_time=snap.cutoff_time,
        discharge_time=datetime(2026, 8, 10, tzinfo=TZ),
        allowed_doc_ids={"D1"},
    )
    assert not dis_dx

    # 3. 修改结构化诊断或展示用患者基本信息，source_content_hash 必然变化
    base_src = sources.SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, [], [], [], "syn")
    p_a = clues.prepare_case(
        identity=case,
        registration={"sex": "女", "age": "60岁"},
        snap=snap,
        sources=replace(base_src, diagnoses=[dict(diagnosis_name="合成诊断甲")]),
        qc_result=None,
    )
    p_b = clues.prepare_case(
        identity=case,
        registration={"sex": "女", "age": "60岁"},
        snap=snap,
        sources=replace(base_src, diagnoses=[dict(diagnosis_name="合成诊断乙")]),
        qc_result=None,
    )
    p_c = clues.prepare_case(
        identity=case,
        registration={"sex": "男", "age": "60岁"},
        snap=snap,
        sources=replace(base_src, diagnoses=[dict(diagnosis_name="合成诊断甲")]),
        qc_result=None,
    )
    assert p_a.source_content_hash != p_b.source_content_hash
    assert p_a.source_content_hash != p_c.source_content_hash

    # 4. 历史旧材料（无 schema_version=mdt-v3）沿用 legacy_source_content_hash 不因升级被误判过期，新 v3 严格校验新指纹
    ctx_a = context.CaseContext(prepared=p_a, snapshot=snap, sources=replace(base_src, diagnoses=[dict(diagnosis_name="合成诊断甲")]), nominations={}, privacy=None)
    assert not context.source_outdated(ctx_a, p_a.legacy_source_content_hash, legacy_ok=True)
    assert context.source_outdated(ctx_a, p_a.legacy_source_content_hash, legacy_ok=False)
    assert context.source_outdated(ctx_a, p_b.source_content_hash, legacy_ok=False)


def test_r2_p1_4_specimen_deterministic_conflict_and_isolation(monkeypatch):
    """P1-4：覆盖唯一主表、重复同值、空值+有效值、冲突反序、主从矛盾、同名异标本及跨患者同 test_id 隔离。"""
    case = dict(institute_id="SYN-I", patient_id="SYN-P", visit_id="SYN-V")
    cutoff = datetime(2026, 8, 4, tzinfo=TZ)
    monkeypatch.setattr(material, "source_binding", lambda identity: "syn-binding")
    monkeypatch.setattr(sources.assembly, "default_source_schema", lambda: "cdm")

    def run(lab_rows, master_rows):
        tables = {
            "labtest_item_report": lab_rows,
            "labtest_master": master_rows,
            "exam_item_report": [],
            "pathology_exam_report": [],
            "inpat_drug_order": [],
        }
        cap = dict(
            binding="syn-binding",
            identity=list(case.values()),
            schema="cdm",
            tables=tables,
            columns={k: tuple(v[0]) if v else () for k, v in tables.items()},
        )
        with material.activate(cap):
            return sources.load_sources(**case, cutoff_time=cutoff).labs

    base_detail = dict(case, document_id="D1", test_id="T1", item_code="001", item_name="细菌培养", result="阳性菌", report_time="2026-08-03 10:00:00")

    # 1. 唯一主表 / 重复同值 / 空值与有效值并存
    assert run([base_detail], [dict(case, test_id="T1", specimen="尿液")])[0]["specimen"] == "尿液"
    assert run([base_detail], [dict(case, test_id="T1", specimen="尿液"), dict(case, test_id="T1", specimen="尿液")])[0]["specimen"] == "尿液"
    assert run([base_detail], [dict(case, test_id="T1", specimen=""), dict(case, test_id="T1", specimen="尿液")])[0]["specimen"] == "尿液"

    # 2. 冲突两条记录 & 输入顺序反转：均不得落值且标为 conflict
    r_ab = run([base_detail], [dict(case, test_id="T1", specimen="尿液"), dict(case, test_id="T1", specimen="痰")])[0]
    r_ba = run([base_detail], [dict(case, test_id="T1", specimen="痰"), dict(case, test_id="T1", specimen="尿液")])[0]
    assert not r_ab.get("specimen") and r_ab.get("specimen_status") == "conflict"
    assert not r_ba.get("specimen") and r_ba.get("specimen_status") == "conflict"

    # 3. 明细与主表矛盾：保留明细原始值不静默覆盖，并标记 conflict
    detail_with_spec = {**base_detail, "specimen": "尿液"}
    r_contradict = run([detail_with_spec], [dict(case, test_id="T1", specimen="痰")])[0]
    assert r_contradict["specimen"] == "尿液"
    assert r_contradict["specimen_status"] == "conflict"

    # 4. 同名项目不同标本分别保留
    d_urine = {**base_detail, "document_id": "D1", "test_id": "T-U"}
    d_sputum = {**base_detail, "document_id": "D2", "test_id": "T-S"}
    two = run(
        [d_urine, d_sputum],
        [dict(case, test_id="T-U", specimen="尿液"), dict(case, test_id="T-S", specimen="痰")],
    )
    assert {r["specimen"] for r in two} == {"尿液", "痰"}

    # 5. 跨患者、跨就诊同 test_id 隔离：表级读取直接 403 拒止，且索引构建层亦严格按三键过滤
    foreign_master = dict(institute_id="SYN-I", patient_id="OTHER-P", visit_id="OTHER-V", test_id="T1", specimen="脑脊液")
    with pytest.raises(HTTPException) as exc_info:
        run([base_detail], [foreign_master, dict(case, test_id="T1", specimen="尿液")])
    assert exc_info.value.status_code == 403
    idx = sources._build_master_specimen_index(
        [foreign_master, dict(case, test_id="T1", specimen="尿液")],
        identity=("SYN-I", "SYN-P", "SYN-V"),
    )
    assert idx["T1"]["specimens"] == {"尿液"}


def test_r2_p1_5_consult_placeholder_evidence_whitelist_and_surgery_full_doc():
    """P1-5：空白模板/待填写会诊不判正式意见；会诊卡全量引用进入取证白名单；手术截断文书可经权限校验查看完整原文。"""
    from app.services.mdt_material import draft as draft_mod
    from app.services.mdt_material import review_evidence as ev
    from tests.unit.test_mdt_export_view import material as make_export

    empty_doc = dict(document_id="C1", category="consultation", content="会诊申请：申请会诊。会诊意见：待会诊医师填写。")
    pending_doc = dict(document_id="C2", category="consultation", reply_status="pending", content="会诊意见：建议完善检查。")
    real_doc = dict(document_id="C3", category="consultation", content="会诊申请：申请会诊。会诊意见：建议复查相关指标。")
    assert not build_raw_consultations([empty_doc])[0]["has_official_opinion"]
    assert not build_raw_consultations([pending_doc])[0]["has_official_opinion"]
    assert build_raw_consultations([real_doc])[0]["has_official_opinion"]

    # 会诊卡引用白名单一致性 + 删除正文块后孤儿引用仍被拦截
    cons = build_raw_consultations(
        [dict(document_id="D1", category="consultation", content="会诊申请：申请评估。会诊意见：合成回复用于核对会诊记录。")],
        facts=[dict(document_id="D1", fact_id="F01"), dict(document_id="D1", fact_id="F02")],
    )
    content = make_export().content
    content.update(
        raw_consultations=cons,
        summary=[dict(block_id="b-s-1", text="摘要", fact_ids=["F01"])],
        labs=[],
        orders=[],
        exams=[],
        data_alerts=[],
        rule_hints=[],
    )
    visible = ev._visible_ids(content)
    assert {"F01", "F02", cons[0]["doc_ref"]} <= visible
    assert "F99" not in visible

    # 手术记录超 220 字截断摘要附带 doc_ref，且 resolve_evidence 可返回完整原文
    long_body = "术中所见：" + ("镜下完整切除病变组织并逐层止血关胸。" * 25)
    assert len(long_body) > 220
    cutoff = datetime(2026, 8, 5, 12, 0, tzinfo=TZ)
    snap = build_snapshot(
        [
            dict(
                document_id="SURG-1",
                document_type="surgery_record",
                document_title="手术记录",
                record_time="2026-08-03 15:00:00",
                content=long_body,
            )
        ],
        {"admission_datetime": "2026-08-01 08:00:00"},
        now=cutoff,
    )
    src = sources.SourceSet({"lab": "empty", "exam": "empty", "drug_order": "empty"}, [], [], [], "syn-binding")
    appendix = draft_mod.raw_clinical_appendix(src, snap, facts=[])
    assert len(appendix["surgeries"]) == 1
    surg = appendix["surgeries"][0]
    assert surg["truncated"] is True and surg["doc_ref"] == "D01" and len(surg["excerpt"]) <= 220

    case = dict(institute_id="SYN-I", patient_id="SYN-P", visit_id="SYN-V")
    prep = clues.prepare_case(identity=case, registration={}, snap=snap, sources=src, qc_result=None)
    inputs = dict(
        **case,
        mode=snap.mode,
        cutoff_time=snap.cutoff_time.isoformat(),
        anchor=snap.anchor,
        source_content_hash=prep.source_content_hash,
        source_token=context.selection_token("independent_cdm", src.binding_key, case),
        discussion_points=[],
    )
    prep.source_token = inputs["source_token"]
    ctx = context.CaseContext(prepared=prep, snapshot=snap, sources=src, nominations={}, privacy=None)
    row = {
        **case,
        "material_id": "M-SURG",
        "source_id": "independent_cdm",
        "source_binding": src.binding_key,
        "source_content_hash": prep.source_content_hash,
        "mode": snap.mode,
        "cutoff_time": snap.cutoff_time,
        "anchor_type": None,
        "anchor_record_id": None,
        "inputs_json": inputs,
        "content_json": {
            "schema_version": "mdt-v3",
            "title": {"block_id": "b-t", "text": "t", "fact_ids": []},
            "summary": [],
            "course": [],
            "diagnoses": [],
            "key_findings": [],
            "treatment": [],
            "prior_consults": [],
            "issues": [],
            "dept_focus": [],
            "extra_hints": [],
            "data_alerts": [],
            "rule_hints": [],
            "labs": [],
            "exams": [],
            "orders": [],
            "surgeries": appendix["surgeries"],
        },
        "evidence_json": {"facts": [], "structured": {}},
    }
    resolved = ev.resolve_evidence(row, ctx, ["D01", "D99"])
    assert resolved[0]["available"] is True and resolved[0]["quote"] == long_body
    assert resolved[1]["available"] is False


def test_r2_p1_6_legacy_export_no_false_read_and_stable_template_with_opinion():
    """P1-6：旧稿未阅异常禁止伪造“已阅”；旧稿增改清空 mdt_opinion 均保持九章节模板不丢失原内容。"""
    from tests.unit.test_mdt_export_view import material as make_export

    x = replace(make_export(), scene="internal")
    x.content["course"] = x.content["summary"]
    x.content["data_alerts"][0].update(text="合成异常甲", acknowledged=False, alert="A01")

    # 1. 未阅异常不得出现“已阅”
    v_unack = str(export.build_export_view(x, export.ExportOptions("text", x.revision)))
    assert "疑为记录错误 · 合成异常甲" in v_unack
    assert "已阅" not in v_unack

    # 2. 已阅异常保留“疑为记录错误，已阅”
    x_ack = replace(x, content=review_blocks.acknowledge(x.content, "A01"))
    v_ack = str(export.build_export_view(x_ack, export.ExportOptions("text", x.revision)))
    assert "疑为记录错误，已阅 · 合成异常甲" in v_ack

    # 3. 旧稿新增、修改、清空讨论意见均维持九章节模板，不丢失 3a 数据异常提示
    added = review_blocks.apply_block(x.content, block_id="b-opinion-1", action="edit", text="合成讨论决定")
    v_added = str(export.build_export_view(replace(x, content=added), export.ExportOptions("text", x.revision)))
    assert "3a  数据异常提示" in v_added
    assert "合成异常甲" in v_added
    assert "合成讨论决定" in v_added
    assert "一、患者基本情况" not in v_added

    cleared = review_blocks.apply_block(added, block_id="b-opinion-1", action="edit", text="")
    v_cleared = str(export.build_export_view(replace(x, content=cleared), export.ExportOptions("text", x.revision)))
    assert "3a  数据异常提示" in v_cleared and "合成异常甲" in v_cleared
    assert "MDT 讨论意见" not in v_cleared


def test_r3_p1_consultation_reply_status_preserved_through_snapshot():
    """R3 P1-1：会诊记录经 build_snapshot 投影后保留最小回复状态，pending/draft 不得升级为正式会诊意见，completed 正对照保留。"""
    from app.services.mdt_material import structured_projection as sp
    from app.services.mdt_material.snapshot import build_snapshot

    for status, expected in (("pending", False), ("draft", False), ("completed", True)):
        raw_doc = {
            "document_id": f"C-{status}",
            "document_type": "consultation_record",
            "category": "consultation",
            "record_time": "2026-08-03 09:00:00",
            "reply_status": status,
            "content": "会诊意见：建议完善检查。",
        }
        direct = sp.build_raw_consultations([raw_doc])
        assert len(direct) == 1 and direct[0]["has_official_opinion"] is expected

        snap = build_snapshot(
            [raw_doc],
            {"admission_datetime": "2026-08-02 08:00:00"},
            now=datetime(2026, 8, 4),
        )
        assert len(snap.documents) == 1
        assert snap.documents[0].get("reply_status") == status
        projected = sp.build_raw_consultations(snap.documents)
        assert len(projected) == 1 and projected[0]["has_official_opinion"] is expected


def test_r3_p1_specimen_conflict_consistent_across_trend_evidence_and_export():
    """R3 P1-2：主从标本冲突（specimen_status=conflict）在趋势卡、查看原文与导出中统一提示冲突，正对照仍保留真实标本。"""
    from app.services.mdt_material import review_evidence as ev, structured_projection as sp

    conflict_row = sources._lab(
        {"item_name": "培养", "result": "合成菌", "test_id": "1", "specimen": "尿液"},
        {"1": {"specimen": "痰"}},
    )
    conflict_row["fact_id"] = "L01"
    assert conflict_row.get("specimen_status") == "conflict"

    ok_row = sources._lab(
        {"item_name": "培养", "result": "合成菌", "test_id": "2", "specimen": "尿液"},
        {"2": {"specimen": "尿液"}},
    )
    ok_row["fact_id"] = "L02"
    assert not ok_row.get("specimen_status")

    trend_conflict = sp.build_lab_trend_cards([conflict_row])
    quote_conflict = ev._structured("L01", "L01", conflict_row)
    assert "培养[尿液]" not in str(trend_conflict) and "来源冲突（待核）" in str(trend_conflict)
    assert "培养[尿液]" not in str(quote_conflict) and "来源冲突（待核）" in str(quote_conflict)
    assert "合成菌" in str(trend_conflict) and "合成菌" in str(quote_conflict)

    trend_ok = sp.build_lab_trend_cards([ok_row])
    quote_ok = ev._structured("L02", "L02", ok_row)
    assert "培养[尿液]" in str(trend_ok)
    assert "培养[尿液]" in str(quote_ok)
