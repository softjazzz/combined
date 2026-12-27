"""MEDQC-55-RULES-BUSINESS-FIX-01 WP2 永久回归测试。

覆盖范围：
1. SC02（P0）：默认交付 83 条（55 启用 + 28 暂停）与仅验收规则（04-01-02/04-03-01）
   绝不进入正式评级分母；普通报告、专项报告、汇总、导出及冻结清单完全一致；
   严格保留正式启用规则的真实 missing / not_executed / data_gap / technical_error 保护。
2. SC04 & X12（P1）：未到期 evaluation_window_not_mature 无论底层为 not_applicable
   还是 data_gap 均统一投影为 S06（暂未到评价时点），43/54 vs 43/53 边界保护一致。
3. SC01 + B1（10-02-02 -> 10-02-01 转科记录去重）+ J03 / J04 / J05：
   - 同次转科同方向始终缺失：10-02-02 主扣，10-02-01 免扣（主责未参评时保留 10-02-01）；
   - 已书写但超 24h：10-02-01 独立扣分，绝不被免扣；
   - 转出缺失 + 转入迟写 / 跨次混合独立责任：分别核实、分别扣分；
   - J03（专表 + 日常病程混合两次转科）、J04（已执行“转至/转往心内科”）、J05（单侧已证实超 24h 不因对侧覆盖不明失效）。
4. X11 & Z01 / Z02 + 1,485 对不变量：
   - 逐缺陷/逐事件键集合压制（仅次责全部违规键均为子集时整条免扣，多事件 event_results 回退防 X11 漏扣）；
   - Z02 03-01-04/05 可读措施键温和时间修饰词规范化回退，不合并不同建议或不同会诊；
   - 1,485 对正逆序一致、普通与专项一致、异键/无键分别扣。
"""

from __future__ import annotations

from datetime import date, datetime
from itertools import combinations
from typing import Any

import pytest

from app.services.case_identity import CaseRef
from app.services.custom_qc_workspace_service import project_customer_safe_result_item
from app.services.luxian_0609 import phase_scope
from app.services.luxian_0609.canonical_result_finalizer import (
    validate_luxian_0609_published_customer_display_facts,
)
from app.services.luxian_0609.customer_renderer import (
    ensure_seven_state_fields,
    project_seven_state_status,
)
from app.services.luxian_0609.extended_document.transfer_documentation import (
    evaluate_transfer_documentation,
    select_transfer_order_rows,
)
from app.services.luxian_0609.remediation_copy_registry import (
    default_enabled_luxian_0609_rule_ids,
)
from app.services.luxian_0609_result_aggregator import summarize_luxian_0609_results
from app.services.luxian_0609_result_export_service import _item_coverage_summary
from app.services.qc_workspace.case_ledger import saved_record_counts
from app.services.qc_workspace.partial_record_read import (
    saved_record_formal_rule_scope,
    saved_record_rule_scope,
)
from app.services.record_quality_report_service import _extract_included_rule_ids
from app.services.sample_validation_rule_sets import (
    get_luxian_0609_customer_delivery_rule_ids,
)
from app.services.scoring_service import (
    evaluate_coverage_and_grade_protection,
    score_result,
)
from app.services.special_report_scoring_service import score_special_report_cases


IDENTITY = ("INST_WP2", "PAT_WP2", "VIS_WP2")
ACTIVE_55 = sorted(default_enabled_luxian_0609_rule_ids())
ACCEPTANCE_ONLY = sorted(phase_scope.get_luxian_0609_acceptance_only_rule_ids())
DEFAULT_83 = [
    rid
    for rid in get_luxian_0609_customer_delivery_rule_ids()
    if rid not in phase_scope.get_luxian_0609_acceptance_only_rule_ids()
]
ENABLED_55, PAUSED_28 = phase_scope.partition_luxian_0609_rule_scope(DEFAULT_83)


