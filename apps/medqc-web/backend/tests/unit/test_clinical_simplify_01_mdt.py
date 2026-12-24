"""MEDQC-CLINICAL-GEN-SIMPLIFY-01 MDT 减法与职责纠偏永久回归测试。"""
from __future__ import annotations

from datetime import datetime

from app.services.mdt_material import draft as mdt_draft
from app.services.mdt_material.structured_projection import (
    _is_abnormal_lab,
    build_lab_trend_cards,
    build_prior_consult_cards,
    build_raw_consultations,
    extract_consultation_department,
)
from tests.unit import test_clinical_fix_01_mdt as base_mdt


def test_simplify01_c1_unrelated_stopped_long_order_never_promotes_other_drug(monkeypatch):
    """C1 反例（Codex PR #250）：无关药品的停嘱记录绝不改变“依诺肝素钠注射液（新开）”的状态判定。"""
    monkeypatch.setattr(base_mdt.material, "source_binding", lambda _identity: "syn-bind")
    monkeypatch.setattr(base_mdt.sources.assembly, "default_source_schema", lambda: "cdm")
    one = dict(
        **base_mdt.CASE,
        order_id="O1",
        prescribed_datetime="2025-08-16 09:00:00",
        generic_name="依诺肝素钠注射液",
        repeat_indicator="长期",
        order_status="新开",
        single_dose="4000",
        single_dose_unit="IU",
    )
    two = dict(
        one,
        order_id="O2",
        prescribed_datetime="2025-08-18 10:00:00",
        generic_name="其他药",
        repeat_indicator="长期",
        order_status="已停",
        stop_datetime="2025-08-18 11:00:00",
    )
    cutoff = base_mdt._dt("2025-08-19T20:00:00")

    def run(rows):
        tables = dict(
            labtest_item_report=[],
            exam_item_report=[],
            pathology_exam_report=[],
            inpat_drug_order=rows,
        )
        capture = dict(
            binding="syn-bind",
            identity=list(base_mdt.CASE.values()),
            schema="cdm",
            tables=tables,
            columns={k: tuple(rows[-1] if v else base_mdt.CASE) for k, v in tables.items()},
        )
        with base_mdt.material.activate(capture):
            src = base_mdt.sources.load_sources(**base_mdt.CASE, cutoff_time=cutoff)
        snap = base_mdt.build_snapshot(
            [
                dict(
                    document_id="D1",
                    document_type="daily_course_record",
                    record_time="2025-08-17 10:00:00",
                    content="患者存在轻度贫血。",
                )
            ],
            {"admission_datetime": "2025-08-06 08:00:00"},
            now=base_mdt._dt("2025-08-21T12:00:00"),
            cutoff_time=cutoff,
        )
        return next(r for r in base_mdt.rules.nominate(snap, src)["rules"] if r["rule_id"] == "R03")["timeline"][0][
            "status"
        ]

    s1, s2 = run([one]), run([one, two])
    assert s1 == s2 == "prescribed_unconfirmed"


def test_simplify01_c2_pl_and_ph_recognized_as_abnormal_and_critical():
    """C2 反例（Codex PR #250 + Case-A 血小板）：PL/PH 必须识别为异常并进入危急优先序列。"""
    assert _is_abnormal_lab({"abnormal_indicator": "PL", "value": "9"}) is True
    assert _is_abnormal_lab({"abnormal_indicator": "PH", "value": "7.2"}) is True
    assert _is_abnormal_lab({"abnormal_indicator": "L", "value": "53"}) is True

    # 模拟 Case-A 23 次血小板（7 次 PL 危急低 + 5 次 L 偏低 + 11 次正常）
    rows = []
    for i, val in enumerate([24, 9, 6, 5, 5, 17, 27], 1):
        rows.append(
            {
                "fact_id": f"L{i:02d}",
                "item_name": "血小板计数",
                "value": str(val),
                "unit": "×10^9/L",
                "abnormal_indicator": "PL",
                "report_time": f"2026-07-0{i} 08:00:00",
            }
        )
    for i, val in enumerate([53, 56, 83, 112, 124], 8):
        rows.append(
            {
                "fact_id": f"L{i:02d}",
                "item_name": "血小板计数",
                "value": str(val),
                "unit": "×10^9/L",
                "abnormal_indicator": "L",
                "report_time": f"2026-07-{i:02d} 08:00:00",
            }
        )
    for i in range(13, 24):
        rows.append(
            {
                "fact_id": f"L{i:02d}",
                "item_name": "血小板计数",
                "value": str(140 + i),
                "unit": "×10^9/L",
                "abnormal_indicator": "",
                "report_time": f"2026-07-{i:02d} 08:00:00",
            }
        )
    cards = build_lab_trend_cards(rows)
    assert len(cards) == 1
    assert cards[0]["total_test_count"] == 23
    assert cards[0]["total_abnormal_count"] == 12
    assert "共23次检测、12次异常" in cards[0]["text"]


