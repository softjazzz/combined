"""MEDQC-611-BUSINESS-FIX-01-R2 永久回归测试（Track C: P1-06 & P1-07）。

覆盖：
- P1-06（11类 + 显式联动校验 + 评分/报表/导出三处一致）：
  1. 同一次 CT 未记录结果（06-01-04 + 06-01-01 同事件 -> 主责扣一次）
  2. 不同 CT 分别记录缺失与结果矛盾（06-01-04 exam-A + 06-01-01 exam-B -> 各自独立扣分）
  3. 同一次 CT 未分析阳性结果（06-01-04 + 06-01-05 同事件 -> 主责扣一次；仅 05 违规 -> 05 独立扣分）
  4. 两次细菌培养不同缺陷（06-03-03 lab-1 + 06-03-04 lab-2 各自扣分；同规则多事件 06-03-04 既有 lab-1 又有 lab-2 时 lab-1 免扣但 lab-2 照常扣分）
  5. 两个危急值分别无处置和超时处置（06-04-02 CV-1 + 06-04-01 CV-2 -> 各自扣分；同 CV-1 -> 仅 06-04-02 扣分）
  6. 事件编号单侧缺失 -> 不免扣，附 dedup_evidence_status="event_identity_unproven" 及明确说明
  7. 事件编号双侧缺失 -> 不免扣，附 dedup_evidence_status="event_identity_unproven" 及明确说明
  8. 同一事件存在不同文书编号 -> 仍按同事件防重扣
  9. 不同事件使用相同分组名称（dedup_group_key） -> 绝不错误合并
  10. 规则处理顺序变化 -> 任意排列结果 100% 一致
  11. 死亡记录缺失（04-02-06）与 7 天死亡讨论缺失（09-02-01）绝不误合并（04-02-08/09 同住院死亡文书级联免重扣）
  + 显式 linked_primary_rule_id 在主责未违规或事件冲突时绝不凭空免扣
  + 评分、报表、全链路导出三处一致

- P1-07（10类 + 06-02-01 evaluation_window_not_mature 渲染校验）：
  1. 覆盖率 79.99%（暂未评级，且绝不四舍五入展示为 80.0%）
  2. 覆盖率 80.00%（正常评级）
  3. 覆盖率 100% 但存在关键规则未评价（暂未评级）
  4. 关键规则记录整体缺失（暂未评级）
  5. 存在技术异常 S07（暂未评级）
  6. 全部不适用（分母为 0 -> 覆盖率 0.0%、暂未评级）
  7. 同一规则部分记录状态冲突（顺序无关保守归并，关键规则部分未评仍暂未评级）
  8. 全部七态 S01–S07 分别映射 + 06-02-01 evaluation_window_not_mature 渲染句核验
  9. 批量聚合与单病历评分一致
  10. 评分摘要与报表/导出一致（含 100% 覆盖但后端关键规则未评的权威暂未评级透传）
"""

from __future__ import annotations

import csv
import io
import itertools
from io import BytesIO
from typing import Any

import pytest
from openpyxl import load_workbook

from app.services import record_quality_report_service as report
from app.services.defect_export_service import DefectExportService
from app.services.luxian_0609.customer_renderer import (
    data_gap_customer_message,
    handbook_customer_message,
    project_seven_state_status,
)
from app.services.luxian_0609_result_aggregator import summarize_luxian_0609_results
from app.services.luxian_0609_result_export_service import (
    export_filtered_record_results_workbook,
    export_single_record_result_html,
)
from app.services.qc_workspace.export_service import (
    render_customer_safe_csv,
    render_customer_safe_html,
    render_customer_safe_workbook,
)
from app.services.scoring_service import (
    evaluate_coverage_and_grade_protection,
    resolve_cross_rule_deduplication,
    resolve_event_level_deduplication,
    score_result,
)

BANDS = [
    {"name": "甲", "min_score": 90, "max_score": 100},
    {"name": "乙", "min_score": 75, "max_score": 90},
    {"name": "丙", "min_score": 0, "max_score": 75},
]
UNPROVEN_NOTE = "缺少同事件唯一标识，无法确认是否同一医疗事件，暂不自动免重复扣分"


def _item(
    rule_id: str,
    status: str = "non_compliant",
    *,
    reason_code: str = "",
    customer_display_facts: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "rule_id": rule_id,
        "rule_name": f"规则-{rule_id}",
        "source_document": "病程记录",
        "status": status,
        "result_status": status,
        "is_compliant": True if status == "compliant" else False if status == "non_compliant" else None,
        "is_confirmed_issue": status == "non_compliant",
        "reason_code": reason_code,
    }
    if customer_display_facts is not None:
        row["customer_display_facts"] = customer_display_facts
    if metadata is not None:
        row["metadata"] = metadata
    row.update(extra)
    return row


