"""MEDQC-611-BUSINESS-FIX-01-R3 永久回归测试（Track 2: R3-03 & R3-04）。

覆盖：
- R3-03（同事件同缺陷防重复扣分及主责实际扣分保护）：
  - Codex 三类核心反例：unknown_identity、disabled_primary（得 97.0）、distinct_defects（得 94.0）
  - 全部 12 类特殊情况：
    1. 主责未启用
    2. 主责未配置
    3. 主责超科室范围
    4. 主责未确诊
    5. 主责本身被免扣（链式免扣）
    6. 主责扣分为 0 或分组 max_deduction=0 导致实际计分为 0
    7. 单侧缺失事件键
    8. 双侧缺失事件键（即使带 linked_primary_rule_id + is_deduction_counted=False）
    9. 同规则多事件（部分事件免扣、其余独立扣分）
    10. 同事件不同缺陷（06-01-01 vs 06-01-04、显式不同 defect_key/defect_type、显式相同 actual_defect_key）
    11. 同缺陷多文书（同 event_key、不同 document_id 正常防重）
    12. 输入顺序变化完全无关 + 保留分组上限/单否/多事件语义
  - 正常同事件同缺陷防重正例（06-01-04 + 06-01-05 同 event_key -> 仅主责扣 3 分得 97.0）
  - 评分、报表、特殊报表、全链路导出一致性

- R3-04（正式纳入评价规则缺失导致覆盖率虚高修复）：
  - 全部 15 类场景：
    1. 5 纳 3 合 2 缺 = 60.0%（Codex missing_two 反例）
    2. 5 纳 4 合 1 待核(S04/S05) = 80.0%（正常评级）
    3. 5 纳 3 合 2 NA(S03) = 100.0%（正常评级）
    4. 52 纳仅返少量（5 条合规）= 9.6%（暂未评级）
    5. 关键规则完全缺失（10 纳 9 合 1 关键缺 = 90.0% 且暂未评级）
    6. 非关键规则完全缺失（10 纳 9 合 1 非关键缺 = 90.0% 且暂未评级，不虚高成 100%）
    7. 显式 not_executed（强制留在分母，不虚增覆盖率）
    8. 禁用规则不纳入分母
    9. 非本科室规则不纳入分母
    10. 专项部分规则任务（included_rule_ids 子集）
    11. 全不适用（分母为 0 -> 0.0%、暂未评级）
    12. 同规则多结果（按 rule_id 去重保守合并、顺序无关）
    13. 合规 + 技术失败（S07 强制暂未评级）
    14. 79.99% / 80.0% / 100.0% 精确边界
    15. 历史无清单调用（standard=None, included_rule_ids=None -> evaluation_scope_unknown 暂未评级）
  - 正式 record_quality_report_service、special_report_scoring_service、导出服务传递 included_rule_ids 验收
"""

from __future__ import annotations

import itertools
from io import BytesIO
from typing import Any

import pytest
from openpyxl import load_workbook

from app.services import record_quality_report_service as report
from app.services.defect_export_service import DefectExportService
from app.services.luxian_0609_result_export_service import (
    export_filtered_record_results_workbook,
    export_single_record_result_html,
)
from app.services.qc_workspace.export_service import render_customer_safe_html
from app.services.scoring_service import (
    evaluate_coverage_and_grade_protection,
    resolve_event_level_deduplication,
    score_result,
)
from app.services.special_report_scoring_service import score_special_report_cases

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
    row.update(extra)
    return row


def _standard(
    items: list[dict[str, Any]],
    *,
    groups: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": "std-r3",
        "name": "终末评分标准-R3",
        "scene": "final",
        "status": "active",
        "version_seq": 1,
        "binding_version_seq": 1,
        "binding_purpose": "special_report",
        "rule_set_key": report.LUXIAN_0609_RULE_SET_KEY,
        "base_score": 100.0,
        "grade_bands": BANDS,
        "veto_grade": "丙",
        "updated_at": "2026-12-24T00:00:00",
        "groups": groups
        if groups is not None
        else [
            {"group_name": "检查检验", "max_deduction": None, "sort_order": 1},
            {"group_name": "死亡与讨论", "max_deduction": None, "sort_order": 2},
            {"group_name": "通用", "max_deduction": None, "sort_order": 3},
        ],
        "items": items,
    }
    data.update(overrides)
    return data


# ===========================================================================
# R3-03: Codex 三类反例原样复现 + 正常正例
# ===========================================================================