def _std(rule_ids: list[str], amounts: list[float] | None = None, *, veto_ids: set[str] | None = None) -> dict[str, Any]:
    veto_set = veto_ids or set()
    vals = amounts or [1.0] * len(rule_ids)
    return {
        "id": "std-wp2",
        "name": "WP2合成标准",
        "scene": "final",
        "status": "active",
        "version_seq": 1,
        "binding_version_seq": 1,
        "binding_purpose": "special_report",
        "rule_set_key": "luxian_0609_qc_v1",
        "base_score": 100.0,
        "veto_grade": "丙",
        "updated_at": "2026-12-27T00:00:00",
        "grade_bands": [
            {"name": "甲", "min_score": 90, "max_score": 100},
            {"name": "乙", "min_score": 75, "max_score": 90},
            {"name": "丙", "min_score": 0, "max_score": 75},
        ],
        "groups": [{"group_name": "通用", "max_deduction": None, "sort_order": 1}],
        "items": [
            {
                "group_name": "通用",
                "rule_id": rid,
                "deduction": amount,
                "is_veto": rid in veto_set,
                "is_critical": rid in veto_set,
                "enabled": True,
            }
            for rid, amount in zip(rule_ids, vals)
        ],
    }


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
        "rule_code": rule_id,
        "rule_name": f"规则-{rule_id}",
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


def _score_both(items: list[dict[str, Any]], std: dict[str, Any], included: list[str] | None = None) -> dict[str, Any]:
    ids = sorted({it["rule_id"] for it in items}) if included is None else included
    normal = score_result(items, std, included_rule_ids=ids)
    assert normal == score_result(list(reversed(items)), std, included_rule_ids=ids)
    case = {
        "status": "ready",
        "envelope_id": "env-wp2",
        "rule_set_version": "2026-06-09",
        "rule_set_key": std["rule_set_key"],
        "included_rule_ids": ids,
        "items": items,
    }
    special_map, _ = score_special_report_cases({IDENTITY: case}, standard_loader=lambda _scene: std)
    special = special_map[IDENTITY]
    for field in (
        "score",
        "grade",
        "deductions",
        "suppressed_deductions",
        "grade_withheld",
        "formal_included_count",
    ):
        assert normal[field] == special["report_" + field], f"mismatch on {field}"
    return normal


# ===========================================================================
# 1. SC02: 暂停占位与仅验收规则不进入正式评级分母，保留真实缺项保护
# ===========================================================================