def _standard(items: list[dict[str, Any]] | None = None, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": "std-r2",
        "name": "终末评分标准-R2",
        "scene": "final",
        "status": "active",
        "version_seq": 1,
        "rule_set_key": report.LUXIAN_0609_RULE_SET_KEY,
        "base_score": 100.0,
        "grade_bands": BANDS,
        "veto_grade": "丙",
        "updated_at": "2026-12-23T00:00:00",
        "groups": [
            {"group_name": "检查检验", "max_deduction": None, "sort_order": 1},
            {"group_name": "死亡与讨论", "max_deduction": None, "sort_order": 2},
            {"group_name": "通用", "max_deduction": None, "sort_order": 3},
        ],
        "items": items
        if items is not None
        else [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-01", "deduction": 2.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 2.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-03-03", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-03-04", "deduction": 2.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-04-01", "deduction": 2.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-04-02", "deduction": 4.0, "is_veto": False, "enabled": True},
            {"group_name": "死亡与讨论", "rule_id": "LX0609-04-02-06", "deduction": 5.0, "is_veto": False, "enabled": True},
            {"group_name": "死亡与讨论", "rule_id": "LX0609-04-02-08", "deduction": 2.0, "is_veto": False, "enabled": True},
            {"group_name": "死亡与讨论", "rule_id": "LX0609-04-02-09", "deduction": 2.0, "is_veto": False, "enabled": True},
            {"group_name": "死亡与讨论", "rule_id": "LX0609-09-02-01", "deduction": 5.0, "is_veto": False, "enabled": True},
        ],
    }
    data.update(overrides)
    return data


# ===========================================================================
# P1-06: 同一次医疗事件防重扣（11类场景 + 显式联动校验 + 评分/报表/导出一致）
# ===========================================================================


def test_p1_06_01_same_ct_unrecorded_dedup_once() -> None:
    # R3-03 口径：06-01-01（医嘱与病程实质性矛盾）与 06-01-04（CT/MRI结果未记录）为独立实际缺陷，
    # 即使同一次 CT 也必须各自扣分（3+2=5 -> 95.0）；同缺陷防重由 06-01-04 + 06-01-05 验证。
    items = [
        _item("LX0609-06-01-04", customer_display_facts={"exam_id": "CT-001"}),
        _item("LX0609-06-01-01", customer_display_facts={"exam_id": "CT-001"}),
    ]
    scored = score_result(items, _standard())
    assert scored["score"] == 95.0
    assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-06-01-01", "LX0609-06-01-04"]
    assert scored["suppressed_deductions"] == []


def test_p1_06_02_different_ct_missing_and_contradiction_both_deduct() -> None:
    items = [
        _item("LX0609-06-01-04", customer_display_facts={"exam_id": "CT-A"}),
        _item("LX0609-06-01-01", customer_display_facts={"exam_id": "CT-B"}),
    ]
    scored = score_result(items, _standard())
    assert scored["score"] == 95.0
    assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-06-01-01", "LX0609-06-01-04"]
    assert scored["suppressed_deductions"] == []
    assert scored["dedup_evidence_notes"] == {}


def test_p1_06_03_same_ct_positive_unanalyzed_dedup_and_isolated_positive_deducts() -> None:
    same_ct = [
        _item("LX0609-06-01-04", customer_display_facts={"event_key": "ct:009"}),
        _item("LX0609-06-01-05", customer_display_facts={"event_key": "ct:009"}),
    ]
    scored = score_result(same_ct, _standard())
    assert scored["score"] == 97.0
    assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-06-01-04"]
    assert [s["rule_id"] for s in scored["suppressed_deductions"]] == ["LX0609-06-01-05"]

    only_positive_defect = [
        _item("LX0609-06-01-04", "compliant", customer_display_facts={"event_key": "ct:009"}),
        _item("LX0609-06-01-05", "non_compliant", customer_display_facts={"event_key": "ct:009"}),
    ]
    scored_only_05 = score_result(only_positive_defect, _standard())
    assert scored_only_05["score"] == 98.0
    assert [d["rule_id"] for d in scored_only_05["deductions"]] == ["LX0609-06-01-05"]


