"""PR #211 按函数审计后最小有效继承回归测试（零语义正则、零药物黑名单）。"""
from __future__ import annotations

from datetime import datetime

from app.services import ward_round_briefing as ward
from app.services.discharge_record_gen.draft import (
    _check_discharge_medication_frequency_risk,
    prepare,
)
from app.services.discharge_record_gen.qwen import build_flash_c_payload
from app.services.discharge_record_gen.sources import Material
from app.services.discharge_record_gen.timeline import verify_advice_items
from app.services.ward_round_briefing.ai_briefing import build_ai_source_pack


def test_pr211_non_oncology_without_pathology_submission_omits_pathology_hint():
    mat = Material(
        identity={"institute_id": "H1", "patient_id": "P1", "visit_id": "V1"},
        binding="independent_cdm",
        registration={
            "admission_datetime": datetime(2026, 2, 1, 8, 0),
            "discharge_datetime": datetime(2026, 2, 6, 10, 0),
            "admission_dept_name": "心内科",
            "discharge_dept_name": "心内科",
        },
        frontpage={},
        admission_anchor=None,
        diagnoses=[
            {"diagnosis_type": "入院诊断", "diagnosis_name": "急性前壁心肌梗死", "diagnosis_no": "1"},
            {
                "diagnosis_type": "出院主要诊断",
                "diagnosis_name": "急性前壁心肌梗死",
                "diagnosis_no": "1",
                "diagnosis_time": datetime(2026, 2, 8, 9, 0),
            },
        ],
        admission_sources=[],
        documents=[
            {
                "document_id": "adm-1",
                "document_type": "admission_record",
                "document_title": "入院记录",
                "record_time": datetime(2026, 2, 1, 9, 0),
                "content": "主诉：胸痛3小时。查体平稳。",
            }
        ],
        prescriptions={"availability_status": "unavailable", "prescriptions": [], "_draft_rows": ([], [])},
    )
    draft = prepare(mat)
    assert draft.has_pathology_submission is False
    payload = build_flash_c_payload(mat, draft, identities=(), patient_names=(), staff_names=())
    assert "病理回报状态" not in payload


def test_pr211_oral_stat_frequency_warns_non_blocking_without_blocking_review():
    rx_st = {
        "availability_status": "available",
        "prescriptions": [
            {
                "items": [
                    {"drug_name": "(JC)富马酸比索洛尔片(5mg*14片)", "route": "口服", "frequency": "St"},
                    {"drug_name": "(拜)阿司匹林肠溶片(100mg*30片)", "route": "口服", "frequency": "Qd"},
                ]
            }
        ],
    }
    risks = _check_discharge_medication_frequency_risk(rx_st)
    assert len(risks) == 1
    assert "富马酸比索洛尔片" in risks[0] and "St" in risks[0]


def test_pr211_adjacent_affirmative_advice_clauses_allowed():
    chk = verify_advice_items(
        "注意休息，低脂饮食。继续口服药物治疗（合成胶囊4粒 po tid，连服1周）。门诊我科随访。",
        [{"quote": "嘱：注意休息，低脂饮食，继续口服药物治疗（合成胶囊4粒 po tid，连服1周），门诊我科随访。"}],
    )
    assert len(chk["verified_items"]) == 3
    assert chk["unverified_items"] == []


def test_pr211_rejected_drug_blacklist_never_hides_ward_naloxone(monkeypatch):
    """明确拒绝 #211 硬编码药物黑名单：即使住院期间已完成手术/内镜，病房开立纳洛酮等抢救逆转药也不得被静默隐藏。"""
    t_adm = datetime(2026, 7, 1, 8, 0, 0)
    t_prev = datetime(2026, 7, 2, 8, 0, 0)
    t_now = datetime(2026, 7, 3, 9, 0, 0)
    fake_rows = {
        "inpat_registration": [{"admission_datetime": t_adm}],
        "senior_course_record": [
            {
                "document_id": "sr-1",
                "document_title": "上级医师查房记录",
                "round_datetime": t_prev,
                "submit_datetime": t_prev,
                "update_time": t_prev,
                "record_content": "已完成支气管镜活检，术后回病房观察。",
            }
        ],
        "surgery_record": [
            {
                "document_id": "surg-1",
                "document_title": "手术记录",
                "surgery_name": "支气管镜活检术",
                "surgery_begin_time": datetime(2026, 7, 1, 14, 0, 0),
                "record_time": datetime(2026, 7, 1, 15, 0, 0),
                "submit_datetime": datetime(2026, 7, 1, 15, 0, 0),
                "update_time": datetime(2026, 7, 1, 15, 0, 0),
            }
        ],
        "inpat_drug_order": [
            {
                "order_id": "ord-naloxone",
                "order_name": "盐酸纳洛酮注射液(0.4mg)",
                "order_status": "新开",
                "prescribed_datetime": datetime(2026, 7, 3, 2, 0, 0),
                "submit_datetime": datetime(2026, 7, 3, 2, 1, 0),
                "update_time": datetime(2026, 7, 3, 2, 2, 0),
            }
        ],
    }
    monkeypatch.setattr(ward, "load_rows", lambda _case: (fake_rows, []))
    ctx = ward.build_brief_context(("ORG-1", "P-1", "V-1"), "round", now=t_now)
    pack, _ = build_ai_source_pack(ctx)
    names = [item["name"] for item in pack["key_orders_not_yet_proven_executed"]]
    assert any("纳洛酮" in n for n in names)
