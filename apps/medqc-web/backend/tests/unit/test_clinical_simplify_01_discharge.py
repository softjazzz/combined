"""MEDQC-CLINICAL-GEN-SIMPLIFY-01 出院记录减法与职责纠偏永久回归测试。"""
from __future__ import annotations

from datetime import date, datetime

from app.services.discharge_record_gen import draft as draft_mod
from app.services.discharge_record_gen import facts as facts_mod
from app.services.discharge_record_gen import timeline
from tests.unit import test_clinical_fix_01_discharge as base_dis


def test_simplify01_b1_planned_transfer_narrative_never_guessed_without_blacklist():
    """B1 反例（Codex PR #250）：删除自然语言转科正则后，含“2026-06-04拟转出ICU”的补录转科文书绝不被误锚到 2026-06-04。"""
    assert not hasattr(facts_mod, "_TRANSFER_NARRATIVE_TIME_RE")
    mat = base_dis._make_material()
    mat.documents.append(
        base_dis._doc(
            "transfer_out_record",
            "2026-06-06 10:00:00",
            "2026-06-04拟转出ICU。2026-06-05病情稳定后转出ICU。",
            record_time_source="source_submit_time",
            submit_datetime="2026-06-06 10:00:00",
        )
    )
    tx = [
        (f["event"], f["time"], f["quote"])
        for f in draft_mod.prepare(mat).facts
        if f.get("document_type") == "transfer_out_record"
    ]
    assert all("2026-06-04" not in item[1] for item in tx)
    assert tx == []


def test_simplify01_b1_clock_in_bounds_distinguishes_date_and_datetime():
    """B1（Codex Standards #2）：统一后的 _clock_in_bounds 正确区分 date 与 datetime 上下界。"""
    upper = datetime(2026, 7, 3, 8, 17, 6)
    lower = date(2026, 6, 28)
    assert facts_mod._clock_in_bounds(date(2026, 7, 3), lower_date=lower, upper_bound=upper) is True
    assert facts_mod._clock_in_bounds(date(2026, 7, 4), lower_date=lower, upper_bound=upper) is False
    assert facts_mod._clock_in_bounds(datetime(2026, 7, 3, 8, 17, 6), lower_date=lower, upper_bound=upper) is True
    assert facts_mod._clock_in_bounds(datetime(2026, 7, 3, 8, 17, 7), lower_date=lower, upper_bound=upper) is False
    assert facts_mod._clock_in_bounds(date(2026, 6, 27), lower_date=lower, upper_bound=upper) is False


def test_simplify01_b2_post_cutoff_admission_diagnosis_excluded_from_candidates():
    """B2 反例（Codex PR #250）：当存在文书入院诊断候选时，回退诊断对照严格使用 in_window_diagnoses，禁止晚录诊断混入。"""
    mat = base_dis._make_material()
    mat.admission_sources.append(
        dict(
            document_id=mat.documents[0]["document_id"],
            document_type="admission_record",
            diagnosis_type="初步诊断",
            diagnosis_no="1",
            diagnosis_name="支气管炎",
        )
    )
    mat.diagnoses.append(
        dict(
            mat.diagnoses[0],
            diagnosis_type="入院诊断",
            diagnosis_name="晚录诊断",
            diagnosis_time="2026-06-15 09:00:00",
        )
    )
    dr = draft_mod.prepare(mat)
    assert dr.direct["admission_dx"][0] == "支气管炎"
    assert not any("晚录诊断" in item["text"] for item in dr.meta["verification"]["diagnoses"])
    assert dr.meta["verification"]["late_diagnosis"] is True


def test_simplify01_b4_inpatient_mode_preserves_draft_honesty_without_inventing_discharge():
    """B4（Case-C 在院拟出院）：无出院时间的在院病例保持 mode=inpatient，不伪造出院时间或过时出院现状/医嘱。"""
    mat = base_dis._make_material(
        reg={
            "name": "合成在院患者",
            "admission_datetime": "2026-09-25 10:00:00",
            "discharge_datetime": None,
            "admission_dept_name": "心血管内科",
        },
        frontpage={},
        documents=[
            base_dis._doc("admission_record", "2026-09-25 11:00:00", "主诉：反复胸闷心悸2月。"),
            base_dis._doc(
                "senior_course_record",
                "2026-10-02 17:00:00",
                "目前一般情况平稳，症状好转。出院后1周心内科门诊复查动态心电图，不适随诊。",
            ),
        ],
    )
    dr = draft_mod.prepare(mat)
    assert dr.meta["mode"] == "inpatient"
    assert dr.meta["discharge"] == ""
    assert dr.meta["verification"]["advice_admission"]["admitted"] is False


def test_simplify01_b3_no_synthetic_clinic_synonym_rewrite():
    """B3：移除“门诊复查/门诊复诊/门诊随访”合成同义词改写，仅保留最小医护姓名脱敏剥离。"""
    original = "复查血常规（出院后一周，合成甲医师门诊）"
    cand = [{"quote": original}]
    # 最小去名剥离后仍通过
    ok = timeline.verify_advice_items("复查血常规（出院后一周，门诊）", cand, staff_names=["合成甲"])
    assert ok["verified_items"] == ["复查血常规（出院后一周，门诊）"]
    # 未在原文出现的合成词“门诊随访”不再被程序合成放行
    rewritten = timeline.verify_advice_items("复查血常规（出院后一周，门诊随访）", cand, staff_names=["合成甲"])
    assert rewritten["verified_items"] == []