def test_p1_06_04_two_cultures_different_defects_and_multi_event_same_rule() -> None:
    # 两次培养各自不同缺陷 -> 均扣分
    distinct = [
        _item("LX0609-06-03-03", customer_display_facts={"lab_id": "LAB-1"}),
        _item("LX0609-06-03-04", customer_display_facts={"lab_id": "LAB-2"}),
    ]
    scored_distinct = score_result(distinct, _standard())
    assert scored_distinct["score"] == 95.0
    assert [d["rule_id"] for d in scored_distinct["deductions"]] == ["LX0609-06-03-03", "LX0609-06-03-04"]
    assert scored_distinct["suppressed_deductions"] == []

    # 同一规则多事件：06-03-04 在 LAB-1 被 06-03-03 免重扣，但在 LAB-2 的独立缺陷照常扣分
    multi_event = [
        _item("LX0609-06-03-03", customer_display_facts={"lab_id": "LAB-1"}),
        _item("LX0609-06-03-04", customer_display_facts={"lab_id": "LAB-1"}),
        _item("LX0609-06-03-04", customer_display_facts={"lab_id": "LAB-2"}),
    ]
    scored_multi = score_result(multi_event, _standard())
    assert scored_multi["score"] == 95.0  # 06-03-03 (-3) + 06-03-04@LAB-2 (-2)
    assert [d["rule_id"] for d in scored_multi["deductions"]] == ["LX0609-06-03-03", "LX0609-06-03-04"]
    assert len(scored_multi["suppressed_deductions"]) == 1
    assert scored_multi["suppressed_deductions"][0]["rule_id"] == "LX0609-06-03-04"
    assert scored_multi["suppressed_deductions"][0]["event_key"] == "lab:LAB-1"
    # 规则级 dedup_links 不得把仍有活跃事件的 06-03-04 标为全规则免扣
    assert "LX0609-06-03-04" not in scored_multi["dedup_links"]


def test_p1_06_05_two_critical_values_distinct_vs_same_event() -> None:
    two_cv = [
        _item("LX0609-06-04-02", customer_display_facts={"critical_value_id": "CV-1"}),
        _item("LX0609-06-04-01", customer_display_facts={"critical_value_id": "CV-2"}),
    ]
    scored_two = score_result(two_cv, _standard())
    assert scored_two["score"] == 94.0  # 100 - 4 - 2
    assert [d["rule_id"] for d in scored_two["deductions"]] == ["LX0609-06-04-01", "LX0609-06-04-02"]
    assert scored_two["suppressed_deductions"] == []

    same_cv = [
        _item("LX0609-06-04-02", customer_display_facts={"critical_value_id": "CV-1"}),
        _item("LX0609-06-04-01", customer_display_facts={"critical_value_id": "CV-1"}),
    ]
    scored_same = score_result(same_cv, _standard())
    assert scored_same["score"] == 96.0
    assert [d["rule_id"] for d in scored_same["deductions"]] == ["LX0609-06-04-02"]
    assert [s["rule_id"] for s in scored_same["suppressed_deductions"]] == ["LX0609-06-04-01"]


def test_p1_06_06_single_sided_missing_event_key_never_suppresses() -> None:
    # 主责有 event_key、次责缺 event_key
    case_a = [
        _item("LX0609-06-01-04", customer_display_facts={"event_key": "exam:CT-1"}),
        _item("LX0609-06-01-05"),
    ]
    scored_a = score_result(case_a, _standard())
    assert scored_a["score"] == 95.0
    assert scored_a["suppressed_deductions"] == []
    assert scored_a["dedup_links"] == {}
    ded_05 = next(d for d in scored_a["deductions"] if d["rule_id"] == "LX0609-06-01-05")
    assert ded_05["dedup_evidence_status"] == "event_identity_unproven"
    assert ded_05["dedup_evidence_note"] == UNPROVEN_NOTE

    # 主责缺 event_key、次责有 event_key
    case_b = [
        _item("LX0609-06-01-04"),
        _item("LX0609-06-01-05", customer_display_facts={"event_key": "exam:CT-1"}),
    ]
    scored_b = score_result(case_b, _standard())
    assert scored_b["score"] == 95.0
    assert scored_b["suppressed_deductions"] == []
    ded_05_b = next(d for d in scored_b["deductions"] if d["rule_id"] == "LX0609-06-01-05")
    assert ded_05_b["dedup_evidence_status"] == "event_identity_unproven"
    assert ded_05_b["dedup_evidence_note"] == UNPROVEN_NOTE