def test_sc02_frozen_delivery_83_with_28_paused_scores_100_grade_a_everywhere() -> None:
    assert (len(ACTIVE_55), len(PAUSED_28), len(DEFAULT_83)) == (55, 28, 83)
    filters = {
        "scoped_customer_rule_ids": DEFAULT_83,
        "rule_ids": list(ENABLED_55),
        "paused_customer_rule_ids": list(PAUSED_28),
        "selected_rule_ids": [],
    }
    ref = CaseRef(*IDENTITY)
    delivery_scope = saved_record_rule_scope(filters, ref)
    formal_scope = saved_record_formal_rule_scope(filters, ref)
    assert len(delivery_scope) == 83
    assert sorted(formal_scope) == ACTIVE_55

    active_items = [_item(rid, "compliant", reason_code="requirement_satisfied") for rid in ACTIVE_55]
    for it in active_items:
        it.update(ensure_seven_state_fields(it))
    paused_items = [
        project_customer_safe_result_item(
            dict(phase_scope.build_luxian_0609_pending_definition_result(rid)),
            hmac_key="wp2-test-key",
        )
        for rid in PAUSED_28
    ]
    all_items = active_items + paused_items
    counts = saved_record_counts(all_items, scope=delivery_scope, filters=filters)
    assert counts == {
        "execution_rule_count": 55,
        "executable_result_count": 55,
        "paused_placeholder_count": 28,
    }

    std_55 = _std(ACTIVE_55)
    case_with_83 = {
        "status": "ready",
        "envelope_id": "env-sc02",
        "rule_set_version": "2026-06-09",
        "rule_set_key": std_55["rule_set_key"],
        "items": all_items,
        "result_rule_scope": delivery_scope,
        **counts,
    }
    report_ids = _extract_included_rule_ids(case_with_83)
    assert report_ids is not None and len(report_ids) == 83

    normal = score_result(all_items, std_55, included_rule_ids=report_ids)
    special = score_special_report_cases({IDENTITY: case_with_83}, standard_loader=lambda _: std_55)[0][IDENTITY]
    exported = _item_coverage_summary(all_items, case_with_83)
    agg = summarize_luxian_0609_results(all_items)
    no_explicit = score_result(all_items, std_55, included_rule_ids=[])

    for res in (normal, no_explicit):
        assert res["score"] == 100.0
        assert res["grade"] == "甲"
        assert res["grade_withheld"] is False
        assert res["evaluable_denominator"] == 55
        assert res["evaluable_numerator"] == 55
        assert res["evaluable_coverage_pct"] == 100.0
        assert res["not_executed_count"] == 0

    assert special["report_score"] == 100.0
    assert special["report_grade"] == "甲"
    assert special["report_grade_withheld"] is False
    assert special["report_formal_included_count"] == 55
    assert exported["evaluable_denominator"] == 55
    assert exported["grade_withheld"] is False
    assert agg["evaluable_denominator"] == 55

    # 暂停高分否决对照：即使标准中暂停规则配置为高分一票否决，冻结暂停占位也不得触发扣分或暂未评级
    full_std = _std(
        DEFAULT_83,
        amounts=[20.0 if rid in PAUSED_28 else 1.0 for rid in DEFAULT_83],
        veto_ids=set(PAUSED_28),
    )
    veto_checked = score_result(all_items, full_std, included_rule_ids=delivery_scope)
    assert veto_checked["score"] == 100.0
    assert veto_checked["grade"] == "甲"
    assert veto_checked["veto_hit"] is False
    assert veto_checked["grade_withheld"] is False
    assert veto_checked["unevaluated_critical_rule_ids"] == []

    # 仅验收规则（04-01-02 / 04-03-01）绝不进入正式评级分母
    acc_items = [_item(rid, "data_gap", reason_code="source_empty") for rid in ACCEPTANCE_ONLY]
    with_acc = score_result(
        active_items + acc_items,
        std_55,
        included_rule_ids=[*ACTIVE_55, *ACCEPTANCE_ONLY],
    )
    assert with_acc["evaluable_denominator"] == 55
    assert with_acc["grade_withheld"] is False
    assert with_acc["grade"] == "甲"


def test_sc02_preserves_real_missing_and_active_not_executed_protections() -> None:
    active_items = [_item(rid, "compliant", reason_code="requirement_satisfied") for rid in ACTIVE_55]
    paused_items = [
        project_customer_safe_result_item(
            dict(phase_scope.build_luxian_0609_pending_definition_result(rid)),
            hmac_key="wp2-test-key",
        )
        for rid in PAUSED_28
    ]
    std_55 = _std(ACTIVE_55)

    # 真实缺少 1 条正式启用规则（即使传入 83 条交付范围）仍严格触发 missing_included_results
    missing_one = score_result(active_items[1:] + paused_items, std_55, included_rule_ids=DEFAULT_83)
    assert missing_one["formal_included_count"] == 55
    assert missing_one["missing_result_count"] == 1
    assert missing_one["missing_result_rule_ids"] == [ACTIVE_55[0]]
    assert missing_one["grade_withheld"] is True
    assert "missing_included_results" in missing_one["grade_withheld_reasons"]

    # 正式启用规则出现真实 not_executed（即使原因码异常写成 policy_definition_pending）仍保留在分母保护
    unexec_active = [_item(ACTIVE_55[0], "not_executed", reason_code="policy_definition_pending")] + active_items[1:]
    scored_unexec = score_result(unexec_active + paused_items, std_55, included_rule_ids=DEFAULT_83)
    assert scored_unexec["formal_included_count"] == 55
    assert scored_unexec["not_executed_count"] == 1
    assert scored_unexec["evaluable_numerator"] == 54
    assert scored_unexec["evaluable_denominator"] == 55

    # 历史冻结任务真实执行了已暂停规则（非占位）仍按历史实评保留
    old_active_59 = [*ACTIVE_55, "LX0609-04-02-06", "LX0609-04-02-08", "LX0609-04-02-09", "LX0609-09-02-01"]
    old_paused_24 = [rid for rid in PAUSED_28 if rid not in set(old_active_59)]
    old_filters = {
        "scoped_customer_rule_ids": DEFAULT_83,
        "rule_ids": old_active_59,
        "paused_customer_rule_ids": old_paused_24,
    }
    assert len(saved_record_formal_rule_scope(old_filters, CaseRef(*IDENTITY))) == 59


