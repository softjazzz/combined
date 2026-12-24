"""MEDQC-611-BUSINESS-FIX-01 工作包 E 永久回归测试：
- 七态结果投影（S01–S07）与具体原因副标题（零“待核实”泛化、严禁技术异常误判医生违规）
- 跨规则同事件防重复扣分（06-01-01/04/05、06-03-03/04、06-04-01/02、04-02-06/08/09、显式联动键，且独立临床缺陷绝不误合并）
- #15 B 低覆盖病历评分与最终等级保护（分母为0、79.9% vs 80.0% 精确边界、正式否决规则未评、任意技术异常、全链路一致）
"""

from __future__ import annotations

import csv
import io
from io import BytesIO
from typing import Any

import pytest
from openpyxl import load_workbook

from app.services import record_quality_report_service as report
from app.services.defect_export_service import DefectExportService
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_canonical_result,
    validate_luxian_0609_published_customer_display_facts,
)
from app.services.luxian_0609.customer_renderer import (
    project_saved_item_for_role,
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
    score_result,
)
from app.services.special_report_scoring_service import score_special_report_cases


BANDS = [
    {"name": "甲", "min_score": 90, "max_score": 100},
    {"name": "乙", "min_score": 75, "max_score": 90},
    {"name": "丙", "min_score": 0, "max_score": 75},
]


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
        "id": "std-wp-e",
        "name": "终末评分标准",
        "scene": "final",
        "status": "active",
        "version_seq": 1,
        "binding_version_seq": 1,
        "binding_purpose": "special_report",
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
# 1. 七态结果投影与具体原因说明
# ===========================================================================


@pytest.mark.parametrize(
    ("raw", "expected_code", "expected_label", "expected_summary"),
    [
        (_item("LX0609-01-01-01", "compliant"), "S01", "合规", "合规"),
        (_item("LX0609-01-01-01", "non_compliant"), "S02", "不合规", "不合规"),
        (_item("LX0609-04-01-01", "not_applicable"), "S03", "不适用", "不适用"),
        (
            _item("LX0609-06-01-03", "data_gap", reason_code="target_report_missing"),
            "S04",
            "数据不足",
            "数据不足·缺少检查报告",
        ),
        (
            _item("LX0609-10-01-01", "data_gap", reason_code="source_readiness_unproven"),
            "S04",
            "数据不足",
            "数据不足·无法确认经治医师变更",
        ),
        (
            _item("LX0609-02-01-02", "data_gap", reason_code="positive_assertion_not_explicit"),
            "S04",
            "数据不足",
            "数据不足·缺少查房医师职称依据",
        ),
        (
            _item("LX0609-03-01-05", "data_gap", reason_code="source_empty"),
            "S04",
            "数据不足",
            "数据不足·未取得有效会诊意见",
        ),
        (
            _item("LX0609-08-01-04", "data_gap", reason_code="manual_review_required"),
            "S05",
            "需人工复核",
            "需人工复核·恶性肿瘤诊断存在冲突",
        ),
        (
            _item("LX0609-08-01-04", "data_gap", reason_code="association_failed"),
            "S05",
            "需人工复核",
            "需人工复核·恶性肿瘤诊断存在冲突",
        ),
        (
            _item("LX0609-06-02-01", "data_gap", reason_code="evaluation_window_not_mature"),
            "S06",
            "暂未到评价时点",
            "暂未到评价时点·病理报告尚未到期",
        ),
        (
            _item("LX0609-06-02-03", "data_gap", reason_code="evaluation_window_not_mature"),
            "S06",
            "暂未到评价时点",
            "暂未到评价时点·病理报告尚未到期",
        ),
        (
            _item(
                "LX0609-08-02-02",
                "technical_error",
                reason_code="model_invalid_output",
                metadata={"model_failure_diagnostics": {"validation_codes": ["evidence_grounding_failed"]}},
            ),
            "S07",
            "技术异常",
            "技术异常·模型引用证据校验失败",
        ),
    ],
)
def test_seven_state_projection_and_concrete_reason_subtitles(
    raw: dict[str, Any],
    expected_code: str,
    expected_label: str,
    expected_summary: str,
) -> None:
    projected = project_seven_state_status(raw)
    assert projected["business_status_code"] == expected_code
    assert projected["business_status_label"] == expected_label
    assert projected["business_reason_summary"] == expected_summary
    assert "待核实" not in projected["business_reason_summary"]