def test_r3_03_codex_counterexample_a_unknown_identity_never_suppresses() -> None:
    """反例 A (unknown_identity)：双方无 event_key 时，即便带 linked_primary_rule_id + is_deduction_counted=False
    + 同 dedup_group_key + 不同 document_id，也绝不允许自动免扣，必须保留各自扣分并标 event_identity_unproven。"""
    std = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    items = [
        _item(
            "LX0609-06-01-04",
            document_id="DOC-001",
            customer_display_facts={"dedup_group_key": "ct_mri_result_recording", "is_deduction_counted": True},
        ),
        _item(
            "LX0609-06-01-05",
            document_id="DOC-002",
            customer_display_facts={
                "dedup_group_key": "ct_mri_result_recording",
                "linked_primary_rule_id": "LX0609-06-01-04",
                "is_deduction_counted": False,
            },
        ),
    ]
    scored = score_result(items, std)
    assert scored["score"] == 94.0
    assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-06-01-04", "LX0609-06-01-05"]
    assert scored["suppressed_deductions"] == []
    assert scored["dedup_links"] == {}
    ded_05 = next(d for d in scored["deductions"] if d["rule_id"] == "LX0609-06-01-05")
    assert ded_05["dedup_evidence_status"] == "event_identity_unproven"
    assert ded_05["dedup_evidence_note"] == UNPROVEN_NOTE


def test_r3_03_codex_counterexample_b_disabled_primary_never_suppresses_secondary() -> None:
    """反例 B (disabled_primary)：06-01-04 禁用、06-01-05 启用扣 3 分，同 event_key 时 06-01-05 必须扣 3 分得 97.0，
    且绝不得输出“已由主责规则扣分”的虚假说明。"""
    std = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": False},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    items = [
        _item("LX0609-06-01-04", customer_display_facts={"event_key": "exam:CT-99"}),
        _item(
            "LX0609-06-01-05",
            customer_display_facts={
                "event_key": "exam:CT-99",
                "linked_primary_rule_id": "LX0609-06-01-04",
                "is_deduction_counted": False,
            },
        ),
    ]
    scored = score_result(items, std)
    assert scored["score"] == 97.0
    assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-06-01-05"]
    assert scored["suppressed_deductions"] == []
    assert scored["dedup_links"] == {}
    assert "已由主责规则" not in str(scored)


def test_r3_03_codex_counterexample_c_distinct_defects_060101_vs_060104_score_94() -> None:
    """反例 C (distinct_defects)：同一次 CT 下 06-01-01（医嘱与病程实质性矛盾）与 06-01-04（结果未记录）
    属于两个独立实际缺陷，各扣 3 分，总分 94.0，绝不自动免扣 06-01-01。"""
    std = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-01", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    items = [
        _item("LX0609-06-01-04", customer_display_facts={"event_key": "exam:CT-01"}),
        _item("LX0609-06-01-01", customer_display_facts={"event_key": "exam:CT-01"}),
    ]
    scored = score_result(items, std)
    assert scored["score"] == 94.0
    assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-06-01-01", "LX0609-06-01-04"]
    assert scored["suppressed_deductions"] == []

    # 即便误带共享 dedup_group_key 或 linked_primary_rule_id（但无一致 actual_defect_key），也绝不合并
    items_with_group = [
        _item("LX0609-06-01-04", customer_display_facts={"event_key": "exam:CT-01", "dedup_group_key": "ct_grp"}),
        _item(
            "LX0609-06-01-01",
            customer_display_facts={
                "event_key": "exam:CT-01",
                "dedup_group_key": "ct_grp",
                "linked_primary_rule_id": "LX0609-06-01-04",
                "is_deduction_counted": False,
            },
        ),
    ]
    scored_with_group = score_result(items_with_group, std)
    assert scored_with_group["score"] == 94.0
    assert scored_with_group["suppressed_deductions"] == []


def test_r3_03_positive_same_event_same_defect_dedup_once() -> None:
    """正例：06-01-04 启用扣 3 分 + 06-01-05 启用扣 3 分同 event_key -> 仅主责 06-01-04 扣 3 分得 97.0。"""
    std = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    items = [
        _item("LX0609-06-01-04", customer_display_facts={"event_key": "exam:CT-100"}),
        _item("LX0609-06-01-05", customer_display_facts={"event_key": "exam:CT-100"}),
    ]
    scored = score_result(items, std)
    assert scored["score"] == 97.0
    assert scored["grade"] == "甲"
    assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-06-01-04"]
    assert len(scored["suppressed_deductions"]) == 1
    assert scored["suppressed_deductions"][0]["rule_id"] == "LX0609-06-01-05"
    assert scored["suppressed_deductions"][0]["suppression_note"] == "已由主责规则 LX0609-06-01-04 扣分，不重复扣分"


# ===========================================================================
# R3-03: 其余 12 类特殊边界全覆盖
# ===========================================================================