# ===========================================================================
# 2. SC04 & X12: evaluation_window_not_mature 统一投影为 S06 与 43/54 边界
# ===========================================================================


@pytest.mark.parametrize(
    "rule_id",
    [
        "LX0609-06-04-01",
        "LX0609-06-01-04",
        "LX0609-06-01-05",
        "LX0609-03-01-04",
        "LX0609-10-02-01",
    ],
)
def test_sc04_x12_immature_window_projects_to_s06_never_s03(rule_id: str) -> None:
    for raw_status in ("not_applicable", "data_gap"):
        row = _item(rule_id, raw_status, reason_code="evaluation_window_not_mature")
        proj = project_seven_state_status(row)
        assert proj["business_status_code"] == "S06"
        assert proj["business_status"] == "evaluation_pending"
        assert proj["business_status_label"] == "暂未到评价时点"
        assert proj["data_gap_subcode"] is None

        # 残留旧持久化 S03 字段必须被 ensure_seven_state_fields 纠正为 S06
        stale = {
            **row,
            "business_status_code": "S03",
            "business_status": "not_applicable",
            "business_status_label": "不适用",
            "business_reason_summary": "不适用",
            "business_dimension": "clinical",
            "data_gap_subcode": None,
        }
        rebuilt = ensure_seven_state_fields(stale)
        assert rebuilt["business_status_code"] == "S06"

    # 真正不适用（trigger_absent_complete）仍保持 S03
    true_na = project_seven_state_status(_item(rule_id, "not_applicable", reason_code="trigger_absent_complete"))
    assert true_na["business_status_code"] == "S03"


def test_sc04_coverage_boundary_43_of_54_withheld_matches_controlled_s06() -> None:
    target = "LX0609-06-04-01"
    others = [rid for rid in ACTIVE_55 if rid != target]
    base = [
        _item(
            rid,
            "compliant" if idx < 43 else "data_gap" if idx < 53 else "not_applicable",
            reason_code="requirement_satisfied" if idx < 43 else "source_empty" if idx < 53 else "trigger_absent_complete",
        )
        for idx, rid in enumerate(others)
    ]
    std = _std(ACTIVE_55)
    immature_na = _item(target, "not_applicable", reason_code="evaluation_window_not_mature")
    immature_gap = _item(target, "data_gap", reason_code="evaluation_window_not_mature")

    res_na = score_result(base + [immature_na], std, included_rule_ids=ACTIVE_55)
    res_gap = score_result(base + [immature_gap], std, included_rule_ids=ACTIVE_55)
    assert res_na["evaluable_numerator"] == res_gap["evaluable_numerator"] == 43
    assert res_na["evaluable_denominator"] == res_gap["evaluable_denominator"] == 54
    assert res_na["evaluable_coverage"] == pytest.approx(43 / 54, abs=1e-4)
    assert res_na["grade_withheld"] is True
    assert res_na["grade"] is None
    assert res_na["seven_state_counts"]["S06"] == 1
    assert res_na["seven_state_counts"]["S03"] == 1


# ===========================================================================
# 3. SC01 + B1（转科记录去重）+ J03 / J04 / J05
# ===========================================================================