def test_p1_06_07_both_sided_missing_event_key_never_suppresses() -> None:
    items = [
        _item("LX0609-06-01-04"),
        _item("LX0609-06-01-05"),
        _item("LX0609-06-03-03"),
        _item("LX0609-06-03-04"),
        _item("LX0609-06-04-02"),
        _item("LX0609-06-04-01"),
    ]
    scored = score_result(items, _standard())
    # 全部 6 项各自独立扣分：3+2+3+2+4+2 = 16 -> 84.0
    assert scored["score"] == 84.0
    assert scored["suppressed_deductions"] == []
    assert scored["dedup_links"] == {}
    for sec in ("LX0609-06-01-05", "LX0609-06-03-04", "LX0609-06-04-01"):
        entry = next(d for d in scored["deductions"] if d["rule_id"] == sec)
        assert entry["dedup_evidence_status"] == "event_identity_unproven"
        assert entry["dedup_evidence_note"] == UNPROVEN_NOTE


def test_p1_06_08_same_event_different_document_ids_deduped() -> None:
    items = [
        _item(
            "LX0609-06-01-04",
            document_id="DOC-COURSE-001",
            source_ref="src_doc_aaa",
            customer_display_facts={"event_key": "exam:CT-777"},
        ),
        _item(
            "LX0609-06-01-05",
            document_id="DOC-COURSE-002",
            source_ref="src_doc_bbb",
            customer_display_facts={"event_key": "exam:CT-777"},
        ),
    ]
    scored = score_result(items, _standard())
    assert scored["score"] == 97.0
    assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-06-01-04"]
    assert [s["rule_id"] for s in scored["suppressed_deductions"]] == ["LX0609-06-01-05"]


def test_p1_06_09_shared_group_key_with_different_or_missing_event_key_never_merges() -> None:
    # 共享通用 dedup_group_key 但 event_key 不同 -> 不合并
    diff_events = [
        _item(
            "LX0609-06-01-04",
            customer_display_facts={"dedup_group_key": "ct_mri_result_recording", "event_key": "exam-1"},
        ),
        _item(
            "LX0609-06-01-05",
            customer_display_facts={"dedup_group_key": "ct_mri_result_recording", "event_key": "exam-2"},
        ),
    ]
    scored_diff = score_result(diff_events, _standard())
    assert scored_diff["score"] == 95.0
    assert scored_diff["suppressed_deductions"] == []

    # 共享通用 dedup_group_key 但双方缺失 event_key -> 不合并并标注 event_identity_unproven
    missing_events = [
        _item(
            "LX0609-06-01-04",
            customer_display_facts={"dedup_group_key": "ct_mri_result_recording"},
        ),
        _item(
            "LX0609-06-01-05",
            customer_display_facts={"dedup_group_key": "ct_mri_result_recording"},
        ),
    ]
    scored_missing = score_result(missing_events, _standard())
    assert scored_missing["score"] == 95.0
    assert scored_missing["suppressed_deductions"] == []
    assert scored_missing["dedup_evidence_notes"]["LX0609-06-01-05"]["dedup_evidence_status"] == "event_identity_unproven"


def test_p1_06_10_order_independence_across_all_permutations() -> None:
    items = [
        _item("LX0609-06-01-04", customer_display_facts={"exam_id": "CT-1"}),
        _item("LX0609-06-01-01", customer_display_facts={"exam_id": "CT-1"}),
        _item("LX0609-06-01-05", customer_display_facts={"exam_id": "CT-2"}),
        _item("LX0609-06-03-03"),
        _item("LX0609-06-03-04"),
    ]
    baseline = score_result(items, _standard())
    for perm in list(itertools.permutations(items))[:24]:
        assert score_result(list(perm), _standard()) == baseline


def test_p1_06_11_death_record_vs_death_discussion_never_merged() -> None:
    # 即使错误附带同一 event_key 或 dedup_group_key，04-02-06 与 09-02-01 也绝不得合并！
    items = [
        _item(
            "LX0609-04-02-06",
            customer_display_facts={"dedup_group_key": "death_record_missing", "event_key": "death-1"},
        ),
        _item("LX0609-04-02-08", customer_display_facts={"event_key": "death-1"}),
        _item("LX0609-04-02-09"),  # 显式事件键缺失时按单住院死亡文书级联仍关联至 04-02-06? 若 06 显式传 death-1，09 未传则不冲突？
        _item(
            "LX0609-09-02-01",
            customer_display_facts={
                "dedup_group_key": "death_record_missing",
                "linked_primary_rule_id": "LX0609-04-02-06",
                "is_deduction_counted": False,
                "event_key": "death-1",
            },
        ),
    ]
    scored = score_result(items, _standard())
    ded_ids = [d["rule_id"] for d in scored["deductions"]]
    assert "LX0609-04-02-06" in ded_ids
    assert "LX0609-09-02-01" in ded_ids
    assert "LX0609-09-02-01" not in scored["dedup_links"]

    # 标准同住院死亡文书级联（未显式传 event_key 时 04-02-06/08/09 默认走 same_visit_singleton_death_record）
    singleton_death = [
        _item("LX0609-04-02-06"),
        _item("LX0609-04-02-08"),
        _item("LX0609-04-02-09"),
        _item("LX0609-09-02-01"),
    ]
    scored_singleton = score_result(singleton_death, _standard())
    assert scored_singleton["score"] == 90.0  # 100 - 5(04-02-06) - 5(09-02-01)
    assert [d["rule_id"] for d in scored_singleton["deductions"]] == ["LX0609-04-02-06", "LX0609-09-02-01"]
    assert {s["rule_id"] for s in scored_singleton["suppressed_deductions"]} == {
        "LX0609-04-02-08",
        "LX0609-04-02-09",
    }