def test_simplify01_c3_hospital_consultation_templates_and_long_opinion_preservation():
    """C3（Case-A/Case-C 院端真实会诊模板）：识别医师会诊/会诊后指示/方括号抬头，不截断 700 字营养会诊，且不误判纯申请单。"""
    docs = [
        {
            "document_id": "c-1",
            "document_type": "consultation_record",
            "dt": datetime(2026, 7, 1, 10, 0),
            "content": "普通外科张某医师会诊后指示: 考虑空腔脏器穿孔，建议立即急诊手术探查。",
        },
        {
            "document_id": "c-2",
            "document_type": "consultation_record",
            "dt": datetime(2026, 7, 2, 10, 0),
            "content": "[感染科李某副主任医师]会诊意见: 调整抗感染方案为美罗培南联合万古霉素。",
        },
        {
            "document_id": "c-3",
            "document_type": "consultation_record",
            "dt": datetime(2026, 7, 3, 10, 0),
            "content": "眼科会诊王某医师会诊: 暂予左氧氟沙星滴眼液局部抗感染治疗。",
        },
        {
            "document_id": "c-4",
            "document_type": "consultation_record",
            "consult_dept": "临床营养科",
            "dt": datetime(2026, 9, 28, 15, 0),
            "content": (
                "患者营养风险高，故请临床营养科会诊协助诊治。会诊意见："
                + "1.肠内营养支持；" * 35
                + "5.定期复评白蛋白与前白蛋白水平。"
            ),
        },
        {
            "document_id": "c-req-only",
            "document_type": "consultation_record",
            "dt": datetime(2026, 7, 4, 10, 0),
            "content": "患者反复胸闷，故请心血管内科会诊协助诊治。会诊目的：协助评估心功能。",
        },
    ]
    facts = [
        {"fact_id": f"F00{i}", "document_id": d["document_id"], "category": "会诊意见", "quote": d["content"][:40]}
        for i, d in enumerate(docs, 1)
    ]
    raw = build_raw_consultations(docs, facts=facts)
    by_id = {r["document_id"]: r for r in raw}
    assert by_id["c-1"]["status"] == "official_opinion" and by_id["c-1"]["department"] == "普通外科"
    assert by_id["c-2"]["status"] == "official_opinion" and by_id["c-2"]["department"] == "感染科"
    assert by_id["c-3"]["status"] == "official_opinion" and by_id["c-3"]["department"] == "眼科"
    assert by_id["c-4"]["status"] == "official_opinion" and by_id["c-4"]["department"] == "临床营养科"
    assert by_id["c-req-only"]["status"] == "request_only" and by_id["c-req-only"]["has_official_opinion"] is False
    assert extract_consultation_department(docs[4]) == ""

    cards, _ = build_prior_consult_cards(facts, snapshot_docs=docs)
    nutr_card = next(c for c in cards if "临床营养科" in c["text"])
    assert "5.定期复评白蛋白与前白蛋白水平" in nutr_card["text"]


def test_simplify01_c3_diagnosis_leading_punctuation_cleanup():
    """C3：确定性清理结构化/模型诊断中的前导残余标点（如 '.脓毒性休克'）。"""
    assert mdt_draft._clean_dx_display_text(".脓毒性休克") == "脓毒性休克"
    assert mdt_draft._clean_dx_display_text("1、.肺部感染；") == "肺部感染"