def _transfer_order(oid: str, name: str, clock: str, status: str = "执行") -> dict[str, Any]:
    return {
        "order_id": oid,
        "order_name": name,
        "order_type": "治疗",
        "order_status": status,
        "prescribed_datetime": clock,
        "planned_start_datetime": clock,
    }


def _transfer_doc(did: str, title: str, clock: str, src: str, dest: str, *, include_depts: bool = True) -> dict[str, Any]:
    body = (
        f"转出科室：{src}。转入科室：{dest}。诊疗经过：入院后予抗感染及补液治疗。"
        f"转科原因：需进一步专科治疗。目前情况：神志清楚，生命体征平稳。"
        + ("注意事项：转运时持续监护。" if "转出" in title else "转入诊疗计划：继续抗感染治疗并复查血常规。")
    )
    row: dict[str, Any] = {
        "document_id": did,
        "document_title": title,
        "record_datetime": clock,
        "record_content": body,
        "document_status": "Save",
    }
    if include_depts:
        row["transferout_department"] = src
        row["transferin_department"] = dest
    return row


def _eval_transfer_pair(
    orders: list[dict[str, Any]],
    *,
    ti: list[dict[str, Any]],
    to: list[dict[str, Any]],
    daily: list[dict[str, Any]] = (),
    coverage: bool = True,
) -> list[dict[str, Any]]:
    results = []
    for rid in ("LX0609-10-02-01", "LX0609-10-02-02"):
        out = evaluate_transfer_documentation(
            rule_id=rid,
            nondrug_order_error="",
            transfer_in_error="",
            transfer_out_error="",
            nondrug_order_rows=orders,
            transfer_in_rows=ti,
            transfer_out_rows=to,
            daily_course_rows=daily,
            evaluation_horizon_datetime=datetime(2026, 10, 15, 12, 0, 0),
            source_coverage_complete=coverage,
        )
        facts = None
        if out.display_facts is not None:
            facts = validate_luxian_0609_published_customer_display_facts(
                rule_id=rid,
                raw=dict(out.display_facts),
                status=out.final_state,
                reason_code=out.reason_code,
            )
        results.append(
            _item(
                rid,
                out.final_state,
                reason_code=out.reason_code,
                customer_display_facts=facts,
            )
        )
    return results