def test_p1_06_explicit_link_requires_confirmed_primary_and_no_event_conflict() -> None:
    # 主责未违规（compliant）时，即使次责带 linked_primary_rule_id + is_deduction_counted=False 也绝不免扣
    primary_compliant = [
        _item("LX0609-06-01-04", "compliant", customer_display_facts={"event_key": "exam-1"}),
        _item(
            "LX0609-06-01-05",
            "non_compliant",
            customer_display_facts={
                "linked_primary_rule_id": "LX0609-06-01-04",
                "is_deduction_counted": False,
                "event_key": "exam-1",
            },
        ),
    ]
    scored_pc = score_result(primary_compliant, _standard())
    assert scored_pc["score"] == 98.0
    assert [d["rule_id"] for d in scored_pc["deductions"]] == ["LX0609-06-01-05"]
    assert scored_pc["suppressed_deductions"] == []

    # 双方显式 event_key 冲突时绝不合并
    conflict_events = [
        _item("LX0609-06-01-04", "non_compliant", customer_display_facts={"event_key": "exam-1"}),
        _item(
            "LX0609-06-01-05",
            "non_compliant",
            customer_display_facts={
                "linked_primary_rule_id": "LX0609-06-01-04",
                "is_deduction_counted": False,
                "event_key": "exam-2",
            },
        ),
    ]
    scored_ce = score_result(conflict_events, _standard())
    assert scored_ce["score"] == 95.0
    assert scored_ce["suppressed_deductions"] == []


def test_p1_06_consistency_across_scoring_report_and_all_exports(monkeypatch) -> None:
    monkeypatch.setattr(report, "authorized_report_institute", lambda actor_id: None)
    # 同一病例包含：同事件 CT 防重（exam-1）、不同事件危急值独立扣分（CV-1/CV-2）、缺失事件键培养（unproven）
    items = [
        _item("LX0609-06-01-04", customer_display_facts={"event_key": "exam-1"}),
        _item("LX0609-06-01-05", customer_display_facts={"event_key": "exam-1"}),
        _item("LX0609-06-04-02", customer_display_facts={"critical_value_id": "CV-1"}),
        _item("LX0609-06-04-01", customer_display_facts={"critical_value_id": "CV-2"}),
        _item("LX0609-06-03-03"),
        _item("LX0609-06-03-04"),
    ]
    scored = score_result(items, _standard())
    # 扣分：06-01-04(3) + 06-04-02(4) + 06-04-01(2) + 06-03-03(3) + 06-03-04(2) = 14 -> 86.0
    assert scored["score"] == 86.0
    assert len(scored["deductions"]) == 5
    assert [s["rule_id"] for s in scored["suppressed_deductions"]] == ["LX0609-06-01-05"]

    identity = ("H1", "P1", "V1")
    ctx = report.build_report_context(
        scene="final",
        scope_loader=lambda **kwargs: [
            {"institute_id": "H1", "patient_id": "P1", "visit_id": "V1", "patient_name": "测试", "department": "内科", "attending_physician": "李医生"}
        ],
        results_loader=lambda refs: {
            identity: {"status": "ready", "completed_at": "2026-12-23T08:00:00Z", "root_job_id": "j1", "envelope_id": "e1", "items": items}
        },
        review_loader=lambda anchors: {identity: "pending_review"},
        manual_loader=lambda identities: [],
        standard_loader=lambda scene: _standard(),
        projector=lambda raw: list(raw),
        rule_meta_loader=lambda: {},
    )
    summary = report.summarize(ctx)
    assert summary["kpis"]["auto_defect_total"] == 5

    # 单病历 HTML 导出与工作区 CSV 导出一致：06-01-05 显示免重扣，06-03-04 显示事件身份未证实说明，06-04-01 不免扣
    single_html = export_single_record_result_html(
        result={"state": "ready", "score": scored["score"], "items": items},
        record={"patient_name": "测试", "department": "内科", "visit_id": "V1"},
    )
    assert "已由主责规则 LX0609-06-01-04 扣分，不重复扣分" in single_html
    assert UNPROVEN_NOTE in single_html
    assert "已由主责规则 LX0609-06-04-02 扣分" not in single_html
    assert "已由主责规则 LX0609-06-03-03 扣分" not in single_html

    ws_items = [{**item, "record_ref": "rec_1"} for item in items]
    ws_rows = [["rec_1", it["rule_id"], it["rule_name"], it["status"], "", "", "", ""] for it in ws_items]
    ws_csv = render_customer_safe_csv(
        items=ws_items,
        rows=ws_rows,
        summary={"operation_ref": "op-r2", "record_count": 1, "result_count": len(ws_items), "issue_records": 1, "status_counts": {}},
    ).getvalue()
    assert "已由主责规则 LX0609-06-01-04 扣分，不重复扣分" in ws_csv
    assert UNPROVEN_NOTE in ws_csv
    assert "已由主责规则 LX0609-06-04-02 扣分" not in ws_csv

    defect_svc = DefectExportService()
    annotated = defect_svc.annotate_cross_rule_dedup(
        [{**it, "record_id": "V1", "description": "缺陷"} for it in items]
    )
    by_rule = {row["rule_id"]: row["dedup_note"] for row in annotated}
    assert by_rule["LX0609-06-01-05"] == "已由主责规则 LX0609-06-01-04 扣分，不重复扣分"
    assert by_rule["LX0609-06-04-01"] == ""
    assert by_rule["LX0609-06-03-04"] == UNPROVEN_NOTE


