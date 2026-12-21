"""MDT 结构化直出投影层单元测试（MDT-SIMPLIFY-03）。

保留全部确定性投影不变量：
- 检验趋势卡极值/中间异常/同日多点 HH:MM/单位与标本隔离/超限全量引用；
- 检查与病理报告直出卡；
- 会诊科室严格归属（排除拟请/正文转述/冲突抬头）与会诊申请过滤；
- 诊断语义签名区分（确诊/待排、现病/既往、肯定/否定）与鉴别诊断/排除项过滤；
- 回顾/相对时间解析（独立于 AI 分类、保留双侧带单位区间、绝不回落落款日）；
- 服务端 64 条证据查询上限守卫。
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.mdt_materials import router as mdt_router
from app.services.mdt_material import draft, extraction, pipeline
from app.services.mdt_material.snapshot import build_snapshot
from app.services.mdt_material.sources import SourceSet
from app.services.mdt_material.structured_projection import (
    build_diagnosis_cards,
    build_exam_cards,
    build_key_finding_cards,
    build_lab_trend_cards,
    build_prior_consult_cards,
    dx_semantic_key,
    extract_consultation_department,
    matches_structured_card_projection,
    render_lab_trend_text,
)
from app.services.mdt_material.validation import resolve_references, validate_draft

TZ = timezone(timedelta(hours=8))


def _lab(fid: str, dt_str: str, name: str, val: str, unit: str = "", abn: str = "", ref: str = "", specimen: str = ""):
    dt = datetime.fromisoformat(dt_str).replace(tzinfo=TZ)
    row = {
        "fact_id": fid,
        "record_id": f"R-{fid}",
        "source_table": "labtest_item_report",
        "item_code": name,
        "item_name": name,
        "value": val,
        "unit": unit,
        "abnormal_indicator": abn,
        "reference_range": ref,
        "report_time": dt,
        "available_at": dt,
    }
    if specimen:
        row["specimen"] = specimen
    return row


def test_lab_trend_card_preserves_intraday_valley_and_matches_projection():
    rows = [
        _lab("L01", "2026-08-03T08:00:00", "SpO2", "96", "%", "", "95-100"),
        _lab("L02", "2026-08-03T10:00:00", "SpO2", "88", "%", "L", "95-100"),
        _lab("L03", "2026-08-03T14:00:00", "SpO2", "100", "%", "", "95-100"),
    ]
    cards = build_lab_trend_cards(rows)
    assert len(cards) == 1
    card = cards[0]
    assert "08:00" in card["text"] and "10:00" in card["text"] and "14:00" in card["text"]
    assert "88%" in card["text"]
    assert card["fact_ids"] == ["L01", "L02", "L03"]

    refs = [SimpleNamespace(row=r, fact_id=r["fact_id"], available_at=r["available_at"]) for r in rows]
    assert matches_structured_card_projection(card["text"], refs, all_lab_rows=rows) is True
    assert matches_structured_card_projection("2026-08-03 SpO2 96%，100%", refs, all_lab_rows=rows) is False


def test_lab_trend_separates_different_units_and_specimens_and_handles_his_unit():
    rows = [
        _lab("L01", "2026-08-03T08:00:00", "白细胞", "12.5", "*109/L", "H", "3.5-9.5", specimen="全血"),
        _lab("L02", "2026-08-03T09:00:00", "白细胞", "12500", "/μL", "H", "", specimen="全血"),
        _lab("L03", "2026-08-03T10:00:00", "白细胞", "50", "/μL", "H", "", specimen="尿液"),
    ]
    cards = build_lab_trend_cards(rows)
    assert len(cards) == 3
    assert any("×10^9/L" in c["text"] and "[全血]" in c["text"] for c in cards)
    assert any("[尿液]" in c["text"] for c in cards)


def test_exam_card_structured_projection():
    dt = datetime(2026, 8, 3, 10, 0, tzinfo=TZ)
    exam = {
        "fact_id": "X01",
        "record_id": "E1",
        "exam_name": "胸部CT平扫",
        "conclusion": "右肺上叶结节，建议结合临床随访。",
        "report_time": dt,
        "available_at": dt,
    }
    cards = build_exam_cards([exam])
    assert len(cards) == 1
    assert "2026-08-03 胸部CT平扫：右肺上叶结节" in cards[0]["text"]
    ref = SimpleNamespace(row=exam, fact_id="X01", available_at=dt)
    assert matches_structured_card_projection(cards[0]["text"], [ref]) is True
    assert matches_structured_card_projection("2026-08-03 胸部CT平扫：未见异常", [ref]) is False


def test_r3_p1_3_lab_trend_distinguishes_total_tests_and_rejects_underreported_counts():
    rows = [
        _lab(f"L{i:02d}", f"2026-08-{i:02d}T08:00:00", "SpO2", "85" if i <= 8 else "98", "%", "L" if i <= 8 else "")
        for i in range(1, 12)
    ]
    cards = build_lab_trend_cards(rows)
    assert len(cards) == 1
    card = cards[0]
    assert card["total_test_count"] == 11
    assert card["total_abnormal_count"] == 8
    assert card["displayed_count"] == 6
    assert len(card["fact_ids"]) == 11
    assert "共11次检测、8次异常" in card["text"]

    all_refs = [SimpleNamespace(row=r, fact_id=r["fact_id"], available_at=r["available_at"]) for r in rows]
    assert matches_structured_card_projection(card["text"], all_refs, all_lab_rows=rows) is True
    # 缺失任意异常点或正常点引用均不可通过直出投影校验。
    assert matches_structured_card_projection(card["text"], all_refs[:10], all_lab_rows=rows) is False


def test_consultation_department_attribution_isolated_and_counterexamples():
    # 明确实际会诊科室
    doc_ok = {
        "document_id": "C1",
        "category": "consultation",
        "document_type": "consultation_record",
        "content": "神经内科会诊记录：患者右侧肢体无力。会诊意见：建议完善头颅MRI，必要时请心内科会诊。",
    }
    assert extract_consultation_department(doc_ok) == "神经内科"

    # 仅含拟请他科，不含实际会诊抬头 -> 返回空串，绝不误归科室
    doc_req = {
        "document_id": "C2",
        "category": "consultation",
        "document_type": "consultation_record",
        "content": "拟请呼吸内科会诊协助诊治。",
    }
    assert extract_consultation_department(doc_req) == ""

    # 结构化字段与抬头互相矛盾 -> 返回空串
    doc_conflict = {
        "document_id": "C3",
        "category": "consultation",
        "document_type": "consultation_record",
        "consult_dept": "心内科",
        "content": "呼吸内科会诊记录：会诊意见：继续抗感染。",
    }
    assert extract_consultation_department(doc_conflict) == ""


def test_compound_diagnoses_coverage_and_semantic_distinction():
    assert dx_semantic_key("高血压病") != dx_semantic_key("高血压病？")
    assert dx_semantic_key("高血压病") != dx_semantic_key("既往高血压病史")
    assert dx_semantic_key("冠心病") != dx_semantic_key("否认冠心病")
    facts = [
        {"fact_id": "F01", "category": "诊断", "quote": "1、右肺腺癌；2、高血压病2级；3、肺栓塞待排"},
        {"fact_id": "F02", "category": "诊断", "quote": "鉴别诊断：肺炎常见于发热咳嗽，暂不考虑"},
    ]
    cards, _ = build_diagnosis_cards(facts)
    texts = [c["text"] for c in cards]
    assert texts == ["右肺腺癌", "高血压病2级", "肺栓塞待排"]


def test_r4_p1_1_relative_time_fallback_principle_and_complete_phrase():
    adm = datetime(2026, 7, 15, 8, 0)
    doc_day = date(2026, 7, 17)
    for quote, expected_date, expected_rel in (
        ("入院前3天开始服药", "2026-07-12", "入院前3天"),
        ("入院前1周开始服药", "", "入院前1周"),
        ("入院前3天余开始服药", "", "入院前3天余"),
        ("入院第2天左右开始服药", "", "入院第2天左右"),
        ("入院前约 3 天开始服药", "", "入院前约 3 天"),
        ("入院前1个星期开始服药", "", "入院前1个星期"),
        ("入院前 3 至 5 天开始服药", "", "入院前 3 至 5 天"),
        ("入院前3天至5天开始服药", "", "入院前3天至5天"),
        ("入院前3天左右开始服药", "", "入院前3天左右"),
    ):
        for cat in ("治疗用药", "诊断", "会诊意见", "其他"):
            got = extraction._resolve_fact_time_info(doc_day, quote, 0, quote, cat, adm)
            assert got["date"] == expected_date, (quote, cat, got)
            assert got["relative_time"] == expected_rel, (quote, cat, got)


def test_r4_p1_2_server_evidence_query_limit_preserved():
    from app.core.security import get_current_user

    app = FastAPI()
    app.include_router(mdt_router)
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": "u1",
        "username": "doc1",
        "role": "doctor",
        "department": "胸外科",
    }
    client = TestClient(app)
    ids_65 = ",".join(f"L{i:02d}" for i in range(1, 66))
    resp = client.get(
        "/api/v1/mdt-materials/M1/evidence",
        params={"institute_id": "I1", "patient_id": "P1", "visit_id": "V1", "fact_ids": ids_65},
    )
    assert resp.status_code == 422


def test_pipeline_card_id_selection_and_expansion_in_single_draft(monkeypatch):
    dt = datetime(2026, 8, 3, 10, 0, tzinfo=TZ)
    docs = [
        {
            "document_id": "D1",
            "document_type": "daily_course_record",
            "record_time": "2026-08-03 10:00:00",
            "content": "患者因咳嗽入院，拟评估右肺结节。",
        }
    ]
    snap = build_snapshot(docs, {"admission_datetime": "2026-08-02 08:00:00"}, now=datetime(2026, 8, 4))
    src = SourceSet(
        {"lab": "available", "exam": "available", "drug_order": "empty"},
        labs=[_lab("L01", "2026-08-03T08:00:00", "CRP", "45.2", "mg/L", "H", "0-10", specimen="血清")],
        exams=[
            {
                "record_id": "E1",
                "source_table": "exam_item_report",
                "exam_name": "胸部CT",
                "conclusion": "右肺上叶结节",
                "report_time": dt,
                "available_at": dt,
            }
        ],
        orders=[],
        binding_key="syn",
    )
    facts = [{"fact_id": "F001", "document_id": "D1", "quote": "患者因咳嗽入院", "category": "病史"}]
    prepared = SimpleNamespace(department="呼吸内科", warnings=[], gaps=SimpleNamespace(qc=[], department_checklist=[]))
    inputs = {
        "discussion_points": [{"text": "右肺结节下一步处理？", "origin": "doctor"}],
        "departments": ["呼吸内科"],
        "length": "standard",
        "scene": "internal",
    }
    calls = []

    async def gateway(stage, payload, identity, *, client, thinking=False, stats=None):
        calls.append(stage)
        return {
            "title": {"text": "右肺上叶结节待查", "fact_ids": ["XT01"]},
            "summary": [{"text": "患者因咳嗽入院，胸部CT示右肺上叶结节。", "fact_ids": ["F001", "XT01"], "inferred": True}],
            "course": [{"text": "2026-08-03 胸部CT示右肺上叶结节。", "fact_ids": ["XT01"], "inferred": False}],
            "key_findings": [{"card_id": "LT01"}, {"card_id": "XT01"}],
            "issues": [
                {
                    "point_index": 1,
                    "conflict": {"text": "右肺结节性质待明确", "fact_ids": ["XT01"], "inferred": True},
                    "evidence": [{"card_id": "XT01"}, {"card_id": "LT01"}],
                    "ask_departments": ["呼吸内科"],
                }
            ],
            "dept_focus": [{"dept": "呼吸内科", "items": [{"check": "胸部影像", "card_id": "XT01"}]}],
        }

    monkeypatch.setattr(pipeline, "call_json", gateway)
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
        )
    )
    assert calls == ["draft"]
    content = out["content_json"]
    assert content["title"]["fact_ids"] == ["X01"]
    assert "[血清]" in content["key_findings"][0]["text"]
    assert content["key_findings"][0]["fact_ids"] == ["L01"]
    assert content["issues"][0]["evidence"][0]["fact_ids"] == ["X01"]
    assert content["dept_focus"][0]["items"][0]["fact_ids"] == ["X01"]
    assert all("review_status" not in b for b in content["key_findings"])