def test_sc01_b1_transfer_dedup_missing_late_mixed_and_multi_event() -> None:
    t_ids = ["LX0609-10-02-01", "LX0609-10-02-02"]
    std = _std(t_ids, [2.0, 3.0])
    o1 = _transfer_order("O1", "转入心内科", "2026-10-03 10:00:00")
    a1 = _transfer_doc("A1", "转出记录", "2026-10-03 10:05:00", "呼吸内科", "心内科")
    b1 = _transfer_doc("B1", "转入记录", "2026-10-03 11:00:00", "呼吸内科", "心内科")
    b1_late = _transfer_doc("B1", "转入记录", "2026-10-04 10:00:01", "呼吸内科", "心内科")

    # 1. 同次转科仅缺转出 -> 10-02-02 主扣 3，10-02-01 关联免扣 -> 97.0
    only_out_missing = _eval_transfer_pair([o1], ti=[b1], to=[])
    s_missing = _score_both(only_out_missing, std)
    assert s_missing["score"] == 97.0
    assert [d["rule_id"] for d in s_missing["deductions"]] == ["LX0609-10-02-02"]
    assert [s["rule_id"] for s in s_missing["suppressed_deductions"]] == ["LX0609-10-02-01"]

    # 2. 若 10-02-02 未参评（仅配置 10-02-01）-> 保留 10-02-01 扣 2 -> 98.0
    std_01_only = _std(["LX0609-10-02-01"], [2.0])
    s_01_only = _score_both(only_out_missing, std_01_only, included=["LX0609-10-02-01"])
    assert s_01_only["score"] == 98.0
    assert [d["rule_id"] for d in s_01_only["deductions"]] == ["LX0609-10-02-01"]

    # 3. 已书写但超 24h -> 10-02-01 正常扣 2 -> 98.0，绝不被免扣
    late_only = _eval_transfer_pair([o1], ti=[b1_late], to=[a1])
    s_late = _score_both(late_only, std)
    assert s_late["score"] == 98.0
    assert [d["rule_id"] for d in s_late["deductions"]] == ["LX0609-10-02-01"]
    assert s_late["suppressed_deductions"] == []

    # 4. 同次转科：转出缺失 + 转入迟写 -> 两侧独立责任分别扣分 -> 95.0
    mixed_same = _eval_transfer_pair([o1], ti=[b1_late], to=[])
    s_mixed_same = _score_both(mixed_same, std)
    assert s_mixed_same["score"] == 95.0
    assert [d["rule_id"] for d in s_mixed_same["deductions"]] == ["LX0609-10-02-01", "LX0609-10-02-02"]

    # 5. 两次转科：第1次缺转出 + 第2次转入迟写 -> 分别扣分 -> 95.0
    o2 = _transfer_order("O2", "转入康复科", "2026-10-07 10:00:00")
    a2 = _transfer_doc("A2", "转出记录", "2026-10-07 10:05:00", "心内科", "康复科")
    b2_late = _transfer_doc("B2", "转入记录", "2026-10-08 11:00:00", "心内科", "康复科")
    multi_mixed = _eval_transfer_pair([o1, o2], ti=[b1, b2_late], to=[a2])
    s_multi_mixed = _score_both(multi_mixed, std)
    assert s_multi_mixed["score"] == 95.0
    assert [d["rule_id"] for d in s_multi_mixed["deductions"]] == ["LX0609-10-02-01", "LX0609-10-02-02"]

    # 6. 两次转科：第1次缺转出 + 第2次缺转入（均为缺件无迟写）-> 仅 10-02-02 主扣 -> 97.0
    multi_both_missing = _eval_transfer_pair([o1, o2], ti=[b1], to=[a2])
    s_multi_missing = _score_both(multi_both_missing, std)
    assert s_multi_missing["score"] == 97.0
    assert [d["rule_id"] for d in s_multi_missing["deductions"]] == ["LX0609-10-02-02"]


def test_j03_j04_j05_transfer_documentation_fixes() -> None:
    o1 = _transfer_order("O1", "转入心内科", "2026-10-03 10:00:00")
    a1 = _transfer_doc("A1", "转出记录", "2026-10-03 10:05:00", "呼吸内科", "心内科")
    b1 = _transfer_doc("B1", "转入记录", "2026-10-03 11:00:00", "呼吸内科", "心内科")
    o2 = _transfer_order("O2", "转入康复科", "2026-10-07 10:00:00")
    daily_a2 = _transfer_doc("A2", "转出记录", "2026-10-07 10:05:00", "心内科", "康复科", include_depts=False)
    daily_b2 = _transfer_doc("B2", "转入记录", "2026-10-07 11:00:00", "心内科", "康复科", include_depts=False)

    # J03 (T_mixed): 第1次在专表、第2次在日常病程 -> 均须合规
    mixed = _eval_transfer_pair([o1, o2], ti=[b1], to=[a1], daily=[daily_a2, daily_b2])
    assert [it["status"] for it in mixed] == ["compliant", "compliant"]
    assert [e["status"] for e in mixed[0]["customer_display_facts"]["event_checks"]] == ["compliant", "compliant"]

    # J03 防回归：同次转科专表与日常病程存在镜像副本时，不误判 association_failed (multiple)
    mirrored_b1 = _transfer_doc("B1_COPY", "转入记录", "2026-10-03 11:02:00", "呼吸内科", "心内科", include_depts=False)
    dedup_single = _eval_transfer_pair([o1], ti=[b1], to=[a1], daily=[mirrored_b1])
    assert [it["status"] for it in dedup_single] == ["compliant", "compliant"]

    # J04 (T_to / T_to_existing / T_plan / T_na): “转至心内科”须入筛，“拟转入/拟转至/常规护理”仍排除
    assert len(select_transfer_order_rows([_transfer_order("O_TO", "转至心内科", "2026-10-03 10:00:00")])) == 1
    assert len(select_transfer_order_rows([_transfer_order("O_TO2", "转往心内科", "2026-10-03 10:00:00")])) == 1
    assert select_transfer_order_rows([_transfer_order("O_PLAN", "拟转入心内科", "2026-10-03 10:00:00")]) == ()
    assert select_transfer_order_rows([_transfer_order("O_PLAN2", "拟转至心内科", "2026-10-03 10:00:00")]) == ()
    assert select_transfer_order_rows([_transfer_order("O_NA", "常规护理", "2026-10-03 10:00:00")]) == ()

    # J05 (T_late_partial): 转入已独立超 24h，转出表覆盖不明 -> 10-02-01 判 threshold_exceeded，10-02-02 维持 candidate_scope_incomplete
    b1_late = _transfer_doc("B1", "转入记录", "2026-10-04 10:00:01", "呼吸内科", "心内科")
    late_partial = _eval_transfer_pair([o1], ti=[b1_late], to=[], coverage=False)
    assert (late_partial[0]["status"], late_partial[0]["reason_code"]) == ("non_compliant", "threshold_exceeded")
    assert (late_partial[1]["status"], late_partial[1]["reason_code"]) == ("data_gap", "candidate_scope_incomplete")