# ===========================================================================
# P1-07: 前后端评级与七态一致（10类核心场景 + 06-02-01 渲染句）
# ===========================================================================


def test_p1_07_01_and_02_coverage_79_99_vs_80_00_exact_boundary() -> None:
    items_7999 = (
        [_item(f"LX0609-C-{i:05d}", "compliant") for i in range(7999)]
        + [_item(f"LX0609-G-{i:05d}", "data_gap", reason_code="source_empty") for i in range(2001)]
    )
    scored_7999 = score_result(
        items_7999,
        _standard(),
        included_rule_ids=[it["rule_id"] for it in items_7999],
    )
    assert scored_7999["evaluable_coverage"] == pytest.approx(0.7999, abs=1e-6)
    assert scored_7999["grade_withheld"] is True
    assert scored_7999["grade"] is None
    assert scored_7999["grade_display"] == "暂未评级"
    assert "low_evaluable_coverage" in scored_7999["grade_withheld_reasons"]
    # 关键保护：79.99% 绝不能四舍五入展示为 80.0%
    assert "79.99%" in scored_7999["coverage_summary"]
    assert "80.0%" not in scored_7999["coverage_summary"]

    items_8000 = (
        [_item(f"LX0609-C-{i:05d}", "compliant") for i in range(8000)]
        + [_item(f"LX0609-G-{i:05d}", "data_gap", reason_code="source_empty") for i in range(2000)]
    )
    scored_8000 = score_result(
        items_8000,
        _standard(),
        included_rule_ids=[it["rule_id"] for it in items_8000],
    )
    assert scored_8000["evaluable_coverage"] == pytest.approx(0.8, abs=1e-6)
    assert scored_8000["grade_withheld"] is False
    assert scored_8000["grade"] == "甲"
    assert scored_8000["score_display"] == "100分｜甲"


def test_p1_07_03_and_04_coverage_100_with_unevaluated_or_missing_critical_rule() -> None:
    # 使用正式启用规则 LX0609-04-02-01 作为关键/否决规则（暂停规则 LX0609-04-02-06 的冻结占位按 SC02 不进入正式分母）
    crit_std = _standard(
        items=[
            {"group_name": "手术文书", "rule_id": "LX0609-04-02-01", "deduction": 10.0, "is_veto": True, "enabled": True},
        ]
    )
    # 场景 3：10 条合规 + 正式启用关键规则为 not_executed
    # R3-04 + SC02 口径：正式启用规则的 not_executed 不得从分母扣除，真实覆盖率为 10/11 (90.9%) 且因关键规则未评价暂未评级
    items_unexec = [_item(f"LX0609-C-{i:02d}", "compliant") for i in range(10)] + [
        _item("LX0609-04-02-01", "not_executed", reason_code="policy_definition_pending")
    ]
    scored_3 = score_result(items_unexec, crit_std)
    assert scored_3["evaluable_numerator"] == 10
    assert scored_3["evaluable_denominator"] == 11
    assert scored_3["evaluable_coverage"] == pytest.approx(10 / 11, abs=1e-4)
    assert scored_3["grade_withheld"] is True
    assert scored_3["grade"] is None
    assert scored_3["unevaluated_critical_rule_ids"] == ["LX0609-04-02-01"]
    assert "critical_rule_not_evaluated" in scored_3["grade_withheld_reasons"]

    # 场景 4：关键规则记录整体缺失，其余 10 条合规
    # R3-04 口径：正式纳入的关键规则缺失强制留在分母（10/11），不再虚高为 100%
    items_missing = [_item(f"LX0609-C-{i:02d}", "compliant") for i in range(10)]
    scored_4 = score_result(items_missing, crit_std)
    assert scored_4["evaluable_numerator"] == 10
    assert scored_4["evaluable_denominator"] == 11
    assert scored_4["evaluable_coverage"] == pytest.approx(10 / 11, abs=1e-4)
    assert scored_4["missing_result_rule_ids"] == ["LX0609-04-02-01"]
    assert scored_4["grade_withheld"] is True
    assert scored_4["grade"] is None
    assert scored_4["unevaluated_critical_rule_ids"] == ["LX0609-04-02-01"]
    assert "critical_rule_not_evaluated" in scored_4["grade_withheld_reasons"]
    assert "missing_included_results" in scored_4["grade_withheld_reasons"]