def test_technical_error_never_projects_to_doctor_violation_or_manual_review() -> None:
    for reason in ("model_invalid_output", "evidence_grounding_failed", "schema_mismatch", "model_timeout"):
        row = _item("LX0609-08-02-02", "technical_error", reason_code=reason)
        proj = project_seven_state_status(row)
        assert proj["business_status_code"] == "S07"
        assert proj["business_status"] == "technical_failure"
        assert proj["business_status_code"] not in {"S02", "S05"}
        # 即使底层误填了 non_compliant 但 reason_code 属技术失败，也绝不归为医生违规
        misrouted = _item("LX0609-08-02-02", "non_compliant", reason_code=reason)
        assert project_seven_state_status(misrouted)["business_status_code"] == "S07"


def test_finalizer_and_role_projection_keep_canonical_status_backward_compatible() -> None:
    finalized = finalize_luxian_0609_canonical_result(
        {
            "rule_id": "LX0609-06-02-03",
            "status": "data_gap",
            "reason_code": "evaluation_window_not_mature",
        }
    )
    assert finalized["status"] == "data_gap"
    assert finalized["result_status"] == "data_gap"
    assert finalized["is_compliant"] is None
    assert finalized["business_status_code"] == "S06"
    assert finalized["business_status_label"] == "暂未到评价时点"
    assert finalized["business_reason_summary"] == "暂未到评价时点·病理报告尚未到期"

    finalized_handoff = finalize_luxian_0609_canonical_result(
        {"rule_id": "LX0609-10-01-01", "status": "data_gap", "reason_code": "source_empty"}
    )
    saved_admin = project_saved_item_for_role(finalized_handoff, role="admin")
    assert saved_admin["status"] == "data_gap"
    assert saved_admin["business_status_code"] == "S04"
    assert saved_admin["business_reason_summary"] == "数据不足·无法确认经治医师变更"
    # 受限医生视图不透传 data_gap_subcode / data_gap_details，且未定稿原始对象不被改写
    raw_confirmed = {"rule_id": "LX0609-01-01-01", "status": "non_compliant", "is_confirmed_issue": True}
    assert project_saved_item_for_role(raw_confirmed, role="doctor") == raw_confirmed
    assert "data_gap_subcode" not in project_saved_item_for_role(
        {**raw_confirmed, "data_gap_subcode": "D08"}, role="doctor"
    )


def test_finalizer_accepts_wp_c_dedup_linkage_keys_in_display_facts() -> None:
    validated = validate_luxian_0609_published_customer_display_facts(
        rule_id="LX0609-06-01-05",
        status="data_gap",
        reason_code="source_readiness_unproven",
        raw={
            "dedup_group_key": "ct_mri:exam-001",
            "linked_primary_rule_id": "LX0609-06-01-04",
            "is_deduction_counted": False,
            "linked_defect_note": "已由主责规则 LX0609-06-01-04 扣分，不重复扣分",
        },
    )
    assert validated == {
        "dedup_group_key": "ct_mri:exam-001",
        "linked_primary_rule_id": "LX0609-06-01-04",
        "is_deduction_counted": False,
        "linked_defect_note": "已由主责规则 LX0609-06-01-04 扣分，不重复扣分",
    }
    with pytest.raises(ValueError):
        validate_luxian_0609_published_customer_display_facts(
            rule_id="LX0609-06-01-05",
            status="data_gap",
            reason_code="source_readiness_unproven",
            raw={"is_deduction_counted": "false"},
        )


# ===========================================================================
# 2. 跨规则同事件防重复扣分 & 独立临床缺陷不误合并
# ===========================================================================


