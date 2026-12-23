"""分来源材料覆盖预检（coverage.py）与草稿态 L1/L2 质控引擎（draft_qc.py）单元测试。

覆盖 PRD V1.1 AC-01、AC-02、AC-10 及 Codex 复核指定的全部实证场景。
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.services.discharge_record_gen.coverage import (
    COVERAGE_STATUS_LABELS,
    SOURCE_ORDER,
    build_material_coverage,
)
from app.services.discharge_record_gen.draft import prepare
from app.services.discharge_record_gen.draft_qc import evaluate_draft_qc
from app.services.discharge_record_gen.sources import Material
from app.services.discharge_record_gen.verification import preflight

KEY = {"institute_id": "UNIT-A", "patient_id": "PAT-9001", "visit_id": "VIS-9001"}


def _doc(kind: str, day: int, text: str, **extra: Any) -> dict[str, Any]:
    return {
        "doc_type": kind,
        "document_id": f"{kind}-{day}",
        "record_time": f"2026-03-{day:02d} 10:00:00",
        "document_title": f"合成{kind}",
        "content": text,
        **extra,
    }


def _active_rx(drug_name: str = "阿司匹林肠溶片", dose: str = "100", display: str = "100 mg",
               route: str = "口服", frequency: str = "每日一次", rx_id: str = "rx-1",
               item_id: str = "item-1", day: int = 6) -> dict[str, Any]:
    return {
        "availability_status": "available",
        "_draft_rows": (
            [{
                **KEY,
                "prescription_id": rx_id,
                "order_status": "执行",
                "order_type": "出院带药",
                "prescribed_time": f"2026-03-{day:02d} 08:30:00",
                "reviewed_time": f"2026-03-{day:02d} 09:00:00",
            }],
            [{**KEY, "prescription_id": rx_id, "prescription_item_id": item_id}],
        ),
        "prescriptions": [{
            "prescription_id": rx_id,
            "items": [{
                "drug_name": drug_name,
                "generic_name": drug_name,
                "single_dose": dose,
                "single_dose_display": display,
                "route": route,
                "frequency": frequency,
            }],
        }],
    }


def _make_payload(draft, values: dict[str, str], *, medication_decision: str = "verify", none_reason: str = ""):
    return SimpleNamespace(
        version=draft.meta["version"],
        values=values,
        medication_decision=medication_decision,
        none_reason=none_reason,
    )


def _base_replay_material(
    *,
    diagnoses: list[dict[str, Any]] | None = None,
    documents: list[dict[str, Any]] | None = None,
    prescriptions: dict[str, Any] | None = None,
    discharge_datetime: str | None = "2026-03-06 11:00:00",
) -> Material:
    reg: dict[str, Any] = {
        "name": "测试患者",
        "admission_datetime": "2026-03-01 09:00:00",
        "admission_dept_name": "胸外科",
    }
    if discharge_datetime is not None:
        reg["discharge_datetime"] = discharge_datetime
    dx = diagnoses if diagnoses is not None else [
        {"diagnosis_type": "入院诊断", "diagnosis_name": "右肺占位", "diagnosis_no": "1"},
        {"diagnosis_type": "出院主要诊断", "diagnosis_name": "右肺腺癌", "diagnosis_code": "C34.9", "diagnosis_no": "1"},
    ]
    docs = documents if documents is not None else [
        _doc("admission_record", 1, "主诉：咳嗽2周。现病史：入院查胸部CT示右肺结节。"),
        _doc("daily_course_record", 2, "完善术前检查，给予抗感染及对症支持治疗，体温正常。"),
        _doc("surgery_record", 3, "全麻下行胸腔镜下右肺上叶切除术，术程顺利，出血少。"),
        _doc("senior_course_record", 6, "上级医师查房示病情平稳好转，同意出院。出院后2周肿瘤科门诊复查并评估后续化疗治疗。",
             submit_datetime="2026-03-06 10:00:00", last_modified_datetime="2026-03-06 10:05:00"),
    ]
    rx = prescriptions if prescriptions is not None else _active_rx()
    return Material(KEY, reg, {}, dx, docs, rx)


def _source_map(coverage: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["source_key"]: item for item in coverage["sources"]}


# ---------------------------------------------------------------------------
# 1. AC-01: 分来源 7 态覆盖预检（诊断覆盖未知绝不因已出院标绿；病理空且无送检绝不标已送检待回报）
# ---------------------------------------------------------------------------


def test_ac01_coverage_schema_refresh_modes_and_seven_sources():
    mat = _base_replay_material()
    draft = prepare(mat)
    cov = build_material_coverage(mat, draft)

    assert cov["refresh_mode"] == "cdm_reread"
    assert cov["his_live_sync"]["enabled"] is False
    assert cov["his_live_sync"]["status"] == "pending_field_validation"
    assert "模拟" in cov["his_live_sync"]["label"]
    assert cov["refreshed_at"]
    assert "inpatient_mode_notice" in cov and cov["inpatient_mode_notice"]
    assert [s["source_key"] for s in cov["sources"]] == [k for k, _ in SOURCE_ORDER]
    for s in cov["sources"]:
        assert s["status"] in COVERAGE_STATUS_LABELS
        assert s["status_label"] == COVERAGE_STATUS_LABELS[s["status"]]


def test_ac01_discharged_without_discharge_dx_is_unknown_coverage_never_green():
    # 已出院（replay 模式），但未取得结构化出院诊断 -> 绝不可因“已出院”标 available！
    mat = _base_replay_material(
        diagnoses=[{"diagnosis_type": "入院诊断", "diagnosis_name": "社区获得性肺炎", "diagnosis_no": "1"}],
        discharge_datetime="2026-03-06 11:00:00",
    )
    draft = prepare(mat)
    assert draft.meta["mode"] == "replay"

    cov = build_material_coverage(mat, draft)
    dx_src = _source_map(cov)["diagnoses"]
    assert dx_src["status"] == "unknown_coverage"
    assert "迟到新增" in dx_src["basis"] or "同键修订" in dx_src["basis"]
    assert "未取得" in dx_src["basis"]


def test_ac01_pathology_empty_without_sampling_basis_never_pending_report():
    # 病理表为空，且手术/病程中没有任何病理送检依据（甚至明确写明“未送病理”）
    mat = _base_replay_material(
        diagnoses=[{"diagnosis_type": "出院主要诊断", "diagnosis_name": "肺炎", "diagnosis_no": "1"}],
        documents=[
            _doc("admission_record", 1, "主诉：发热咳嗽3天。"),
            _doc("daily_course_record", 2, "抗感染治疗后体温下降，未送病理检查，拟观察后出院。"),
            _doc("senior_course_record", 5, "上级医师查房同意出院。"),
        ],
    )
    draft = prepare(mat)
    cov = build_material_coverage(mat, draft)
    path_src = _source_map(cov)["pathology_reports"]
    assert path_src["status"] in {"empty_confirmed", "unknown_coverage"}
    assert path_src["status"] != "pending_report"
    assert "已送检待回报" not in path_src["status_label"]


def test_ac01_pathology_empty_without_any_clinical_docs_is_unknown_coverage_not_pending():
    mat = _base_replay_material(
        diagnoses=[{"diagnosis_type": "出院主要诊断", "diagnosis_name": "肺炎", "diagnosis_no": "1"}],
        documents=[_doc("admission_record", 1, "主诉：发热3天。")],
    )
    draft = prepare(mat)
    cov = build_material_coverage(mat, draft)
    path_src = _source_map(cov)["pathology_reports"]
    assert path_src["status"] == "unknown_coverage"
    assert path_src["status"] != "pending_report"


@pytest.mark.parametrize(
    "extra_doc,expected_basis_kw",
    [
        (_doc("pathology_exam_master", 3, "病理送检申请单：右肺肿物"), "pathology_exam_master"),
        (_doc("pathology_exam_report", 4, "", raw={"specimen_name": "右肺上叶", "diagnosis": "", "microscope_findings": ""}), "空诊断行"),
        (_doc("surgery_record", 3, "行右肺上叶切除术，术中切除肿物送病理检查。"), "送病理"),
    ],
)
def test_ac01_pathology_pending_report_only_with_explicit_basis(extra_doc, expected_basis_kw):
    mat = _base_replay_material(
        documents=[
            _doc("admission_record", 1, "主诉：咳嗽2周。"),
            _doc("daily_course_record", 2, "完善术前准备。"),
            extra_doc,
        ],
    )
    draft = prepare(mat)
    cov = build_material_coverage(mat, draft)
    path_src = _source_map(cov)["pathology_reports"]
    assert path_src["status"] == "pending_report"
    assert path_src["status_label"] == "已送检待回报"
    assert expected_basis_kw in path_src["basis"]


def test_ac01_pathology_formal_report_is_available():
    mat = _base_replay_material(
        documents=[
            _doc("admission_record", 1, "主诉：咳嗽2周。"),
            _doc("pathology_exam_report", 5, "病理诊断：右肺上叶浸润性腺癌。",
                 raw={"diagnosis": "右肺上叶浸润性腺癌"}),
        ],
    )
    draft = prepare(mat)
    cov = build_material_coverage(mat, draft)
    path_src = _source_map(cov)["pathology_reports"]
    assert path_src["status"] == "available"
    assert path_src["count"] == 1


# ---------------------------------------------------------------------------
# 2. AC-02: 处方查询失败 vs 确无带药 vs 截断未知 vs 有效处方 四态严格分流
# ---------------------------------------------------------------------------


def test_ac02_prescription_four_states_routing():
    # (1) 有效处方 -> available
    mat_ok = _base_replay_material(prescriptions=_active_rx())
    cov_ok = build_material_coverage(mat_ok, prepare(mat_ok))
    assert _source_map(cov_ok)["discharge_prescriptions"]["status"] == "available"

    # (2) 确无带药（通过 verification.py 核验为空）-> empty_confirmed
    mat_empty = _base_replay_material(prescriptions={"availability_status": "empty", "_draft_rows": ([], [])})
    draft_empty = prepare(mat_empty)
    assert draft_empty.meta["verification"]["prescription"] == "empty"
    cov_empty = build_material_coverage(mat_empty, draft_empty)
    assert _source_map(cov_empty)["discharge_prescriptions"]["status"] == "empty_confirmed"

    # (3) 处方查询失败（如 503 返回 unavailable 或 query_failed）-> query_failed，绝不误作 empty_confirmed
    mat_fail = _base_replay_material(prescriptions={"availability_status": "unavailable"})
    draft_fail = prepare(mat_fail)
    assert draft_fail.meta["verification"]["prescription"] == "unavailable"
    cov_fail = build_material_coverage(mat_fail, draft_fail)
    rx_fail_src = _source_map(cov_fail)["discharge_prescriptions"]
    assert rx_fail_src["status"] == "query_failed"
    assert "不可据此确认无出院带药" in rx_fail_src["basis"]

    # (4) 处方截断/不完整 -> unknown_coverage，且 draft_qc 归入 evidence_insufficient + 保留 L1 must_fix
    mat_trunc = _base_replay_material(prescriptions={"availability_status": "incomplete", "is_truncated": True})
    draft_trunc = prepare(mat_trunc)
    cov_trunc = build_material_coverage(mat_trunc, draft_trunc)
    assert _source_map(cov_trunc)["discharge_prescriptions"]["status"] == "unknown_coverage"

    # draft_qc 在查询失败时绝不能将 08-01-02 放入 passed_rules
    vals = {
        "admission_dx": "右肺占位",
        "entry": "主诉：咳嗽2周。",
        "course": "住院期间予抗感染及对症支持治疗，2026-03-03 全麻下行胸腔镜下右肺上叶切除术，术后恢复平稳好转。",
        "discharge_dx": "右肺腺癌",
        "condition": "一般情况平稳，病情好转。",
        "advice": "出院后2周肿瘤科门诊复查并评估后续化疗治疗。",
        "medication": "无出院带药",
    }
    pf_fail = preflight(draft_fail, _make_payload(draft_fail, vals, medication_decision="none", none_reason="未开具"), "doc-1")
    qc_fail = evaluate_draft_qc(mat_fail, draft_fail, vals, pf_fail)
    assert any(item["rule_id"] == "LX0609-08-01-02" for item in qc_fail["must_fix"])
    assert any(
        item["rule_id"] == "LX0609-08-01-02" and item["sub_status"] == "evidence_insufficient"
        for item in qc_fail["notice_or_unassessed"]
    )
    assert all(p["rule_id"] != "LX0609-08-01-02" for p in qc_fail["passed_rules"])


# ---------------------------------------------------------------------------
# 3. Codex 实证用例：冻结 discharge_record 合规，但当前编辑草稿 values 删去关键内容 -> 必检出，补齐后通过！
# ---------------------------------------------------------------------------


def test_codex_live_draft_consumption_not_frozen_discharge_record():
    """核心实证：冻结原文 discharge_record 完整合规，但当前编辑草稿删去肿瘤计划/手术事件/处方药 -> 必检出；补齐后通过。"""
    frozen_compliant_discharge = _doc(
        "discharge_record",
        6,
        (
            "诊疗经过：2026-03-02 予抗感染支持治疗；2026-03-03 全麻下行胸腔镜下右肺上叶切除术，术后恢复好转。"
            "出院医嘱：2周后肿瘤科门诊随访复查并制定后续化疗治疗方案。"
            "出院带药：阿司匹林肠溶片，100 mg，口服，每日一次。"
        ),
    )
    mat = _base_replay_material(
        documents=[
            _doc("admission_record", 1, "主诉：咳嗽2周。现病史：胸部CT示右肺结节。"),
            _doc("daily_course_record", 2, "给予抗感染及对症支持治疗，体温正常。"),
            _doc("surgery_record", 3, "全麻下行胸腔镜下右肺上叶切除术，术程顺利。"),
            _doc("senior_course_record", 6, "上级医师查房示病情好转，同意出院。2周后肿瘤科门诊复查并评估后续化疗治疗。",
                 submit_datetime="2026-03-06 10:00:00", last_modified_datetime="2026-03-06 10:05:00"),
            frozen_compliant_discharge,
        ],
        prescriptions=_active_rx(),
    )
    draft = prepare(mat)

    compliant_values = {
        "admission_dx": "右肺占位",
        "entry": "主诉：咳嗽2周。胸部CT示右肺结节。",
        "course": "住院期间予抗感染及对症支持治疗，2026-03-03 全麻下行胸腔镜下右肺上叶切除术，术后体温平稳，病情好转。",
        "discharge_dx": "右肺腺癌",
        "condition": "一般情况平稳，切口愈合良好，病情好转。",
        "advice": "2周后肿瘤科门诊复查并评估后续化疗治疗。",
        "medication": "阿司匹林肠溶片，100 mg，口服，每日一次",
    }

    # --- A. 删去肿瘤后续治疗计划 -> 08-01-04 必须检出 ---
    vals_no_oncology = {**compliant_values, "advice": "注意休息，不适随诊。"}
    pf_a = preflight(draft, _make_payload(draft, vals_no_oncology), "doc-1")
    qc_a = evaluate_draft_qc(mat, draft, vals_no_oncology, pf_a)
    assert any(item["rule_id"] == "LX0609-08-01-04" for item in qc_a["must_fix"])
    assert all(p["rule_id"] != "LX0609-08-01-04" for p in qc_a["passed_rules"])

    # --- B. 删去手术事件 -> 08-01-05 必须检出 ---
    vals_no_surgery = {**compliant_values, "course": "住院期间予抗感染及对症支持治疗，体温逐渐平稳好转。"}
    pf_b = preflight(draft, _make_payload(draft, vals_no_surgery), "doc-1")
    qc_b = evaluate_draft_qc(mat, draft, vals_no_surgery, pf_b)
    assert any(item["rule_id"] == "LX0609-08-01-05" for item in qc_b["must_fix"])
    assert all(p["rule_id"] != "LX0609-08-01-05" for p in qc_b["passed_rules"])

    # --- C. 删去有效处方药 -> 08-01-02 必须检出（即使故意传入空的 preflight_result，L2 依然直接消费 values 检出） ---
    vals_no_med = {**compliant_values, "medication": "氯吡格雷片，75 mg，口服，每日一次"}
    qc_c = evaluate_draft_qc(mat, draft, vals_no_med, {"issues": [], "pending": [], "tasks": {}})
    med_must_fix = [item for item in qc_c["must_fix"] if item["rule_id"] == "LX0609-08-01-02"]
    assert med_must_fix
    assert any("阿司匹林肠溶片" in item["message"] for item in med_must_fix)
    assert all(p["rule_id"] != "LX0609-08-01-02" for p in qc_c["passed_rules"])

    # --- D. 草稿全部补齐 -> 08-01-02 / 08-01-04 / 08-01-05 全部进入 passed_rules 且指纹随草稿变化 ---
    pf_ok = preflight(draft, _make_payload(draft, compliant_values), "doc-1")
    qc_ok = evaluate_draft_qc(mat, draft, compliant_values, pf_ok)
    assert qc_ok["must_fix"] == []
    passed_ids = {p["rule_id"] for p in qc_ok["passed_rules"]}
    assert {"LX0609-08-01-02", "LX0609-08-01-04", "LX0609-08-01-05"}.issubset(passed_ids)
    assert qc_ok["draft_consumed_fingerprint"] != qc_a["draft_consumed_fingerprint"]
    assert qc_ok["draft_consumed_fingerprint"] != qc_b["draft_consumed_fingerprint"]
    assert qc_ok["draft_consumed_fingerprint"] != qc_c["draft_consumed_fingerprint"]


# ---------------------------------------------------------------------------
# 4. AC-10: 在院拟出院 not_at_eval_point 与模型执行失败 execution_failed 分开展示且均不计入 passed_rules
# ---------------------------------------------------------------------------


def test_ac10_inpatient_not_at_eval_point_and_model_execution_failed_never_passed():
    mat = _base_replay_material(discharge_datetime=None)  # 在院拟出院模式
    draft = prepare(mat)
    assert draft.meta["mode"] == "inpatient"

    vals = {
        "admission_dx": "右肺占位",
        "entry": "主诉：咳嗽2周。",
        "course": "予抗感染治疗，2026-03-03 全麻下行胸腔镜下右肺上叶切除术，术后恢复平稳好转。",
        "discharge_dx": "右肺腺癌",
        "condition": "一般情况平稳，病情好转。",
        "advice": "2周后肿瘤科门诊复查并评估后续化疗治疗。",
        "medication": "阿司匹林肠溶片，100 mg，口服，每日一次",
    }

    def failing_model_runner(**kwargs):
        raise TimeoutError("L2 semantic model timed out")

    pf = preflight(draft, _make_payload(draft, vals), "doc-1")
    qc = evaluate_draft_qc(mat, draft, vals, pf, l2_model_runner=failing_model_runner)

    notices = {(n["rule_id"], n["sub_status"]): n for n in qc["notice_or_unassessed"]}
    # 在院拟出院：08-01-01 / 08-02-01 / 08-02-02 必须为 not_at_eval_point，绝不用拟出院日期替代
    assert ("LX0609-08-01-01", "not_at_eval_point") in notices
    assert ("LX0609-08-02-01", "not_at_eval_point") in notices
    assert ("LX0609-08-02-02", "not_at_eval_point") in notices
    # 08-01-03 必须保持 paused
    assert ("LX0609-08-01-03", "paused") in notices
    # 模型异常：08-01-04 与 08-01-05 均必须标 execution_failed，绝不标 passed
    assert ("LX0609-08-01-04", "execution_failed") in notices
    assert ("LX0609-08-01-05", "execution_failed") in notices

    # 所有 notice 项的 can_ai_fix 必为 False
    assert all(n["can_ai_fix"] is False for n in qc["notice_or_unassessed"])

    # 未到时点 / 执行失败 / 暂停规则 严禁出现在 passed_rules
    passed_ids = {p["rule_id"] for p in qc["passed_rules"]}
    for forbidden in ("LX0609-08-01-01", "LX0609-08-01-03", "LX0609-08-01-04", "LX0609-08-01-05", "LX0609-08-02-01", "LX0609-08-02-02"):
        assert forbidden not in passed_ids

    assert qc["stats"]["not_at_eval_point"] == 3
    assert qc["stats"]["execution_failed"] == 2
    assert qc["stats"]["passed"] == len(qc["passed_rules"])


def test_ac10_replay_missing_predischarge_evidence_is_evidence_insufficient_no_ai_fix():
    # 已出院回放（03-06 出院），但最后病程在 03-02（出院前 2 天窗口 03-05/03-06 无病程、无上级同意出院）
    mat = _base_replay_material(
        diagnoses=[{"diagnosis_type": "出院主要诊断", "diagnosis_name": "肺炎", "diagnosis_no": "1"}],
        documents=[
            _doc("admission_record", 1, "主诉：发热3天。"),
            _doc("daily_course_record", 2, "予抗感染治疗后体温下降，病情好转。"),
        ],
        prescriptions={"availability_status": "empty", "_draft_rows": ([], [])},
        discharge_datetime="2026-03-06 11:00:00",
    )
    draft = prepare(mat)
    assert draft.meta["mode"] == "replay"
    vals = {
        "admission_dx": "肺炎",
        "entry": "主诉：发热3天。",
        "course": "予抗感染治疗后体温下降，病情好转。",
        "discharge_dx": "肺炎",
        "condition": "体温正常，好转出院。",
        "advice": "注意休息，1周后复查。",
        "medication": "无出院带药",
    }
    pf = preflight(draft, _make_payload(draft, vals, medication_decision="none", none_reason="确无带药"), "doc-1")
    qc = evaluate_draft_qc(mat, draft, vals, pf)

    notices = {(n["rule_id"], n["sub_status"]): n for n in qc["notice_or_unassessed"]}
    assert ("LX0609-08-02-01", "evidence_insufficient") in notices
    assert ("LX0609-08-02-02", "evidence_insufficient") in notices
    assert ("LX0609-08-01-04", "not_applicable") in notices
    assert notices[("LX0609-08-02-01", "evidence_insufficient")]["can_ai_fix"] is False
    assert notices[("LX0609-08-02-02", "evidence_insufficient")]["can_ai_fix"] is False
    passed_ids = {p["rule_id"] for p in qc["passed_rules"]}
    assert "LX0609-08-02-01" not in passed_ids
    assert "LX0609-08-02-02" not in passed_ids
    assert "LX0609-08-01-04" not in passed_ids


# ---------------------------------------------------------------------------
# 5. 既有 L1 强阻断（Hb 分级、D1 倒灌、病理倒推、事件 missing/conflict）绝不降级
# ---------------------------------------------------------------------------


def test_l1_hard_blockers_never_downgraded():
    mat = _base_replay_material(
        documents=[
            _doc("admission_record", 1, "主诉：咳嗽2周。查体：一般情况尚可，皮肤完整。"),
            _doc("daily_course_record", 2, "予抗感染治疗。"),
            _doc("daily_course_record", 4, "住院第4天新发骶尾部压力性损伤，留置PICC，送检病理待回报。"),
            _doc("surgery_record", 3, "全麻下行胸腔镜下右肺上叶切除术，术程顺利。"),
            _doc("senior_course_record", 6, "病情好转，同意出院。",
                 submit_datetime="2026-03-06 10:00:00", last_modified_datetime="2026-03-06 10:05:00"),
        ],
    )
    draft = prepare(mat)
    assert draft.has_in_stay_pathology_dx is False

    # 同时触发：Hb 分级错误（Hb 75g/L 为中度却写重度）、D1 倒灌（入院情况写骶尾部压力性损伤）、
    # 病理倒推（住院期无病理回报却写“病理回报确诊”）、事件 conflict（写“未行手术”）
    bad_values = {
        "admission_dx": "右肺占位",
        "entry": "主诉：咳嗽2周。入院查见骶尾部压力性损伤，伴重度贫血（Hb 75g/L）。",
        "course": "住院期间予抗感染治疗，2026-03-03 未行手术，后病理回报确诊肺腺癌，病情好转。",
        "discharge_dx": "右肺腺癌",
        "condition": "病情平稳。",
        "advice": "注意休息。",
        "medication": "阿司匹林肠溶片，100 mg，口服，每日一次",
    }

    pf = preflight(draft, _make_payload(draft, bad_values), "doc-1")
    # 即使传入返回 unknown（试图落到 targeted_check）的 L2 runner，也不得降级 L1 must_fix！
    qc = evaluate_draft_qc(
        mat,
        draft,
        bad_values,
        pf,
        l2_model_runner=lambda **kwargs: {"state": "unknown", "reason": "语义待核"},
    )

    must_fix_msgs = [item["message"] for item in qc["must_fix"]]
    must_fix_rules = {item["rule_id"] for item in qc["must_fix"]}
    targeted_rules = {item["rule_id"] for item in qc["targeted_check"]}

    # 1. Hb 分级错误保留在 must_fix
    assert "L1-ANEMIA-HB" in must_fix_rules
    assert any("贫血分级与血红蛋白数值不符" in m for m in must_fix_msgs)
    # 2. D1 后期信息倒灌保留在 must_fix
    assert "L1-ENTRY-FUTURE-LEAK" in must_fix_rules
    assert any("后期信息倒灌" in m for m in must_fix_msgs)
    # 3. 病理倒推保留在 must_fix
    assert "L1-PATHOLOGY-BACK-INFERENCE" in must_fix_rules
    assert any("根据出院诊断倒推" in m for m in must_fix_msgs)
    # 4. 手术事件 conflict 保留在 must_fix
    assert "LX0609-08-01-05" in must_fix_rules
    assert any("未实施或取消手术" in m or "冲突" in m for m in must_fix_msgs)
    # 5. L1 检出的肿瘤计划缺失绝不被 L2 unknown 降级到 targeted_check
    assert "LX0609-08-01-04" in must_fix_rules
    assert "LX0609-08-01-04" not in targeted_rules


def test_l1_pending_discharge_dx_enters_must_fix_and_course_unknown_coverage_is_evidence_insufficient():
    # 在院模式、无结构化出院诊断、无任何日常/查房病程记录
    mat = _base_replay_material(
        diagnoses=[{"diagnosis_type": "入院诊断", "diagnosis_name": "肺炎", "diagnosis_no": "1"}],
        documents=[_doc("admission_record", 1, "主诉：发热2天。")],
        prescriptions={"availability_status": "empty", "_draft_rows": ([], [])},
        discharge_datetime=None,
    )
    draft = prepare(mat)
    vals = {
        "admission_dx": "肺炎",
        "entry": "主诉：发热2天。",
        "course": "住院期间予抗感染支持治疗，体温恢复正常，病情好转。",
        "discharge_dx": "",
        "condition": "体温正常，好转。",
        "advice": "注意休息，1周后复查。",
        "medication": "无出院带药",
    }
    pf = preflight(draft, _make_payload(draft, vals, medication_decision="none", none_reason="确无带药"), "doc-1")
    assert "discharge_dx" in pf["pending"]

    qc = evaluate_draft_qc(mat, draft, vals, pf)
    # pending 的 discharge_dx 必须无损归入 must_fix
    assert any(item["rule_id"] == "L1-PENDING-FIELD" and item["field_key"] == "discharge_dx" for item in qc["must_fix"])
    # 病程源表覆盖未知 -> 08-01-05 标 evidence_insufficient（不报临床缺陷，也不标 passed）
    assert any(
        n["rule_id"] == "LX0609-08-01-05" and n["sub_status"] == "evidence_insufficient"
        for n in qc["notice_or_unassessed"]
    )
    assert all(item["rule_id"] != "LX0609-08-01-05" for item in qc["must_fix"])
    assert all(p["rule_id"] != "LX0609-08-01-05" for p in qc["passed_rules"])


def test_coverage_ignores_target_discharge_docs_and_supports_unauthorized_not_integrated():
    mat = _base_replay_material(
        diagnoses=[
            {"diagnosis_type": "出院主要诊断", "diagnosis_name": "右肺腺癌", "diagnosis_source": "discharge_record"},
        ],
        documents=[
            _doc("admission_record", 1, "主诉：咳嗽2周。"),
            _doc("daily_course_record", 2, "予对症治疗。"),
            # 目标出院记录和作废病理单均不得污染覆盖状态
            _doc("discharge_record", 6, "术中切除肿物送病理检查。"),
            _doc("pathology_exam_report", 4, "病理诊断：肺腺癌。", document_status="作废"),
        ],
        prescriptions={"availability_status": "unauthorized"},
    )
    draft = prepare(mat)
    cov = build_material_coverage(mat, draft)
    smap = _source_map(cov)
    assert smap["diagnoses"]["status"] == "unknown_coverage"
    assert smap["pathology_reports"]["status"] == "empty_confirmed"
    assert smap["discharge_prescriptions"]["status"] == "unauthorized"

    mat_ni = _base_replay_material(prescriptions={"availability_status": "not_integrated"})
    cov_ni = build_material_coverage(mat_ni, prepare(mat_ni))
    assert _source_map(cov_ni)["discharge_prescriptions"]["status"] == "not_integrated"


def test_l2_medication_missing_unit_merges_with_l1_and_ambiguous_event_stays_targeted():
    mat = _base_replay_material(
        prescriptions={"availability_status": "empty", "_draft_rows": ([], [])},
    )
    draft = prepare(mat)
    vals = {
        "admission_dx": "右肺占位",
        "entry": "主诉：咳嗽2周。",
        # 提及手术但缺明确住院日/日期 -> ambiguous，且缺疗效转归
        "course": "住院期间予抗感染治疗，全麻下行胸腔镜下右肺上叶切除术。",
        "discharge_dx": "右肺腺癌",
        "condition": "一般情况可。",
        "advice": "2周后肿瘤科门诊复查并评估后续化疗治疗。",
        # 剂量缺少单位 -> L1 & L2 共同检出并合并为 must_fix（L1+L2）
        "medication": "阿司匹林肠溶片，100，口服，每日一次",
    }
    pf = preflight(draft, _make_payload(draft, vals, medication_decision="none", none_reason="手填核对"), "doc-1")
    qc = evaluate_draft_qc(mat, draft, vals, pf)

    format_items = [item for item in qc["must_fix"] if item["rule_id"] == "LX0609-08-01-02" and "带药" in item["message"]]
    assert format_items
    assert any(item["source"] == "L1+L2" for item in format_items)

    # ambiguous 手术事件归入 targeted_check 且不重复
    amb_events = [tc for tc in qc["targeted_check"] if tc["rule_id"] == "LX0609-08-01-05" and "手术" in tc["message"]]
    assert len(amb_events) == 1
    assert all(p["rule_id"] != "LX0609-08-01-05" for p in qc["passed_rules"])


def test_l2_oncology_triggered_by_live_discharge_dx_edit_and_runner_branches():
    # 原结构化诊断非肿瘤，医生在当前编辑草稿 discharge_dx 中改为“右肺腺癌” -> 08-01-04 必须实时生效！
    mat = _base_replay_material(
        diagnoses=[{"diagnosis_type": "入院诊断", "diagnosis_name": "肺部阴影", "diagnosis_no": "1"}],
        prescriptions={"availability_status": "empty", "_draft_rows": ([], [])},
        discharge_datetime=None,
    )
    draft = prepare(mat)
    assert draft.meta["oncology"] is False

    vals = {
        "admission_dx": "肺部阴影",
        "entry": "主诉：咳嗽2周。",
        "course": "住院期间予抗感染治疗，2026-03-03 全麻下行胸腔镜下右肺上叶切除术，术后恢复平稳好转。",
        "discharge_dx": "右肺腺癌",
        "condition": "一般情况平稳，好转。",
        "advice": "注意休息。",
        "medication": "无出院带药",
    }
    pf = preflight(draft, _make_payload(draft, vals, medication_decision="none", none_reason="无带药"), "doc-1")
    qc_missing = evaluate_draft_qc(mat, draft, vals, pf)
    assert any(item["rule_id"] == "LX0609-08-01-04" for item in qc_missing["must_fix"])

    # 补齐计划后，传入成功的 runner -> passed；传入不可解析返回 -> execution_failed 且不计入 passed
    vals_ok = {**vals, "advice": "2周后肿瘤科门诊随访复查胸部CT并制定后续化疗治疗方案。"}
    pf_ok = preflight(draft, _make_payload(draft, vals_ok, medication_decision="none", none_reason="无带药"), "doc-1")
    qc_pass = evaluate_draft_qc(mat, draft, vals_ok, pf_ok, l2_model_runner=lambda **kw: {"state": "both"})
    assert any(p["rule_id"] == "LX0609-08-01-04" for p in qc_pass["passed_rules"])

    qc_bad_ret = evaluate_draft_qc(mat, draft, vals_ok, pf_ok, l2_model_runner=lambda **kw: "unparseable-raw-output")
    assert any(
        n["rule_id"] == "LX0609-08-01-04" and n["sub_status"] == "execution_failed"
        for n in qc_bad_ret["notice_or_unassessed"]
    )
    assert all(p["rule_id"] != "LX0609-08-01-04" for p in qc_bad_ret["passed_rules"])


def test_replay_with_predischarge_and_senior_approval_passes_reference_rules_while_08_01_01_and_03_stay_notice():
    mat = _base_replay_material()
    draft = prepare(mat)
    vals = {
        "admission_dx": "右肺占位",
        "entry": "主诉：咳嗽2周。",
        "course": "予抗感染治疗，2026-03-03 全麻下行胸腔镜下右肺上叶切除术，术后体温平稳，病情好转。",
        "discharge_dx": "右肺腺癌",
        "condition": "一般情况平稳，病情好转。",
        "advice": "2周后肿瘤科门诊复查并评估后续化疗治疗。",
        "medication": "阿司匹林肠溶片，100 mg，口服，每日一次",
    }
    pf = preflight(draft, _make_payload(draft, vals), "doc-1")
    qc = evaluate_draft_qc(mat, draft, vals, pf)

    passed_ids = {p["rule_id"] for p in qc["passed_rules"]}
    assert {"LX0609-08-01-02", "LX0609-08-01-04", "LX0609-08-01-05", "LX0609-08-02-01", "LX0609-08-02-02"}.issubset(passed_ids)

    notices = {(n["rule_id"], n["sub_status"]): n for n in qc["notice_or_unassessed"]}
    assert ("LX0609-08-01-01", "not_at_eval_point") in notices
    assert draft.meta["deadline"] in notices[("LX0609-08-01-01", "not_at_eval_point")]["message"]
    assert ("LX0609-08-01-03", "paused") in notices
    assert "frontpage_comparison_policy_pending" in notices[("LX0609-08-01-03", "paused")]["message"]