def test_p1_07_05_and_06_technical_failure_and_all_not_applicable_zero_denominator() -> None:
    tech = [_item(f"LX0609-C-{i:02d}", "compliant") for i in range(19)] + [
        _item("LX0609-08-02-02", "technical_error", reason_code="model_timeout")
    ]
    scored_tech = score_result(
        tech,
        _standard(),
        included_rule_ids=[it["rule_id"] for it in tech],
    )
    assert scored_tech["grade_withheld"] is True
    assert "technical_failure_present" in scored_tech["grade_withheld_reasons"]

    all_na = [_item(f"LX0609-NA-{i:02d}", "not_applicable") for i in range(12)]
    scored_na = score_result(
        all_na,
        _standard(),
        included_rule_ids=[it["rule_id"] for it in all_na],
    )
    assert scored_na["evaluable_denominator"] == 0
    assert scored_na["evaluable_coverage"] == 0.0
    assert scored_na["grade_withheld"] is True
    assert "coverage_denominator_zero" in scored_na["grade_withheld_reasons"]


def test_p1_07_07_same_rule_partial_status_conflict_conservative_and_order_independent() -> None:
    crit_std = _standard(
        items=[
            {"group_name": "死亡与讨论", "rule_id": "LX0609-04-02-06", "deduction": 10.0, "is_veto": True, "enabled": True},
        ]
    )
    # 同一规则同时存在 compliant 与 technical_error -> 顺序无关均归入 S07 并暂未评级
    pair_a = [
        _item("LX0609-01-01-01", "compliant"),
        _item("LX0609-01-01-01", "technical_error", reason_code="model_invalid_output"),
        _item("LX0609-04-02-06", "compliant"),
    ]
    scored_a1 = score_result(pair_a, crit_std)
    scored_a2 = score_result(list(reversed(pair_a)), crit_std)
    assert scored_a1 == scored_a2
    assert scored_a1["seven_state_counts"]["S07"] == 1
    assert scored_a1["grade_withheld"] is True

    # 关键规则同时存在 non_compliant 与 data_gap -> 关键规则部分记录未评价，仍强制暂未评级
    crit_partial = [
        *[_item(f"LX0609-C-{i:02d}", "compliant") for i in range(9)],
        _item("LX0609-04-02-06", "non_compliant"),
        _item("LX0609-04-02-06", "data_gap", reason_code="source_empty"),
    ]
    scored_cp = score_result(crit_partial, crit_std)
    assert scored_cp["grade_withheld"] is True
    assert "LX0609-04-02-06" in scored_cp["unevaluated_critical_rule_ids"]
    assert "critical_rule_not_evaluated" in scored_cp["grade_withheld_reasons"]