# ===========================================================================
# 4. X11 & Z01 / Z02 + 1,485 对不变量
# ===========================================================================


def test_x11_multi_event_subset_suppression_via_event_results_and_dedup_event_keys() -> None:
    std = _std(["LX0609-06-01-04", "LX0609-06-01-05"], [3.0, 2.0])

    # X11 场景 A（顶层 event_key 相同，但 05 在 event_results 中另有第 2 份独立未分析 MRI）
    items_event_results = [
        _item(
            "LX0609-06-01-04",
            "non_compliant",
            customer_display_facts={
                "event_key": "exam:X2",
                "event_count": 2,
                "event_results": [
                    {"event_position": 1, "event_status": "non_compliant", "report_time": "2026-06-02 14:00:00"},
                    {"event_position": 2, "event_status": "compliant", "report_time": "2026-06-04 14:00:00"},
                ],
            },
        ),
        _item(
            "LX0609-06-01-05",
            "non_compliant",
            customer_display_facts={
                "event_key": "exam:X2",
                "event_count": 2,
                "event_results": [
                    {"event_position": 1, "event_status": "non_compliant", "report_time": "2026-06-02 14:00:00"},
                    {"event_position": 2, "event_status": "non_compliant", "report_time": "2026-06-04 14:00:00"},
                ],
            },
        ),
    ]
    scored_a = _score_both(items_event_results, std)
    assert scored_a["score"] == 95.0
    assert [d["rule_id"] for d in scored_a["deductions"]] == ["LX0609-06-01-04", "LX0609-06-01-05"]

    # X11 场景 B（显式 dedup_event_keys 契约：次责存在主责未覆盖键 -> 必须保留扣分；全子集 -> 整条免扣）
    items_partial = [
        _item("LX0609-06-01-04", "non_compliant", customer_display_facts={"dedup_event_keys": ["exam:X2"]}),
        _item("LX0609-06-01-05", "non_compliant", customer_display_facts={"dedup_event_keys": ["exam:X1", "exam:X2"]}),
    ]
    assert _score_both(items_partial, std)["score"] == 95.0

    items_subset = [
        _item("LX0609-06-01-04", "non_compliant", customer_display_facts={"dedup_event_keys": ["exam:X1", "exam:X2"]}),
        _item("LX0609-06-01-05", "non_compliant", customer_display_facts={"dedup_event_keys": ["exam:X1", "exam:X2"]}),
    ]
    scored_subset = _score_both(items_subset, std)
    assert scored_subset["score"] == 97.0
    assert [d["rule_id"] for d in scored_subset["deductions"]] == ["LX0609-06-01-04"]