def test_r3_03_primary_unconfigured_out_of_scope_unconfirmed_zero_deduction_or_zero_cap() -> None:
    items = [
        _item("LX0609-06-01-04", customer_display_facts={"event_key": "exam:E1"}),
        _item("LX0609-06-01-05", customer_display_facts={"event_key": "exam:E1"}),
    ]

    # 1. 主责未配置（不在 standard.items）
    std_unconfigured = _standard(
        [{"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True}]
    )
    s1 = score_result(items, std_unconfigured)
    assert s1["score"] == 97.0
    assert [d["rule_id"] for d in s1["deductions"]] == ["LX0609-06-01-05"]
    assert s1["suppressed_deductions"] == []
    assert s1["unscored_rule_ids"] == ["LX0609-06-01-04"]

    # 2. 主责超科室范围（selected 仅限心内科，当前为肿瘤科）
    std_out_scope = _standard(
        [
            {
                "group_name": "检查检验",
                "rule_id": "LX0609-06-01-04",
                "deduction": 3.0,
                "is_veto": False,
                "enabled": True,
                "department_scope_mode": "selected",
                "department_refs": [{"institute_id": "H1", "department_name": "心内科"}],
            },
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    s2 = score_result(items, std_out_scope, institute_id="H1", department_name="肿瘤科")
    assert s2["score"] == 97.0
    assert [d["rule_id"] for d in s2["deductions"]] == ["LX0609-06-01-05"]
    assert s2["suppressed_deductions"] == []

    # 3. 主责未确诊（data_gap）
    std_both = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    s3 = score_result(
        [
            _item("LX0609-06-01-04", "data_gap", reason_code="target_report_missing", customer_display_facts={"event_key": "exam:E1"}),
            _item("LX0609-06-01-05", "non_compliant", customer_display_facts={"event_key": "exam:E1"}),
        ],
        std_both,
    )
    assert s3["score"] == 97.0
    assert [d["rule_id"] for d in s3["deductions"]] == ["LX0609-06-01-05"]
    assert s3["suppressed_deductions"] == []

    # 4. 主责扣分为 0 且非一票否决 -> 未实际承担评分责任
    std_zero_ded = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 0.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    s4 = score_result(items, std_zero_ded)
    assert s4["score"] == 97.0
    assert [d["rule_id"] for d in s4["deductions"]] == ["LX0609-06-01-04", "LX0609-06-01-05"]
    assert s4["suppressed_deductions"] == []

    # 5. 主责所属分组 max_deduction=0 导致主责实际计分为 0 -> 绝不免扣不同分组的关联规则
    std_zero_cap = _standard(
        [
            {"group_name": "零上限组", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
        ],
        groups=[
            {"group_name": "零上限组", "max_deduction": 0.0, "sort_order": 1},
            {"group_name": "检查检验", "max_deduction": None, "sort_order": 2},
        ],
    )
    s5 = score_result(items, std_zero_cap)
    assert s5["score"] == 97.0
    assert [d["rule_id"] for d in s5["deductions"]] == ["LX0609-06-01-04", "LX0609-06-01-05"]
    assert s5["suppressed_deductions"] == []

    # 6. 若主责扣 0 分但为 is_veto=True（实际承担单否评分责任）-> 允许免扣次责
    std_veto_primary = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 0.0, "is_veto": True, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    s6 = score_result(items, std_veto_primary)
    assert s6["veto_hit"] is True
    assert s6["grade"] == "丙"
    assert [s["rule_id"] for s in s6["suppressed_deductions"]] == ["LX0609-06-01-05"]


def test_r3_03_chained_suppressed_primary_and_explicit_defect_key_controls() -> None:
    std = _standard(
        [
            {"group_name": "通用", "rule_id": "LX0609-A", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "通用", "rule_id": "LX0609-B", "deduction": 2.0, "is_veto": False, "enabled": True},
            {"group_name": "通用", "rule_id": "LX0609-C", "deduction": 2.0, "is_veto": False, "enabled": True},
        ]
    )
    # 主责 B 本身被 A 免扣，C 指向 B -> B 自身已被免扣，不能替 C 免扣（且与排列顺序无关）
    chain_items = [
        _item("LX0609-A", customer_display_facts={"event_key": "evt-1"}),
        _item("LX0609-B", customer_display_facts={"event_key": "evt-1", "linked_primary_rule_id": "LX0609-A"}),
        _item("LX0609-C", customer_display_facts={"event_key": "evt-1", "linked_primary_rule_id": "LX0609-B"}),
    ]
    baseline = score_result(chain_items, std)
    assert baseline["score"] == 95.0  # A(-3) + C(-2), B 免扣
    assert [d["rule_id"] for d in baseline["deductions"]] == ["LX0609-A", "LX0609-C"]
    assert [s["rule_id"] for s in baseline["suppressed_deductions"]] == ["LX0609-B"]
    for perm in itertools.permutations(chain_items):
        assert score_result(list(perm), std) == baseline

    # 显式不同 defect_key / defect_type，哪怕 event_key 与 dedup_group_key 全同也绝不合并
    diff_defect_items = [
        _item(
            "LX0609-06-01-04",
            customer_display_facts={
                "event_key": "exam:CT-1",
                "dedup_group_key": "ct_mri_result_recording",
                "defect_key": "result_unrecorded",
            },
        ),
        _item(
            "LX0609-06-01-05",
            customer_display_facts={
                "event_key": "exam:CT-1",
                "dedup_group_key": "ct_mri_result_recording",
                "defect_key": "positive_analysis_wrong",
            },
        ),
    ]
    std_ct = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-01", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 2.0, "is_veto": False, "enabled": True},
        ]
    )
    scored_diff_defect = score_result(
        diff_defect_items,
        std_ct,
        included_rule_ids=["LX0609-06-01-04", "LX0609-06-01-05"],
    )
    assert scored_diff_defect["score"] == 95.0
    assert scored_diff_defect["suppressed_deductions"] == []

    # 显式完全一致的非空 actual_defect_key + 同 event_key 可显式证实同一实际缺陷
    explicit_same_actual = [
        _item(
            "LX0609-06-01-04",
            customer_display_facts={"event_key": "exam:CT-1", "actual_defect_key": "defect:ct-1-same"},
        ),
        _item(
            "LX0609-06-01-01",
            customer_display_facts={
                "event_key": "exam:CT-1",
                "linked_primary_rule_id": "LX0609-06-01-04",
                "actual_defect_key": "defect:ct-1-same",
            },
        ),
    ]
    scored_same_actual = score_result(
        explicit_same_actual,
        std_ct,
        included_rule_ids=["LX0609-06-01-01", "LX0609-06-01-04"],
    )
    assert scored_same_actual["score"] == 97.0
    assert [s["rule_id"] for s in scored_same_actual["suppressed_deductions"]] == ["LX0609-06-01-01"]


def test_r3_03_single_sided_missing_multi_event_multi_doc_group_cap_and_order_independence() -> None:
    std = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-03-03", "deduction": 3.0, "is_veto": False, "enabled": True},
            {"group_name": "检查检验", "rule_id": "LX0609-06-03-04", "deduction": 2.0, "is_veto": False, "enabled": True},
        ],
        groups=[{"group_name": "检查检验", "max_deduction": 7.0, "sort_order": 1}],
    )
    # 同缺陷多文书 (exam:CT-1 不同 doc) + 单侧缺键 (06-03-04 缺 lab_id) + 同规则多事件 (06-01-05 另含 exam:CT-2)
    items = [
        _item("LX0609-06-01-04", document_id="D1", customer_display_facts={"event_key": "exam:CT-1"}),
        _item("LX0609-06-01-05", document_id="D2", customer_display_facts={"event_key": "exam:CT-1"}),
        _item("LX0609-06-01-05", document_id="D3", customer_display_facts={"event_key": "exam:CT-2"}),
        _item("LX0609-06-03-03", customer_display_facts={"lab_id": "L-1"}),
        _item("LX0609-06-03-04"),  # 单侧缺键 -> 不免扣，标 event_identity_unproven
    ]
    baseline = score_result(items, std)
    # 原始扣分：06-01-04(3) + 06-01-05@CT-2(3) + 06-03-03(3) + 06-03-04(2) = 11，受分组上限 7.0 限制 -> 93.0
    assert baseline["score"] == 93.0
    assert baseline["group_deductions"][0]["raw_deduction"] == 11.0
    assert baseline["group_deductions"][0]["applied_deduction"] == 7.0
    assert len(baseline["suppressed_deductions"]) == 1
    assert baseline["suppressed_deductions"][0]["rule_id"] == "LX0609-06-01-05"
    assert baseline["suppressed_deductions"][0]["event_key"] == "exam:CT-1"
    assert baseline["dedup_evidence_notes"]["LX0609-06-03-04"]["dedup_evidence_status"] == "event_identity_unproven"
    for perm in list(itertools.permutations(items))[:24]:
        assert score_result(list(perm), std) == baseline


def test_r3_03_report_and_export_consistency_for_disabled_primary(monkeypatch) -> None:
    monkeypatch.setattr(report, "authorized_report_institute", lambda actor_id: None)
    std = _standard(
        [
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-04", "deduction": 3.0, "is_veto": False, "enabled": False},
            {"group_name": "检查检验", "rule_id": "LX0609-06-01-05", "deduction": 3.0, "is_veto": False, "enabled": True},
        ]
    )
    items = [
        _item("LX0609-06-01-04", customer_display_facts={"event_key": "exam:CT-1"}),
        _item("LX0609-06-01-05", customer_display_facts={"event_key": "exam:CT-1"}),
    ]
    scored = score_result(items, std)
    assert scored["score"] == 97.0
    assert scored["suppressed_deductions"] == []

    # 报表服务一致
    identity = ("H1", "P1", "V1")
    ctx = report.build_report_context(
        scene="final",
        scope_loader=lambda **kwargs: [
            {"institute_id": "H1", "patient_id": "P1", "visit_id": "V1", "patient_name": "甲", "department": "内科", "attending_physician": "李"}
        ],
        results_loader=lambda refs: {
            identity: {"status": "ready", "completed_at": "2026-12-24T00:00:00Z", "items": items}
        },
        review_loader=lambda anchors: {identity: "approved"},
        manual_loader=lambda identities: [],
        standard_loader=lambda scene: std,
        projector=lambda raw: list(raw),
        rule_meta_loader=lambda: {},
    )
    page = report.records_page(ctx)
    assert page["items"][0]["score"] == 97.0
    assert page["items"][0]["suppressed_defect_count"] == 0

    # HTML / XLSX 导出消费后端权威防重结论时绝不输出虚假“已由主责规则扣分”
    auth_result = {
        "state": "ready",
        "score": scored["score"],
        "grade": scored["grade"],
        "grade_withheld": scored["grade_withheld"],
        "score_display": scored["score_display"],
        "coverage_summary": scored["coverage_summary"],
        "suppressed_deductions": scored["suppressed_deductions"],
        "dedup_links": scored["dedup_links"],
        "dedup_evidence_notes": scored["dedup_evidence_notes"],
        "items": items,
    }
    html_out = export_single_record_result_html(
        result=auth_result,
        record={"patient_name": "甲", "department": "内科", "visit_id": "V1"},
    )
    assert "已由主责规则" not in html_out

    # 缺陷导出传入标准时同样遵守主责禁用不免扣
    defect_svc = DefectExportService()
    annotated = defect_svc.annotate_cross_rule_dedup(
        [
            {"record_id": "V1", "rule_id": "LX0609-06-01-04", "event_key": "exam:CT-1"},
            {"record_id": "V1", "rule_id": "LX0609-06-01-05", "event_key": "exam:CT-1"},
        ],
        standard=std,
    )
    assert all("已由主责规则" not in row["dedup_note"] for row in annotated)


# ===========================================================================
# R3-04: 全部 15 类正式纳入评价规则覆盖率与保护场景
# ===========================================================================


def _five_rule_standard(*, critical_rule_id: str | None = None) -> dict[str, Any]:
    return _standard(
        [
            {
                "group_name": "通用",
                "rule_id": f"LX0609-R{i}",
                "deduction": 2.0,
                "is_veto": f"LX0609-R{i}" == critical_rule_id,
                "enabled": True,
            }
            for i in range(1, 6)
        ]
    )


def test_r3_04_01_codex_missing_two_5_included_3_compliant_2_missing() -> None:
    """场景 1（Codex missing_two）：5 条正式纳入启用规则，3 条 compliant，2 条无结果 -> 60.0% 暂未评级。"""
    std = _five_rule_standard()
    items = [_item(f"LX0609-R{i}", "compliant") for i in range(1, 4)]
    scored = score_result(items, std)
    assert scored["evaluable_numerator"] == 3
    assert scored["evaluable_denominator"] == 5
    assert scored["formal_included_count"] == 5
    assert scored["missing_result_count"] == 2
    assert scored["missing_result_rule_ids"] == ["LX0609-R4", "LX0609-R5"]
    assert scored["evaluable_coverage"] == pytest.approx(0.6, abs=1e-6)
    assert scored["evaluable_coverage_pct"] == 60.0
    assert scored["grade_withheld"] is True
    assert "low_evaluable_coverage" in scored["grade_withheld_reasons"]
    assert "missing_included_results" in scored["grade_withheld_reasons"]
    assert scored["grade"] is None
    assert scored["score"] == 100.0
    assert scored["score_display"] == "暂计100分｜暂未评级"
    assert "60.0%" in scored["coverage_summary"]
    assert "2项规则结果缺失" in scored["coverage_summary"]


def test_r3_04_02_and_03_5_included_4_compliant_1_gap_and_3_compliant_2_na() -> None:
    std = _five_rule_standard()

    # 场景 2：5 纳 4 合 1 待核(S04) = 80.0% -> 正常甲级
    items_80 = [_item(f"LX0609-R{i}", "compliant") for i in range(1, 5)] + [
        _item("LX0609-R5", "data_gap", reason_code="source_empty")
    ]
    s2 = score_result(items_80, std)
    assert s2["evaluable_numerator"] == 4
    assert s2["evaluable_denominator"] == 5
    assert s2["evaluable_coverage"] == pytest.approx(0.8, abs=1e-6)
    assert s2["missing_result_count"] == 0
    assert s2["grade_withheld"] is False
    assert s2["grade"] == "甲"

    # 场景 3：5 纳 3 合 2 NA(S03) = 100.0% -> 正常甲级
    items_na = [_item(f"LX0609-R{i}", "compliant") for i in range(1, 4)] + [
        _item("LX0609-R4", "not_applicable"),
        _item("LX0609-R5", "not_applicable"),
    ]
    s3 = score_result(items_na, std)
    assert s3["evaluable_numerator"] == 3
    assert s3["evaluable_denominator"] == 3
    assert s3["evaluable_coverage"] == pytest.approx(1.0, abs=1e-6)
    assert s3["grade_withheld"] is False
    assert s3["grade"] == "甲"


def test_r3_04_04_52_included_only_few_returned() -> None:
    """场景 4：52 条正式纳入启用规则仅返回 5 条合规 -> 5/52 = 9.6%，47 项缺失，暂未评级。"""
    std52 = _standard(
        [
            {"group_name": "通用", "rule_id": f"LX0609-T-{i:02d}", "deduction": 1.0, "is_veto": False, "enabled": True}
            for i in range(1, 53)
        ]
    )
    items = [_item(f"LX0609-T-{i:02d}", "compliant") for i in range(1, 6)]
    scored = score_result(items, std52)
    assert scored["formal_included_count"] == 52
    assert scored["evaluable_numerator"] == 5
    assert scored["evaluable_denominator"] == 52
    assert scored["missing_result_count"] == 47
    assert scored["evaluable_coverage"] == pytest.approx(5 / 52, abs=1e-4)
    assert scored["grade_withheld"] is True
    assert scored["grade"] is None


def test_r3_04_05_and_06_critical_vs_non_critical_missing_rule() -> None:
    std10_crit = _standard(
        [
            {
                "group_name": "通用",
                "rule_id": f"LX0609-M-{i:02d}",
                "deduction": 2.0,
                "is_veto": i == 10,
                "enabled": True,
            }
            for i in range(1, 11)
        ]
    )
    # 场景 5：关键规则完全缺失（10 纳 9 合 1 关键缺）
    items_crit_missing = [_item(f"LX0609-M-{i:02d}", "compliant") for i in range(1, 10)]
    s5 = score_result(items_crit_missing, std10_crit)
    assert s5["evaluable_numerator"] == 9
    assert s5["evaluable_denominator"] == 10
    assert s5["evaluable_coverage"] == pytest.approx(0.9, abs=1e-6)
    assert s5["unevaluated_critical_rule_ids"] == ["LX0609-M-10"]
    assert "critical_rule_not_evaluated" in s5["grade_withheld_reasons"]
    assert "missing_included_results" in s5["grade_withheld_reasons"]
    assert s5["grade_withheld"] is True

    # 场景 6：非关键规则完全缺失（10 纳 9 合 1 非关键缺，关键规则 M-10 已合规）
    items_non_crit_missing = [_item(f"LX0609-M-{i:02d}", "compliant") for i in range(2, 11)]
    s6 = score_result(items_non_crit_missing, std10_crit)
    assert s6["evaluable_numerator"] == 9
    assert s6["evaluable_denominator"] == 10
    assert s6["evaluable_coverage"] == pytest.approx(0.9, abs=1e-6)  # 绝不虚高为 100%
    assert s6["unevaluated_critical_rule_ids"] == []
    assert s6["missing_result_rule_ids"] == ["LX0609-M-01"]
    assert "missing_included_results" in s6["grade_withheld_reasons"]
    assert s6["grade_withheld"] is True


def test_r3_04_07_explicit_not_executed_remains_in_denominator() -> None:
    """场景 7：显式 not_executed（含 policy_definition_pending）绝不从分母扣除。"""
    std = _five_rule_standard()
    items_3_2 = [_item(f"LX0609-R{i}", "compliant") for i in range(1, 4)] + [
        _item("LX0609-R4", "not_executed", reason_code="policy_definition_pending"),
        _item("LX0609-R5", "not_executed", reason_code="policy_definition_pending"),
    ]
    s = score_result(items_3_2, std)
    assert s["evaluable_numerator"] == 3
    assert s["evaluable_denominator"] == 5
    assert s["not_executed_count"] == 2
    assert s["evaluable_coverage"] == pytest.approx(0.6, abs=1e-6)
    assert s["grade_withheld"] is True
    assert "low_evaluable_coverage" in s["grade_withheld_reasons"]

    # 4 合 1 not_executed -> 覆盖率 80.0%（绝不虚高为 100.0%）
    items_4_1 = [_item(f"LX0609-R{i}", "compliant") for i in range(1, 5)] + [
        _item("LX0609-R5", "not_executed", reason_code="policy_definition_pending")
    ]
    s41 = score_result(items_4_1, std)
    assert s41["evaluable_denominator"] == 5
    assert s41["evaluable_coverage"] == pytest.approx(0.8, abs=1e-6)


def test_r3_04_08_09_10_disabled_out_of_dept_and_targeted_subset() -> None:
    # 场景 8 & 9：禁用规则与非本科室规则不进入分母
    std_scoped = _standard(
        [
            {"group_name": "通用", "rule_id": "LX0609-R1", "deduction": 2.0, "is_veto": False, "enabled": True},
            {"group_name": "通用", "rule_id": "LX0609-R2", "deduction": 2.0, "is_veto": False, "enabled": True},
            {"group_name": "通用", "rule_id": "LX0609-DISABLED", "deduction": 5.0, "is_veto": True, "enabled": False},
            {
                "group_name": "通用",
                "rule_id": "LX0609-OTHER-DEPT",
                "deduction": 5.0,
                "is_veto": True,
                "enabled": True,
                "department_scope_mode": "selected",
                "department_refs": [{"institute_id": "H1", "department_name": "心内科"}],
            },
        ]
    )
    items = [_item("LX0609-R1", "compliant"), _item("LX0609-R2", "compliant")]
    scored = score_result(items, std_scoped, institute_id="H1", department_name="肿瘤科")
    assert scored["formal_included_count"] == 2
    assert scored["evaluable_denominator"] == 2
    assert scored["evaluable_coverage"] == pytest.approx(1.0, abs=1e-6)
    assert scored["missing_result_count"] == 0
    assert scored["grade_withheld"] is False
    assert scored["grade"] == "甲"

    # 场景 10：专项部分规则任务（5 条标准，任务仅纳入 3 条且均完成；标准内第 5 条虽为关键规则但不在本次专项清单内）
    std5 = _five_rule_standard(critical_rule_id="LX0609-R5")
    targeted_items = [_item(f"LX0609-R{i}", "compliant") for i in range(1, 4)]
    scored_targeted = score_result(
        targeted_items,
        std5,
        included_rule_ids=["LX0609-R1", "LX0609-R2", "LX0609-R3"],
    )
    assert scored_targeted["evaluation_scope_status"] == "explicit_included"
    assert scored_targeted["formal_included_count"] == 3
    assert scored_targeted["evaluable_coverage"] == pytest.approx(1.0, abs=1e-6)
    assert scored_targeted["unevaluated_critical_rule_ids"] == []
    assert scored_targeted["grade_withheld"] is False
    assert scored_targeted["grade"] == "甲"


def test_r3_04_11_12_13_14_15_all_na_multi_result_tech_boundaries_and_unknown_scope() -> None:
    std = _five_rule_standard()

    # 场景 11：全不适用（分母为 0）
    all_na = [_item(f"LX0609-R{i}", "not_applicable") for i in range(1, 6)]
    s11 = score_result(all_na, std)
    assert s11["evaluable_denominator"] == 0
    assert s11["evaluable_coverage"] == 0.0
    assert s11["grade_withheld"] is True
    assert "coverage_denominator_zero" in s11["grade_withheld_reasons"]

    # 场景 12：同规则多结果（按 rule_id 去重、保守优先级合并、顺序无关）
    multi_a = [
        _item("LX0609-R1", "compliant"),
        _item("LX0609-R1", "data_gap", reason_code="source_empty"),
        _item("LX0609-R2", "compliant"),
        _item("LX0609-R3", "compliant"),
        _item("LX0609-R4", "compliant"),
        _item("LX0609-R5", "compliant"),
    ]
    s12a = score_result(multi_a, std)
    s12b = score_result(list(reversed(multi_a)), std)
    assert s12a == s12b
    assert s12a["formal_included_count"] == 5
    assert s12a["evaluable_numerator"] == 4
    assert s12a["evaluable_denominator"] == 5
    assert s12a["evaluable_coverage"] == pytest.approx(0.8, abs=1e-6)

    # 场景 13：合规 + 技术失败（80% 覆盖仍强制暂未评级）
    tech_items = [_item(f"LX0609-R{i}", "compliant") for i in range(1, 5)] + [
        _item("LX0609-R5", "technical_error", reason_code="model_timeout")
    ]
    s13 = score_result(tech_items, std)
    assert s13["evaluable_coverage"] == pytest.approx(0.8, abs=1e-6)
    assert s13["grade_withheld"] is True
    assert "technical_failure_present" in s13["grade_withheld_reasons"]

    # 场景 14：79.99% / 80.0% / 100.0% 精确边界
    items_7999 = [_item(f"C-{i}", "compliant") for i in range(7999)] + [
        _item(f"G-{i}", "data_gap", reason_code="source_empty") for i in range(2001)
    ]
    c7999 = evaluate_coverage_and_grade_protection(
        items_7999, included_rule_ids=[it["rule_id"] for it in items_7999]
    )
    assert c7999["grade_withheld"] is True
    assert "79.99%" in c7999["coverage_summary"]
    assert "80.0%" not in c7999["coverage_summary"]

    items_8000 = [_item(f"C-{i}", "compliant") for i in range(8000)] + [
        _item(f"G-{i}", "data_gap", reason_code="source_empty") for i in range(2000)
    ]
    c8000 = evaluate_coverage_and_grade_protection(
        items_8000, included_rule_ids=[it["rule_id"] for it in items_8000]
    )
    assert c8000["grade_withheld"] is False
    assert c8000["evaluable_coverage"] == pytest.approx(0.8, abs=1e-6)

    items_100 = [_item(f"LX0609-R{i}", "compliant") for i in range(1, 6)]
    c100 = score_result(items_100, std)
    assert c100["grade_withheld"] is False
    assert c100["evaluable_coverage"] == pytest.approx(1.0, abs=1e-6)
    assert c100["grade"] == "甲"

    # 场景 15：历史无清单孤立调用（standard=None 且 included_rule_ids=None）-> 禁止输出正式满分等级
    c_unknown = evaluate_coverage_and_grade_protection(items_100)
    assert c_unknown["evaluation_scope_status"] == "unknown"
    assert c_unknown["grade_withheld"] is True
    assert "evaluation_scope_unknown" in c_unknown["grade_withheld_reasons"]


def test_r3_04_formal_report_special_report_and_exports_propagate_included_rule_ids(monkeypatch) -> None:
    monkeypatch.setattr(report, "authorized_report_institute", lambda actor_id: None)
    std = _five_rule_standard()
    # 任务冻结范围 5 条，仅返回 3 条合规（缺失 R4、R5）
    returned_items = [_item(f"LX0609-R{i}", "compliant") for i in range(1, 4)]
    expected_scope = [f"LX0609-R{i}" for i in range(1, 6)]
    identity = ("H1", "P1", "V1")

    # 1. record_quality_report_service
    ctx = report.build_report_context(
        scene="final",
        scope_loader=lambda **kwargs: [
            {"institute_id": "H1", "patient_id": "P1", "visit_id": "V1", "patient_name": "乙", "department": "内科", "attending_physician": "王"}
        ],
        results_loader=lambda refs: {
            identity: {
                "status": "ready",
                "completed_at": "2026-12-24T00:00:00Z",
                "result_rule_scope": expected_scope,
                "items": returned_items,
            }
        },
        review_loader=lambda anchors: {identity: "approved"},
        manual_loader=lambda identities: [],
        standard_loader=lambda scene: std,
        projector=lambda raw: list(raw),
        rule_meta_loader=lambda: {},
    )
    page = report.records_page(ctx)
    rec = page["items"][0]
    assert rec["evaluable_coverage"] == pytest.approx(0.6, abs=1e-6)
    assert rec["formal_included_count"] == 5
    assert rec["missing_result_count"] == 2
    assert rec["missing_result_rule_ids"] == ["LX0609-R4", "LX0609-R5"]
    assert rec["grade_withheld"] is True
    assert rec["grade"] is None
    assert rec["score_display"] == "暂计100分｜暂未评级"

    # 2. special_report_scoring_service
    special_states, _ = score_special_report_cases(
        {
            identity: {
                "status": "ready",
                "rule_set_key": report.LUXIAN_0609_RULE_SET_KEY,
                "rule_set_version": "2026-06-09",
                "envelope_id": "env-r3",
                "department_name": "内科",
                "expected_rule_ids": expected_scope,
                "items": returned_items,
            }
        },
        standard_loader=lambda _: std,
    )
    st = special_states[identity]
    assert st["report_evaluable_coverage"] == pytest.approx(0.6, abs=1e-6)
    assert st["report_missing_result_count"] == 2
    assert st["report_grade_withheld"] is True
    assert st["report_grade"] is None

    # 3. luxian_0609_result_export_service (HTML + XLSX)
    export_payload = {
        "state": "ready",
        "score": 100.0,
        "result_rule_scope": expected_scope,
        "items": returned_items,
    }
    html_doc = export_single_record_result_html(
        result=export_payload,
        record={"patient_name": "乙", "department": "内科", "visit_id": "V1"},
    )
    assert "60.0%" in html_doc
    assert "暂未评级" in html_doc

    wb_stream = export_filtered_record_results_workbook(
        records=[{"institute_id": "H1", "patient_id": "P1", "visit_id": "V1", "patient_name": "乙", "department": "内科"}],
        results={identity: export_payload},
        filters={"scope": "final"},
    )
    wb = load_workbook(BytesIO(wb_stream.getvalue()), read_only=True)
    summary_row = list(wb["病历汇总"].iter_rows(values_only=True))[1]
    assert "60.0%" in summary_row
    assert "暂未评级" in summary_row

    # 4. qc_workspace/export_service (HTML)
    ws_items = [{**it, "record_ref": "rec-1"} for it in returned_items]
    ws_rows = [["rec-1", it["rule_id"], it["rule_name"], it["status"], "", "", "", ""] for it in ws_items]
    ws_html = render_customer_safe_html(
        items=ws_items,
        rows=ws_rows,
        summary={
            "operation_ref": "op-r3",
            "record_count": 1,
            "result_count": len(ws_items),
            "issue_records": 0,
            "expected_rule_ids": expected_scope,
        },
    )
    assert "60.0%" in ws_html
    assert "暂未评级" in ws_html