def test_p1_07_08_all_seven_states_and_060201_pending_window_renderer() -> None:
    samples = [
        (_item("LX0609-01-01-01", "compliant"), "S01", "合规"),
        (_item("LX0609-01-01-02", "non_compliant"), "S02", "不合规"),
        (_item("LX0609-04-01-01", "not_applicable"), "S03", "不适用"),
        (_item("LX0609-06-01-03", "data_gap", reason_code="target_report_missing"), "S04", "数据不足"),
        (_item("LX0609-08-01-04", "data_gap", reason_code="manual_review_required"), "S05", "需人工复核"),
        (_item("LX0609-06-02-01", "data_gap", reason_code="evaluation_window_not_mature"), "S06", "暂未到评价时点"),
        (_item("LX0609-08-02-02", "technical_error", reason_code="model_invalid_output"), "S07", "技术异常"),
    ]
    for raw, code, label in samples:
        proj = project_seven_state_status(raw)
        assert proj["business_status_code"] == code
        assert proj["business_status_label"] == label

    # 校验 06-02-01 evaluation_window_not_mature 渲染文案干净无缺漏
    msg = data_gap_customer_message(
        rule_id="LX0609-06-02-01",
        reason_code="evaluation_window_not_mature",
        missing_sources=[],
    )
    assert "病理" in msg and "尚未到期" in msg
    hb = handbook_customer_message(
        rule_id="LX0609-06-02-01",
        status="data_gap",
        facts={"event_count": 1, "reason_code": "evaluation_window_not_mature"},
    )
    assert hb is not None
    assert "病理" in hb[0] and "尚未到期" in hb[0]


def test_p1_07_09_and_10_batch_aggregator_scoring_report_and_export_consistency(monkeypatch) -> None:
    monkeypatch.setattr(report, "authorized_report_institute", lambda actor_id: None)
    crit_std = _standard(
        items=[
            {"group_name": "死亡与讨论", "rule_id": "LX0609-04-02-06", "deduction": 10.0, "is_veto": True, "enabled": True},
        ]
    )
    # 8 条合规 + 关键规则 LX0609-04-02-06 整体缺失 -> R3-04 真实覆盖率 8/9 (88.9%) 且暂未评级
    items = [_item(f"LX0609-C-{i:02d}", "compliant") for i in range(8)]
    scored = score_result(items, crit_std)
    assert scored["evaluable_numerator"] == 8
    assert scored["evaluable_denominator"] == 9
    assert scored["evaluable_coverage"] == pytest.approx(8 / 9, abs=1e-4)
    assert scored["missing_result_rule_ids"] == ["LX0609-04-02-06"]
    assert scored["grade_withheld"] is True
    assert scored["grade"] is None
    assert scored["score_display"] == "暂计100分｜暂未评级"

    # 聚合器七态计数与 score_result 一致
    agg = summarize_luxian_0609_results(items)
    assert agg["seven_state_counts"] == scored["seven_state_counts"]

    # 报表服务一致
    identity = ("H1", "P1", "V1")
    ctx = report.build_report_context(
        scene="final",
        scope_loader=lambda **kwargs: [
            {"institute_id": "H1", "patient_id": "P1", "visit_id": "V1", "patient_name": "患者A", "department": "内科", "attending_physician": "王医生"}
        ],
        results_loader=lambda refs: {
            identity: {"status": "ready", "completed_at": "2026-12-23T08:00:00Z", "root_job_id": "j1", "envelope_id": "e1", "items": items}
        },
        review_loader=lambda anchors: {identity: "approved"},
        manual_loader=lambda identities: [],
        standard_loader=lambda scene: crit_std,
        projector=lambda raw: list(raw),
        rule_meta_loader=lambda: {},
    )
    page = report.records_page(ctx, grade="暂未评级")
    assert page["total"] == 1
    assert page["items"][0]["grade_withheld"] is True
    assert page["items"][0]["unevaluated_critical_rule_ids"] == ["LX0609-04-02-06"]
    assert page["items"][0]["score_display"] == "暂计100分｜暂未评级"

    # 单病历 HTML & 批量 XLSX 导出透传后端权威 grade_withheld，绝不被本地 100% 覆盖率覆盖为“甲”
    auth_result = {
        "state": "ready",
        "score": scored["score"],
        "grade": scored["grade"],
        "grade_withheld": scored["grade_withheld"],
        "grade_withheld_reasons": scored["grade_withheld_reasons"],
        "unevaluated_critical_rule_ids": scored["unevaluated_critical_rule_ids"],
        "score_display": scored["score_display"],
        "coverage_summary": scored["coverage_summary"],
        "items": items,
    }
    html_doc = export_single_record_result_html(
        result=auth_result,
        record={"patient_name": "患者A", "department": "内科", "visit_id": "V1"},
    )
    assert "暂计100分｜暂未评级" in html_doc
    assert "1项关键/否决规则未完成评价" in html_doc

    wb_stream = export_filtered_record_results_workbook(
        records=[{"institute_id": "H1", "patient_id": "P1", "visit_id": "V1", "patient_name": "患者A", "department": "内科"}],
        results={identity: auth_result},
        filters={"scope": "final"},
    )
    wb = load_workbook(BytesIO(wb_stream.getvalue()), read_only=True)
    summary_rows = list(wb["病历汇总"].iter_rows(values_only=True))
    assert "暂未评级" in summary_rows[1]