def test_z01_z02_consultation_subset_and_temporal_modifier_normalization() -> None:
    std = _std(["LX0609-03-01-04", "LX0609-03-01-05"], [4.0, 2.0])

    # Z02 同会诊仅时间修饰词差异（明晨/今日/明天）-> 规范化后合并，单扣 4 分得 96.0
    for modifier in ("明晨", "今日", "明天"):
        same_advice = [
            _item(
                "LX0609-03-01-04",
                "non_compliant",
                customer_display_facts={"dedup_event_keys": [f"consult:ce_001:建议{modifier}复查血清电解质"]},
            ),
            _item(
                "LX0609-03-01-05",
                "non_compliant",
                customer_display_facts={"dedup_event_keys": ["consult:ce_001:复查血清电解质"]},
            ),
        ]
        scored = _score_both(same_advice, std)
        assert scored["score"] == 96.0
        assert [d["rule_id"] for d in scored["deductions"]] == ["LX0609-03-01-04"]

    # Z02 负对照：不同临床建议绝不合并
    diff_advice = [
        _item(
            "LX0609-03-01-04",
            "non_compliant",
            customer_display_facts={"dedup_event_keys": ["consult:ce_001:建议明晨复查血清电解质"]},
        ),
        _item(
            "LX0609-03-01-05",
            "non_compliant",
            customer_display_facts={"dedup_event_keys": ["consult:ce_001:复查心电图"]},
        ),
    ]
    assert _score_both(diff_advice, std)["score"] == 94.0

    # Z02 负对照：不同会诊绝不合并
    diff_consult = [
        _item(
            "LX0609-03-01-04",
            "non_compliant",
            customer_display_facts={"dedup_event_keys": ["consult:ce_001:建议明晨复查血清电解质"]},
        ),
        _item(
            "LX0609-03-01-05",
            "non_compliant",
            customer_display_facts={"dedup_event_keys": ["consult:ce_002:复查血清电解质"]},
        ),
    ]
    assert _score_both(diff_consult, std)["score"] == 94.0

    # Z01 部分重叠：次责 05 存在独立未处置建议 -> 必须保留 05 扣分（94.0）
    partial_z01 = [
        _item("LX0609-03-01-04", "non_compliant", customer_display_facts={"dedup_event_keys": ["consult:ce_001:心超"]}),
        _item(
            "LX0609-03-01-05",
            "non_compliant",
            customer_display_facts={"dedup_event_keys": ["consult:ce_001:心超", "consult:ce_001:电解质"]},
        ),
    ]
    assert _score_both(partial_z01, std)["score"] == 94.0


def test_1485_pairs_invariants_exact_five_primary_secondary_groups() -> None:
    single_deduct_pairs: list[tuple[str, str]] = []
    for a, b in combinations(ACTIVE_55, 2):
        std = _std([a, b], [1.0, 1.0])
        same = _score_both(
            [
                _item(a, customer_display_facts={"event_key": "s1"}),
                _item(b, customer_display_facts={"event_key": "s1"}),
            ],
            std,
        )
        diff = _score_both(
            [
                _item(a, customer_display_facts={"event_key": "s1"}),
                _item(b, customer_display_facts={"event_key": "s2"}),
            ],
            std,
        )
        none_k = _score_both([_item(a), _item(b)], std)
        assert diff["score"] == 98.0
        assert none_k["score"] == 98.0
        if same["score"] == 99.0:
            single_deduct_pairs.append((a[7:], b[7:]))
        else:
            assert same["score"] == 98.0

    assert single_deduct_pairs == [
        ("03-01-04", "03-01-05"),
        ("06-01-04", "06-01-05"),
        ("06-03-03", "06-03-04"),
        ("06-04-01", "06-04-02"),
        ("10-02-01", "10-02-02"),
    ]