def test_cross_rule_dedup_ct_mri_culture_critical_value_and_explicit_links() -> None:
    # R3-03 口径：CT/MRI 同一次检查中，06-01-01（医嘱与病程实质性矛盾）为独立缺陷扣 2.0，
    # 06-01-04（结果未记录）为主责扣 3.0，06-01-05（阳性结果未分析）同事件免重扣 -> 总分 95.0
    ct_items = [
        _item("LX0609-06-01-01", "non_compliant", customer_display_facts={"event_key": "exam-001"}),
        _item("LX0609-06-01-04", "non_compliant", customer_display_facts={"event_key": "exam-001"}),
        _item("LX0609-06-01-05", "non_compliant", customer_display_facts={"event_key": "exam-001"}),
    ]
    ct_scored = score_result(ct_items, _standard())
    assert ct_scored["score"] == 95.0
    assert [d["rule_id"] for d in ct_scored["deductions"]] == [
        "LX0609-06-01-01",
        "LX0609-06-01-04",
    ]
    assert {s["rule_id"] for s in ct_scored["suppressed_deductions"]} == {
        "LX0609-06-01-05",
    }
    assert all(
        "已由主责规则 LX0609-06-01-04 扣分，不重复扣分" in s["suppression_note"]
        for s in ct_scored["suppressed_deductions"]
    )
    # 顺序无关
    assert score_result(list(reversed(ct_items)), _standard()) == ct_scored

    # 培养同一次检验 06-03-03/04 -> 仅 06-03-03 扣一次 (3.0)
    culture_scored = score_result(
        [
            _item("LX0609-06-03-03", "non_compliant", customer_display_facts={"lab_id": "LAB-01"}),
            _item("LX0609-06-03-04", "non_compliant", customer_display_facts={"lab_id": "LAB-01"}),
        ],
        _standard(),
    )
    assert culture_scored["score"] == 97.0
    assert [d["rule_id"] for d in culture_scored["deductions"]] == ["LX0609-06-03-03"]
    assert [s["rule_id"] for s in culture_scored["suppressed_deductions"]] == ["LX0609-06-03-04"]

    # 若仅 06-03-04 违规（03 已合规，说明已记结果但未分析）-> 06-03-04 独立正常扣分 (2.0)
    culture_04_only = score_result(
        [
            _item("LX0609-06-03-03", "compliant", customer_display_facts={"lab_id": "LAB-01"}),
            _item("LX0609-06-03-04", "non_compliant", customer_display_facts={"lab_id": "LAB-01"}),
        ],
        _standard(),
    )
    assert culture_04_only["score"] == 98.0
    assert [d["rule_id"] for d in culture_04_only["deductions"]] == ["LX0609-06-03-04"]
    assert culture_04_only["suppressed_deductions"] == []

    # 危急值同一次事件 06-04-01/02 -> 仅 06-04-02 扣一次 (4.0)
    cv_scored = score_result(
        [
            _item("LX0609-06-04-01", "non_compliant", customer_display_facts={"critical_value_id": "CV-01"}),
            _item("LX0609-06-04-02", "non_compliant", customer_display_facts={"critical_value_id": "CV-01"}),
        ],
        _standard(),
    )
    assert cv_scored["score"] == 96.0
    assert [d["rule_id"] for d in cv_scored["deductions"]] == ["LX0609-06-04-02"]
    assert [s["rule_id"] for s in cv_scored["suppressed_deductions"]] == ["LX0609-06-04-01"]

    # 显式 dedup_group_key + linked_primary_rule_id + 可靠一致 event_key 联动防重（R3-03 要求可靠事件身份）
    explicit_std = _standard(
        items=[
            {"group_name": "通用", "rule_id": "LX0609-CUSTOM-A", "deduction": 4.0, "is_veto": False, "enabled": True},
            {"group_name": "通用", "rule_id": "LX0609-CUSTOM-B", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    explicit_scored = score_result(
        [
            _item(
                "LX0609-CUSTOM-A",
                "non_compliant",
                customer_display_facts={
                    "dedup_group_key": "grp-x",
                    "event_key": "evt-custom-01",
                    "is_deduction_counted": True,
                },
            ),
            _item(
                "LX0609-CUSTOM-B",
                "non_compliant",
                customer_display_facts={
                    "dedup_group_key": "grp-x",
                    "event_key": "evt-custom-01",
                    "linked_primary_rule_id": "LX0609-CUSTOM-A",
                    "is_deduction_counted": False,
                },
            ),
        ],
        explicit_std,
    )
    assert explicit_scored["score"] == 96.0
    assert [d["rule_id"] for d in explicit_scored["deductions"]] == ["LX0609-CUSTOM-A"]
    assert len(explicit_scored["suppressed_deductions"]) == 1


def test_independent_clinical_defects_are_never_wrongly_merged() -> None:
    # 死亡记录缺失 (04-02-06) 与 7 天死亡讨论记录缺失 (09-02-01) 是独立临床缺陷，必须分别扣分！
    # 同时 04-02-08 / 04-02-09 作为缺死亡记录的连带规则不重复扣分。
    death_items = [
        _item("LX0609-04-02-06", "non_compliant"),
        _item("LX0609-04-02-08", "non_compliant"),
        _item("LX0609-04-02-09", "non_compliant"),
        _item("LX0609-09-02-01", "non_compliant"),
    ]
    scored = score_result(death_items, _standard())
    assert scored["score"] == 90.0  # 100 - 5(04-02-06) - 5(09-02-01)
    assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-04-02-06", "LX0609-09-02-01"]
    assert {s["rule_id"] for s in scored["suppressed_deductions"]} == {
        "LX0609-04-02-08",
        "LX0609-04-02-09",
    }

    # 不同 event_key 的检查缺陷不合并
    distinct_events = [
        _item("LX0609-06-01-01", "non_compliant", customer_display_facts={"event_key": "exam-A"}),
        _item("LX0609-06-01-04", "non_compliant", customer_display_facts={"event_key": "exam-B"}),
    ]
    distinct_scored = score_result(distinct_events, _standard())
    assert distinct_scored["score"] == 95.0
    assert distinct_scored["suppressed_deductions"] == []


# ===========================================================================
# 3. #15 B 低覆盖病历评分与最终等级保护（全链路一致）
# ===========================================================================


def test_zero_denominator_never_outputs_100_percent_coverage_or_formal_grade() -> None:
    # 情况 1: 0 条规则且标准无启用项 -> 分母为 0
    empty_std_scored = score_result([], _standard(items=[]))
    assert empty_std_scored["evaluable_coverage"] == 0.0
    assert empty_std_scored["evaluable_denominator"] == 0
    assert empty_std_scored["grade_withheld"] is True
    assert empty_std_scored["grade"] is None
    assert empty_std_scored["grade_display"] == "暂未评级"
    assert empty_std_scored["score_display"] == "暂计100分｜暂未评级"
    assert "coverage_denominator_zero" in empty_std_scored["grade_withheld_reasons"]

    # 情况 1b: 标准有 11 条正式启用规则但返回 0 条 -> R3-04 分母为 11，覆盖率 0.0%，缺失 11 项
    empty_with_std = score_result([], _standard())
    assert empty_with_std["evaluable_denominator"] == 11
    assert empty_with_std["evaluable_coverage"] == 0.0
    assert empty_with_std["missing_result_count"] == 11
    assert empty_with_std["grade_withheld"] is True
    assert "missing_included_results" in empty_with_std["grade_withheld_reasons"]

    # 情况 2: 全部正式纳入规则均为 confirmed not_applicable -> 分母同样为 0
    all_na = [_item(f"LX0609-NA-{idx:02d}", "not_applicable") for idx in range(10)]
    na_scored = score_result(
        all_na,
        _standard(),
        included_rule_ids=[it["rule_id"] for it in all_na],
    )
    assert na_scored["evaluable_coverage"] == 0.0
    assert na_scored["evaluable_denominator"] == 0
    assert na_scored["grade_withheld"] is True
    assert na_scored["grade"] is None
    assert na_scored["grade_display"] == "暂未评级"


def test_coverage_exact_boundary_79_9_withheld_vs_80_0_graded() -> None:
    # 构造精准 799/1000 = 79.9% vs 800/1000 = 80.0%（另附 50 条 S03 不适用验证分母剔除 S03）
    na_items = [_item(f"LX0609-NA-{i:04d}", "not_applicable") for i in range(50)]
    items_799 = (
        [_item(f"LX0609-C-{i:04d}", "compliant") for i in range(799)]
        + [_item(f"LX0609-G-{i:04d}", "data_gap", reason_code="source_empty") for i in range(201)]
        + na_items
    )
    scored_799 = score_result(
        items_799,
        _standard(),
        included_rule_ids=[it["rule_id"] for it in items_799],
    )
    assert scored_799["evaluable_denominator"] == 1000
    assert scored_799["evaluable_coverage"] == pytest.approx(0.799, abs=1e-6)
    assert scored_799["grade_withheld"] is True
    assert scored_799["grade"] is None
    assert scored_799["grade_display"] == "暂未评级"
    assert "low_evaluable_coverage" in scored_799["grade_withheld_reasons"]

    items_800 = (
        [_item(f"LX0609-C-{i:04d}", "compliant") for i in range(800)]
        + [_item(f"LX0609-G-{i:04d}", "data_gap", reason_code="source_empty") for i in range(200)]
        + na_items
    )
    scored_800 = score_result(
        items_800,
        _standard(),
        included_rule_ids=[it["rule_id"] for it in items_800],
    )
    assert scored_800["evaluable_denominator"] == 1000
    assert scored_800["evaluable_coverage"] == pytest.approx(0.8, abs=1e-6)
    assert scored_800["grade_withheld"] is False
    assert scored_800["grade"] == "甲"
    assert scored_800["grade_display"] == "甲"
    assert scored_800["score_display"] == "100分｜甲"


def test_low_coverage_42_9_and_20_data_gap_display_matches_contract() -> None:
    # 15 合规 + 20 数据不足 + 17 不适用 => 分母 35，分子 15 => 15/35 = 42.857% -> 42.9%
    items = (
        [_item(f"LX0609-C-{i:02d}", "compliant") for i in range(15)]
        + [_item(f"LX0609-G-{i:02d}", "data_gap", reason_code="source_empty") for i in range(20)]
        + [_item(f"LX0609-NA-{i:02d}", "not_applicable") for i in range(17)]
    )
    scored = score_result(
        items,
        _standard(),
        included_rule_ids=[it["rule_id"] for it in items],
    )
    assert scored["score"] == 100.0
    assert scored["grade"] is None
    assert scored["grade_withheld"] is True
    assert scored["score_display"] == "暂计100分｜暂未评级"
    assert "可评价覆盖率42.9%" in scored["coverage_summary"]
    assert "20项数据不足" in scored["coverage_summary"]


def test_critical_veto_rule_not_evaluated_and_no_invented_critical_list() -> None:
    # 1. 标准无正式关键/否决规则配置：绝不自行发明名单，但元数据必须单列配置缺口
    no_veto_std = _standard(
        items=[{"group_name": "通用", "rule_id": "LX0609-01-01-01", "deduction": 2.0, "is_veto": False, "enabled": True}]
    )
    scored_no_veto = score_result([_item("LX0609-01-01-01", "compliant")], no_veto_std)
    assert scored_no_veto["grade_withheld"] is False
    assert scored_no_veto["grade"] == "甲"
    assert scored_no_veto["critical_rule_config_status"] == "not_configured"
    assert scored_no_veto["critical_rule_config_gap"]

    # 2. 标准存在正式配置的否决规则 LX0609-04-02-06，但该规则为 data_gap -> 即使整体覆盖率 >=80% 也必须暂未评级
    veto_std = _standard(
        items=[
            {"group_name": "死亡与讨论", "rule_id": "LX0609-04-02-06", "deduction": 10.0, "is_veto": True, "enabled": True},
        ]
    )
    items = [_item(f"LX0609-C-{i:02d}", "compliant") for i in range(9)] + [
        _item("LX0609-04-02-06", "data_gap", reason_code="source_readiness_unproven")
    ]
    scored_veto_gap = score_result(items, veto_std)
    assert scored_veto_gap["evaluable_coverage"] == pytest.approx(0.9, abs=1e-6)
    assert scored_veto_gap["grade_withheld"] is True
    assert scored_veto_gap["grade"] is None
    assert "critical_rule_not_evaluated" in scored_veto_gap["grade_withheld_reasons"]
    assert scored_veto_gap["unevaluated_critical_rule_ids"] == ["LX0609-04-02-06"]

    # 3. 任意 technical_failure > 0（即使覆盖率 98%）-> 必须暂未评级
    tech_items = [_item(f"LX0609-C-{i:02d}", "compliant") for i in range(49)] + [
        _item("LX0609-08-02-02", "technical_error", reason_code="model_invalid_output")
    ]
    scored_tech = score_result(
        tech_items,
        no_veto_std,
        included_rule_ids=[it["rule_id"] for it in tech_items],
    )
    assert scored_tech["evaluable_coverage"] == pytest.approx(0.98, abs=1e-6)
    assert scored_tech["grade_withheld"] is True
    assert scored_tech["grade"] is None
    assert "technical_failure_present" in scored_tech["grade_withheld_reasons"]


def test_full_chain_consistency_scoring_report_aggregator_and_all_exports(monkeypatch) -> None:
    monkeypatch.setattr(report, "authorized_report_institute", lambda actor_id: None)
    std = _standard()
    case_items = [
        _item("LX0609-06-01-04", "non_compliant", conclusion="CT报告后24小时未记录病程", customer_display_facts={"event_key": "exam-101"}),
        _item("LX0609-06-01-05", "non_compliant", conclusion="阳性CT结果未分析", customer_display_facts={"event_key": "exam-101"}),
        _item("LX0609-06-02-01", "data_gap", reason_code="evaluation_window_not_mature", conclusion="病理报告尚未到期"),
        _item("LX0609-10-01-01", "data_gap", reason_code="source_empty", conclusion="未取得经治医师变更记录"),
        _item("LX0609-08-01-04", "data_gap", reason_code="manual_review_required", conclusion="恶性肿瘤诊断存在冲突"),
        _item("LX0609-08-02-02", "technical_error", reason_code="evidence_grounding_failed", conclusion="执行未完成"),
        _item("LX0609-01-01-01", "compliant", conclusion="入院记录按时完成"),
    ]

    # 1. scoring_service
    scored = score_result(case_items, std)
    assert scored["score"] == 97.0  # 仅 06-01-04 扣 3 分，06-01-05 免重扣
    assert scored["grade"] is None
    assert scored["grade_withheld"] is True
    assert scored["score_display"] == "暂计97分｜暂未评级"

    # 2. special_report_scoring_service
    identity = ("H1", "P1", "V1")
    special_states, _ = score_special_report_cases(
        {
            identity: {
                "status": "ready",
                "rule_set_key": report.LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": "2026-06-09",
                "envelope_id": "env-1",
                "department_name": "内科",
                "items": case_items,
            }
        },
        standard_loader=lambda _: std,
    )
    assert special_states[identity]["report_score"] == 97.0
    assert special_states[identity]["report_grade"] is None
    assert special_states[identity]["report_grade_withheld"] is True
    assert special_states[identity]["report_score_display"] == "暂计97分｜暂未评级"

    # 3. record_quality_report_service (summarize + records_page + export_csv)
    ctx = report.build_report_context(
        scene="final",
        scope_loader=lambda **kwargs: [
            {
                "institute_id": "H1",
                "patient_id": "P1",
                "visit_id": "V1",
                "patient_name": "测试病例",
                "department": "内科",
                "attending_physician": "张医生",
            }
        ],
        results_loader=lambda refs: {
            identity: {
                "status": "ready",
                "completed_at": "2026-12-23T08:00:00Z",
                "root_job_id": "job-1",
                "envelope_id": "env-1",
                "items": case_items,
            }
        },
        review_loader=lambda anchors: {identity: "pending_review"},
        manual_loader=lambda identities: [],
        standard_loader=lambda scene: std,
        projector=lambda items: list(items),
        rule_meta_loader=lambda: {
            "LX0609-06-01-04": {"rule_name": "CT结果24h记录", "document": "病程记录", "defect_level": "一般"},
        },
    )
    summary = report.summarize(ctx)
    assert summary["kpis"]["auto_defect_total"] == 1  # 去重后仅主责 06-01-04 计入
    assert summary["kpis"]["grade_withheld_total"] == 1
    assert summary["score_standard"]["critical_rule_config_status"] == "not_configured"
    assert summary["score_standard"]["critical_rule_config_gap"]
    assert any(g["grade"] == "暂未评级" and g["count"] == 1 for g in summary["grade_distribution"])

    page = report.records_page(ctx, grade="暂未评级")
    assert page["total"] == 1
    assert page["items"][0]["grade"] is None
    assert page["items"][0]["grade_withheld"] is True
    assert page["items"][0]["score_display"] == "暂计97分｜暂未评级"

    csv_bytes = report.export_csv(ctx, sheet="records")
    csv_rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
    assert csv_rows[0]["评级展示"] == "暂未评级"
    assert "数据不足" in csv_rows[0]["覆盖与保护说明"]

    # 4. luxian_0609_result_aggregator
    agg = summarize_luxian_0609_results(case_items)
    assert agg["grade_withheld"] is True
    assert agg["suppressed_deduction_count"] == 1
    assert agg["seven_state_counts"] == {
        "S01": 1,
        "S02": 2,
        "S03": 0,
        "S04": 1,
        "S05": 1,
        "S06": 1,
        "S07": 1,
    }

    # 5. luxian_0609_result_export_service (HTML + XLSX)
    single_html = export_single_record_result_html(
        result={"state": "ready", "score": 97.0, "rule_set_version": "2026-06-09", "items": case_items},
        record={"patient_name": "测试病例", "department": "内科", "visit_id": "V1"},
    )
    assert "暂计97分｜暂未评级" in single_html
    assert "暂未到评价时点·病理报告尚未到期" in single_html
    assert "数据不足·无法确认经治医师变更" in single_html
    assert "需人工复核·恶性肿瘤诊断存在冲突" in single_html
    assert "技术异常·模型引用证据校验失败" in single_html
    assert "已由主责规则 LX0609-06-01-04 扣分，不重复扣分" in single_html
    assert "reason_code" not in single_html

    wb_stream = export_filtered_record_results_workbook(
        records=[{"institute_id": "H1", "patient_id": "P1", "visit_id": "V1", "patient_name": "测试病例", "department": "内科"}],
        results={identity: {"state": "ready", "items": case_items}},
        filters={"scope": "final"},
    )
    wb = load_workbook(BytesIO(wb_stream.getvalue()), read_only=True)
    summary_ws = list(wb["病历汇总"].iter_rows(values_only=True))
    assert "暂未评级" in summary_ws[1]
    details_ws = "\n".join(str(v) for row in wb["全部规则结果"].iter_rows(values_only=True) for v in row if v)
    assert "已由主责规则 LX0609-06-01-04 扣分，不重复扣分" in details_ws
    assert "暂未到评价时点·病理报告尚未到期" in details_ws

    # 6. qc_workspace/export_service (HTML + CSV + XLSX)
    ws_items = [{**item, "record_ref": "rec_1"} for item in case_items]
    ws_rows = [
        ["rec_1", item["rule_id"], item["rule_name"], item["status"], item["reason_code"], item.get("conclusion", ""), "", ""]
        for item in ws_items
    ]
    ws_summary = {"operation_ref": "op-1", "record_count": 1, "result_count": len(ws_items), "issue_records": 1, "status_counts": {}}
    ws_html = render_customer_safe_html(items=ws_items, rows=ws_rows, summary=ws_summary)
    assert "暂未评级" in ws_html
    assert "已由主责规则 LX0609-06-01-04 扣分，不重复扣分" in ws_html
    ws_csv = render_customer_safe_csv(items=ws_items, rows=ws_rows, summary=ws_summary).getvalue()
    assert "暂未到评价时点·病理报告尚未到期" in ws_csv
    assert "已由主责规则 LX0609-06-01-04 扣分，不重复扣分" in ws_csv
    ws_xlsx = load_workbook(BytesIO(render_customer_safe_workbook(items=ws_items, rows=ws_rows, summary=ws_summary).getvalue()), read_only=True)
    ws_all_text = "\n".join(str(v) for row in ws_xlsx["全部明细"].iter_rows(values_only=True) for v in row if v)
    assert "已由主责规则 LX0609-06-01-04 扣分，不重复扣分" in ws_all_text

    # 7. defect_export_service (CSV + XLSX)
    defect_svc = DefectExportService()
    annotated = defect_svc.annotate_cross_rule_dedup(
        [
            {"record_id": "V1", "rule_id": "LX0609-06-01-04", "rule_name": "CT24h记录", "description": "未记", "event_key": "exam-101"},
            {"record_id": "V1", "rule_id": "LX0609-06-01-05", "rule_name": "CT阳性分析", "description": "未分析", "event_key": "exam-101"},
        ]
    )
    translated = [defect_svc._translate_row(row) for row in annotated]
    defect_csv = defect_svc.render_csv_stream(translated).getvalue().decode("utf-8-sig")
    assert "已由主责规则 LX0609-06-01-04 扣分，不重复扣分" in defect_csv
