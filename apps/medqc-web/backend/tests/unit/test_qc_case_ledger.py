"""单一逐病例核账模块 case_ledger 的契约与跨入口一致性测试。"""

from __future__ import annotations

import pytest

from app.services import custom_qc_workspace_service as workspace
from app.services.case_identity import CaseRef
from app.services.luxian_0609.customer_explanation_contract import CRITERION_KINDS
from app.services.qc_workspace.case_ledger import (
    reconcile_batch_accounting,
    reconcile_case_scope,
    reconcile_rule_counts,
)


_INST = "SYN-INST-LEDGER"
_REF_A = CaseRef(_INST, "syn_lp_a", "syn_lv_a")
_REF_B = CaseRef(_INST, "syn_lp_b", "syn_lv_b")
_REF_C = CaseRef(_INST, "syn_lp_c", "syn_lv_c")
_SYN_CRITERION = {
    "criterion_id": "syn_criterion_1",
    "kind": sorted(CRITERION_KINDS)[0],
    "status": "failed",
    "reason_code": "synthetic_defect",
}


def _item(ref: CaseRef, rule_id: str, status: str) -> dict:
    rule_meta = workspace.get_luxian_0609_rule(rule_id) or {}
    item = {
        "schema_version": "lx0609-customer-result-v2",
        "institute_id": ref.institute_id,
        "patient_id": ref.patient_id,
        "visit_id": ref.visit_id,
        "record_id": ref.visit_id,
        "record_key": ref.as_key(),
        "rule_id": rule_id,
        "rule_code": rule_id,
        "rule_version": str(rule_meta.get("rule_version") or ""),
        "rule_name": f"合成规则-{rule_id}",
        "status": status,
        "result_status": status,
        "display_status": status,
        "is_compliant": True if status == "compliant" else (False if status == "non_compliant" else None),
        "reason_code": (
            "requirement_satisfied"
            if status == "compliant"
            else ("not_executed_placeholder" if status == "not_executed" else "requirement_violated")
        ),
        "conclusion": f"合成结论-{status}",
        "customer_display_facts": {},
    }
    if status == "non_compliant":
        item["criterion_results"] = [dict(_SYN_CRITERION)]
    return item


def _pick_rules() -> tuple[str, str, str]:
    picked: list[str] = []
    for rule_id in sorted(workspace._luxian_0609_catalog_rule_ids()):
        ok = True
        for st in ("non_compliant", "compliant", "not_executed"):
            try:
                workspace.project_customer_safe_result_item(
                    _item(_REF_A, rule_id, st),
                    hmac_key="synthetic-hmac-key",
                )
            except Exception:
                ok = False
                break
        if ok:
            picked.append(rule_id)
            if len(picked) == 3:
                break
    assert len(picked) == 3
    return picked[0], picked[1], picked[2]


_R1, _R2, _R3 = _pick_rules()
_EXPECTED = [_R1, _R2, _R3]


def _rule_failure(ref: CaseRef, rule_id: str) -> dict:
    return {
        "institute_id": ref.institute_id,
        "patient_id": ref.patient_id,
        "visit_id": ref.visit_id,
        "record_id": ref.visit_id,
        "record_key": ref.as_key(),
        "rule_id": rule_id,
        "rule_code": rule_id,
        "error_phase": "result_status",
        "reason_code": "llm_timeout",
        "error": "synthetic_timeout",
    }


def _capture_failure(ref: CaseRef, reason: str = "material_capture_failed") -> dict:
    return {
        "institute_id": ref.institute_id,
        "patient_id": ref.patient_id,
        "visit_id": ref.visit_id,
        "record_id": ref.visit_id,
        "record_key": ref.as_key(),
        "error_phase": "material_capture",
        "material_failure_stage": "capture",
        "reason_code": reason,
        "error": reason,
    }


def test_reconcile_case_scope_covers_complete_partial_and_material_failed() -> None:
    complete = reconcile_case_scope(
        items=[_item(_REF_A, _R1, "non_compliant"), _item(_REF_A, _R2, "compliant"), _item(_REF_A, _R3, "not_executed")],
        failures=[],
        ref=_REF_A,
        expected_rules=_EXPECTED,
        allow_complete_without_failures=True,
    )
    assert complete.status == "complete"
    assert complete.delivered_rule_ids == (_R1, _R2, _R3)
    assert complete.failed_rule_ids == ()

    partial = reconcile_case_scope(
        items=[_item(_REF_B, _R1, "compliant"), _item(_REF_B, _R3, "not_executed")],
        failures=[_rule_failure(_REF_B, _R2)],
        ref=_REF_B,
        expected_rules=_EXPECTED,
        allow_complete_without_failures=True,
    )
    assert partial.status == "partial_failed"
    assert partial.delivered_rule_ids == (_R1, _R3)
    assert partial.failed_rule_ids == (_R2,)

    blocked = reconcile_case_scope(
        items=[],
        failures=[_capture_failure(_REF_C)],
        ref=_REF_C,
        expected_rules=_EXPECTED,
        allow_complete_without_failures=True,
    )
    assert blocked.status == "material_failed"
    assert blocked.material_failure == {
        "reason_code": "material_capture_failed",
        "failure_stage": "material_capture",
    }


def test_reconcile_case_scope_fails_closed_on_conflicts_and_gaps() -> None:
    # 同一规则同时出现在成功与失败中 -> 拒绝。
    with pytest.raises(ValueError, match="saved_partial_scope_invalid"):
        reconcile_case_scope(
            items=[_item(_REF_A, _R1, "compliant"), _item(_REF_A, _R2, "compliant"), _item(_REF_A, _R3, "not_executed")],
            failures=[_rule_failure(_REF_A, _R2)],
            ref=_REF_A,
            expected_rules=_EXPECTED,
        )

    # 缺规则且无失败记录 -> 拒绝。
    with pytest.raises(ValueError, match="saved_partial_scope_invalid"):
        reconcile_case_scope(
            items=[_item(_REF_A, _R1, "compliant"), _item(_REF_A, _R2, "compliant")],
            failures=[],
            ref=_REF_A,
            expected_rules=_EXPECTED,
            allow_complete_without_failures=True,
        )

    # 既有保存项又有取材失败 -> 拒绝。
    with pytest.raises(ValueError, match="saved_partial_failure_invalid"):
        reconcile_case_scope(
            items=[_item(_REF_C, _R1, "compliant")],
            failures=[_capture_failure(_REF_C)],
            ref=_REF_C,
            expected_rules=_EXPECTED,
        )


def test_reconcile_rule_counts_explicit_compliant_in_full_mode_and_omitted_compliant_in_custom_mode() -> None:
    # LX0609 全量保存模式：未知状态不会被减法误算成合规，取材失败零结果贡献为 0。
    full_ledger = reconcile_rule_counts(
        rule_items=[
            _item(_REF_A, _R1, "compliant"),
            {**_item(_REF_B, _R1, "unknown_future_status")},
        ],
        rule_failures=[],
        total_records=3,
        full_item_mode=True,
        material_blocked_record_keys=[_REF_C.as_key()],
    )
    assert full_ledger.success_count == 2
    assert full_ledger.compliant_records == 1
    assert full_ledger.material_blocked_records == 1

    # 普通自定义规则仅保存问题项：全合规（0 明细）记成功 1、合规 1；取材阻断病例不计入成功或合规。
    custom_all_ok = reconcile_rule_counts(
        rule_items=[],
        rule_failures=[],
        total_records=1,
        full_item_mode=False,
    )
    assert custom_all_ok.success_count == 1
    assert custom_all_ok.compliant_records == 1
    assert custom_all_ok.material_blocked_records == 0

    custom_mixed = reconcile_rule_counts(
        rule_items=[_item(_REF_B, "CUSTOM-01", "non_compliant")],
        rule_failures=[],
        total_records=3,
        full_item_mode=False,
        material_blocked_record_keys=[_REF_C.as_key()],
    )
    assert custom_mixed.success_count == 2
    assert custom_mixed.issue_records == 1
    assert custom_mixed.compliant_records == 1
    assert custom_mixed.material_blocked_records == 1


def test_reconcile_batch_accounting_deduplicates_capture_failures_and_matches_customer_projection() -> None:
    items = [
        _item(_REF_A, _R1, "non_compliant"),
        _item(_REF_A, _R2, "compliant"),
        _item(_REF_A, _R3, "not_executed"),
        _item(_REF_B, _R1, "non_compliant"),
        _item(_REF_B, _R3, "not_executed"),
    ]
    failures = [
        _rule_failure(_REF_B, _R2),
        _capture_failure(_REF_C),
        _capture_failure(_REF_C),  # 同一病例重复取材失败按三键去重只计 1 份
    ]
    ledger = reconcile_batch_accounting(
        batch_items=items,
        batch_failures=failures,
        execution_rule_count=2,
        customer_rule_count=3,
    )
    assert ledger.complete_record_count == 1
    assert ledger.partial_record_count == 1
    assert ledger.material_failed_record_count == 1
    assert ledger.executable_result_count == 3
    assert ledger.confirmed_issue_count == 2
    assert ledger.failed_rule_count == 1
    assert ledger.completed_rule_count == 5

    # 同一病例既有旧部分结果又有本次补跑取材失败（extra_material_failures）：合并算 1 份部分完成，本次取材失败也计 1 份。
    retry_ledger = reconcile_batch_accounting(
        batch_items=[_item(_REF_B, _R1, "non_compliant"), _item(_REF_B, _R3, "not_executed")],
        batch_failures=[_rule_failure(_REF_B, _R2)],
        extra_material_failures=[_capture_failure(_REF_B)],
        execution_rule_count=2,
        customer_rule_count=3,
    )
    assert retry_ledger.complete_record_count == 0
    assert retry_ledger.partial_record_count == 1
    assert retry_ledger.material_failed_record_count == 1

    # 客户安全投影从无预设摘要的原始条目推导时，与 case_ledger 汇总完全一致。
    raw_job = {
        "id": "job-ledger-parity",
        "status": "failed",
        "total_records": 3,
        "success_count": 1,
        "failed_count": 2,
        "filters": {
            "rule_set_key": workspace.LUXIAN_0609_RULE_SET_KEY,
            "rule_ids": [_R1, _R2],
            "scoped_customer_rule_ids": _EXPECTED,
            "paused_customer_rule_ids": [_R3],
            "customer_rule_count": 3,
            "execution_rule_count": 2,
        },
        "summary": {
            "total_records": 3,
            "success_count": 1,
            "failed_count": 2,
            "execution_status": "partial_failed",
        },
        "items": items,
        "failed_records": failures,
    }
    safe = workspace.project_customer_safe_batch_job(raw_job, hmac_key="synthetic-hmac-key")
    safe_summary = safe["summary"]
    assert safe_summary["complete_record_count"] == ledger.complete_record_count
    assert safe_summary["partial_record_count"] == ledger.partial_record_count
    assert safe_summary["material_failed_record_count"] == ledger.material_failed_record_count
    assert safe_summary["executable_result_count"] == ledger.executable_result_count
    assert safe_summary["confirmed_issue_count"] == ledger.confirmed_issue_count
    assert safe_summary["failed_rule_count"] == ledger.failed_rule_count
    assert safe_summary["completed_rule_count"] == ledger.completed_rule_count


def test_p1_batch_complete_count_matches_single_case_scope_on_missing_rule() -> None:
    """P1 验收：LX0609 病例应交付 2 条规则但仅存 1 条且无失败记录时，单例拒绝且批次不计完整。"""
    two_rules = [_R1, _R2]
    incomplete_items = [_item(_REF_A, _R1, "compliant")]

    with pytest.raises(ValueError, match="saved_partial_scope_invalid"):
        reconcile_case_scope(
            items=incomplete_items,
            failures=[],
            ref=_REF_A,
            expected_rules=two_rules,
            allow_complete_without_failures=True,
        )

    batch_ledger = reconcile_batch_accounting(
        batch_items=incomplete_items,
        batch_failures=[],
        execution_rule_count=2,
        customer_rule_count=2,
        expected_rules=two_rules,
    )
    assert batch_ledger.complete_record_count == 0
    assert _REF_A.as_key() in batch_ledger.unreconciled_record_keys

    # 普通自定义规则（未传 expected_rules，允许省略合规明细）仍保留既有合同。
    custom_batch = reconcile_batch_accounting(
        batch_items=[_item(_REF_A, "CUSTOM-01", "non_compliant")],
        batch_failures=[],
        execution_rule_count=2,
        customer_rule_count=2,
    )
    assert custom_batch.complete_record_count == 1


def test_p2_failed_rule_retry_merge_writes_back_all_status_counts_for_preserved_cases() -> None:
    """P2 验收：病例 A 原为 data_gap、病例 B 补跑后为 compliant，合并后必须完整回写所有状态计数。"""
    from app.services.qc_workspace.failed_rule_retry import merge_failed_rule_retry_rule_results

    case_a_data_gap = _item(_REF_A, _R1, "data_gap")
    case_b_compliant = _item(_REF_B, _R1, "compliant")
    # 模拟本次仅补跑 B 后生成的模板：data_quality_gap_records 为 0，不应沿用旧模板覆盖 A 的 data_gap。
    rebuilt = merge_failed_rule_retry_rule_results(
        base_rule_results=[
            {
                "rule_code": _R1,
                "rule_name": f"合成规则-{_R1}",
                "total_records": 2,
                "data_quality_gap_records": 1,
                "uncertain_records": 0,
                "not_applicable_records": 0,
                "rejected_by_system_records": 0,
            }
        ],
        retry_rule_results=[
            {
                "rule_code": _R1,
                "rule_name": f"合成规则-{_R1}",
                "total_records": 1,
                "data_quality_gap_records": 0,
                "uncertain_records": 0,
                "not_applicable_records": 0,
                "rejected_by_system_records": 0,
            }
        ],
        merged_items=[case_a_data_gap, case_b_compliant],
        merged_failures=[],
        total_records=2,
    )
    assert len(rebuilt) == 1
    row = rebuilt[0]
    assert row["success_count"] == 2
    assert row["compliant_records"] == 1
    assert row["data_quality_gap_records"] == 1
    assert row["issue_records"] == 0
    assert row["uncertain_records"] == 0
    assert row["not_applicable_records"] == 0
    assert row["rejected_by_system_records"] == 0

    # 覆盖待复核、不适用与系统拒判的合并回写。
    rebuilt_other = merge_failed_rule_retry_rule_results(
        base_rule_results=[{"rule_code": _R2, "rule_name": f"合成规则-{_R2}"}],
        retry_rule_results=[{"rule_code": _R2, "rule_name": f"合成规则-{_R2}", "uncertain_records": 0, "not_applicable_records": 0, "rejected_by_system_records": 0}],
        merged_items=[
            _item(_REF_A, _R2, "uncertain"),
            _item(_REF_B, _R2, "not_applicable"),
            {**_item(_REF_C, _R2, "non_compliant"), "display_status": "rejected_by_system"},
        ],
        merged_failures=[],
        total_records=3,
    )
    other = rebuilt_other[0]
    assert other["success_count"] == 3
    assert other["issue_records"] == 0
    assert other["uncertain_records"] == 1
    assert other["not_applicable_records"] == 1
    assert other["rejected_by_system_records"] == 1
    assert other["compliant_records"] == 0


def test_p2_reconcile_case_scope_rejects_items_and_failures_belonging_to_another_case() -> None:
    """P2 验收：公共单病例函数必须校验所有条目与失败记录的三键归属等于 ref（含取材失败早返回分支）。"""
    # 传入病例 A 的合法合规结果，但 ref 为病例 B -> 必须拒绝，绝不返回 complete。
    with pytest.raises(ValueError, match="saved_partial_result_invalid"):
        reconcile_case_scope(
            items=[_item(_REF_A, _R1, "compliant")],
            failures=[],
            ref=_REF_B,
            expected_rules=[_R1],
            allow_complete_without_failures=True,
        )

    # 传入病例 A 的取材失败记录，但 ref 为病例 B -> 早返回分支也必须拒绝。
    with pytest.raises(ValueError, match="saved_partial_failure_invalid"):
        reconcile_case_scope(
            items=[],
            failures=[_capture_failure(_REF_A)],
            ref=_REF_B,
            expected_rules=[_R1],
            allow_complete_without_failures=True,
        )

    # 传入病例 A 的规则失败记录，但 ref 为病例 B -> 拒绝。
    with pytest.raises(ValueError, match="saved_partial_failure_invalid"):
        reconcile_case_scope(
            items=[_item(_REF_B, _R1, "compliant")],
            failures=[_rule_failure(_REF_A, _R2)],
            ref=_REF_B,
            expected_rules=[_R1, _R2],
        )


def test_p2_legacy_visit_id_record_rule_map_agrees_across_single_batch_and_projection() -> None:
    """P2 验收：旧任务用 visit_id 保存逐例规则（A=R1、B=R2），两例交齐时单病例、批次与客户摘要均报 2 份完整。"""
    from app.services import custom_qc_workspace_service as workspace
    from app.services.qc_workspace.partial_record_read import (
        resolve_frozen_batch_rule_scopes,
        saved_record_rule_scope,
    )

    filters = {
        "rule_set_key": "luxian_0609_qc_v1",
        "rule_ids": [_R1, _R2],
        "scoped_customer_rule_ids": [_R1, _R2],
        "record_refs": [_REF_A.as_dict(), _REF_B.as_dict()],
        "record_rule_map": {
            _REF_A.visit_id: [_R1],
            _REF_B.visit_id: [_R2],
        },
    }
    items = [_item(_REF_A, _R1, "compliant"), _item(_REF_B, _R2, "compliant")]

    # 1. 单病例读回：分别解析 A=[R1]、B=[R2] 并均判完整。
    scope_a = saved_record_rule_scope(filters, _REF_A)
    scope_b = saved_record_rule_scope(filters, _REF_B)
    assert scope_a == [_R1]
    assert scope_b == [_R2]
    assert reconcile_case_scope(
        items=[items[0]],
        failures=[],
        ref=_REF_A,
        expected_rules=scope_a,
        allow_complete_without_failures=True,
    ).status == "complete"
    assert reconcile_case_scope(
        items=[items[1]],
        failures=[],
        ref=_REF_B,
        expected_rules=scope_b,
        allow_complete_without_failures=True,
    ).status == "complete"

    # 2. Worker / 批次核账：复用 resolve_frozen_batch_rule_scopes 后准确报 2 份完整、0 份无法核平。
    resolved = resolve_frozen_batch_rule_scopes(filters, verified_refs=[_REF_A, _REF_B])
    assert resolved.strict_per_case is True
    batch_ledger = reconcile_batch_accounting(
        batch_items=items,
        batch_failures=[],
        execution_rule_count=2,
        customer_rule_count=2,
        expected_rules=resolved.default_rules,
        expected_rules_by_case=resolved.expected_rules_by_case,
        strict_per_case=resolved.strict_per_case,
    )
    assert batch_ledger.complete_record_count == 2
    assert batch_ledger.unreconciled_record_keys == frozenset()

    # 3. 客户任务摘要投影（旧摘要不含 complete_record_count）：同样报 2 份完整。
    raw_job = {
        "id": "syn-legacy-visit-map-job",
        "status": "completed",
        "scene": "final",
        "scope": "all",
        "total_records": 2,
        "success_count": 2,
        "failed_count": 0,
        "filters": filters,
        "summary": {
            "total_records": 2,
            "success_count": 2,
            "failed_count": 0,
        },
        "items": items,
        "failed_records": [],
    }
    safe_job = workspace.project_customer_safe_batch_job(
        raw_job, hmac_key="synthetic-hmac-key"
    )
    assert safe_job["summary"]["complete_record_count"] == 2

    # 4. 越界反例：外院同 visit_id 病例不在原任务 verified_refs 中，不得借旧格式 visit_id 键混入完整数。
    foreign_ref = CaseRef("SYN-INST-OTHER", "syn_p99", _REF_A.visit_id)
    foreign_item = _item(foreign_ref, _R1, "compliant")
    mixed_ledger = reconcile_batch_accounting(
        batch_items=[*items, foreign_item],
        batch_failures=[],
        execution_rule_count=2,
        customer_rule_count=2,
        expected_rules=resolved.default_rules,
        expected_rules_by_case=resolved.expected_rules_by_case,
        strict_per_case=resolved.strict_per_case,
    )
    assert mixed_ledger.complete_record_count == 2
    assert foreign_ref.as_key() in mixed_ledger.unreconciled_record_keys


def test_p2_customer_projection_with_record_rule_map_does_not_inflate_missing_rule_case() -> None:
    """P2 验收：含 record_rule_map 且旧摘要缺 complete_record_count 时，A 应有 R1/R2 却只存 R1 不得计为完整。"""
    from app.services import custom_qc_workspace_service as workspace
    from app.services.qc_workspace.partial_record_read import (
        resolve_frozen_batch_rule_scopes,
        saved_record_rule_scope,
    )

    for include_record_refs in (True, False):
        filters: dict[str, Any] = {
            "rule_set_key": "luxian_0609_qc_v1",
            "rule_ids": [_R1, _R2],
            "scoped_customer_rule_ids": [_R1, _R2],
            "record_rule_map": {
                _REF_A.as_key(): [_R1, _R2],
            },
        }
        if include_record_refs:
            filters["record_refs"] = [_REF_A.as_dict()]

        incomplete_items = [_item(_REF_A, _R1, "compliant")]

        # 单病例读回拒绝将缺规则的 A 计为完整。
        expected_a = saved_record_rule_scope(filters, _REF_A)
        assert expected_a == [_R1, _R2]
        with pytest.raises(ValueError, match="saved_partial_scope_invalid"):
            reconcile_case_scope(
                items=incomplete_items,
                failures=[],
                ref=_REF_A,
                expected_rules=expected_a,
                allow_complete_without_failures=True,
            )

        # 批次核账同样不计完整。
        resolved = resolve_frozen_batch_rule_scopes(filters, verified_refs=[_REF_A])
        batch_ledger = reconcile_batch_accounting(
            batch_items=incomplete_items,
            batch_failures=[],
            execution_rule_count=2,
            customer_rule_count=2,
            expected_rules=resolved.default_rules,
            expected_rules_by_case=resolved.expected_rules_by_case,
            strict_per_case=resolved.strict_per_case,
        )
        assert batch_ledger.complete_record_count == 0
        assert _REF_A.as_key() in batch_ledger.unreconciled_record_keys

        # 客户投影在旧摘要 success_count=1 且缺 complete_record_count 时，不得回退高估为 1 份完整。
        raw_job = {
            "id": f"syn-missing-rule-job-{include_record_refs}",
            "status": "completed",
            "scene": "final",
            "scope": "all",
            "total_records": 1,
            "success_count": 1,
            "failed_count": 0,
            "filters": filters,
            "summary": {
                "total_records": 1,
                "success_count": 1,
                "failed_count": 0,
            },
            "items": incomplete_items,
            "failed_records": [],
        }
        safe_job = workspace.project_customer_safe_batch_job(
            raw_job, hmac_key="synthetic-hmac-key"
        )
        assert safe_job["summary"]["complete_record_count"] == 0, include_record_refs

    # 混合对照：A 缺 R2、B 交齐 R2，旧摘要 success_count=2 且无 complete_record_count -> 客户摘要只报 1 份完整。
    mixed_filters = {
        "rule_set_key": "luxian_0609_qc_v1",
        "rule_ids": [_R1, _R2],
        "scoped_customer_rule_ids": [_R1, _R2],
        "record_refs": [_REF_A.as_dict(), _REF_B.as_dict()],
        "record_rule_map": {
            _REF_A.as_key(): [_R1, _R2],
            _REF_B.as_key(): [_R2],
        },
    }
    mixed_job = {
        "id": "syn-mixed-map-missing-one",
        "status": "completed",
        "scene": "final",
        "scope": "all",
        "total_records": 2,
        "success_count": 2,
        "failed_count": 0,
        "filters": mixed_filters,
        "summary": {
            "total_records": 2,
            "success_count": 2,
            "failed_count": 0,
        },
        "items": [_item(_REF_A, _R1, "compliant"), _item(_REF_B, _R2, "compliant")],
        "failed_records": [],
    }
    mixed_safe = workspace.project_customer_safe_batch_job(
        mixed_job, hmac_key="synthetic-hmac-key"
    )
    assert mixed_safe["summary"]["complete_record_count"] == 1


def test_p2_conflicting_duplicate_case_rule_in_leaf_job_excluded_from_customer_summary_complete_count() -> None:
    """P2 验收：同一叶任务为 A/R1 保存两条矛盾结果（合规与不合规）时，单病例拒绝，批次核账与客户摘要均报 0 份完整。"""
    from app.services import custom_qc_workspace_service as workspace

    filters = {
        "rule_set_key": "luxian_0609_qc_v1",
        "rule_ids": [_R1],
        "scoped_customer_rule_ids": [_R1],
        "record_refs": [_REF_A.as_dict()],
    }
    contradictory_items = [
        _item(_REF_A, _R1, "compliant"),
        _item(_REF_A, _R1, "non_compliant"),
    ]

    # 1. 单病例读回按原约定拒绝。
    with pytest.raises(ValueError, match="saved_partial_result_invalid"):
        reconcile_case_scope(
            items=contradictory_items,
            failures=[],
            ref=_REF_A,
            expected_rules=[_R1],
            allow_complete_without_failures=True,
        )

    # 2. 批次核账报 0 份完整。
    batch_ledger = reconcile_batch_accounting(
        batch_items=contradictory_items,
        batch_failures=[],
        execution_rule_count=1,
        customer_rule_count=1,
        expected_rules=[_R1],
    )
    assert batch_ledger.complete_record_count == 0
    assert _REF_A.as_key() in batch_ledger.unreconciled_record_keys

    # 3. 客户任务摘要：无论旧摘要中 complete_record_count 为缺失、0 还是 1，
    #    只要叶任务明细已检出同病例同规则冲突，客户摘要都必须采用本次核账结果 0。
    for persisted_complete in (None, 0, 1):
        raw_summary: dict[str, Any] = {
            "total_records": 1,
            "success_count": 1,
            "failed_count": 0,
        }
        if persisted_complete is not None:
            raw_summary["complete_record_count"] = persisted_complete
        leaf_job = {
            "id": f"syn-leaf-duplicate-conflict-{persisted_complete}",
            "job_kind": "leaf",
            "status": "completed",
            "scene": "final",
            "scope": "all",
            "total_records": 1,
            "success_count": 1,
            "failed_count": 0,
            "filters": filters,
            "summary": raw_summary,
            "items": contradictory_items,
            "failed_records": [],
        }
        leaf_safe = workspace.project_customer_safe_batch_job(
            leaf_job, hmac_key="synthetic-hmac-key"
        )
        assert leaf_safe["summary"]["complete_record_count"] == 0, persisted_complete

    # 3b. 仅有摘要（未加载明细）时，继续保留持久化的 complete_record_count。
    summary_only_job = {
        "id": "syn-leaf-summary-only-control",
        "job_kind": "leaf",
        "status": "completed",
        "scene": "final",
        "scope": "all",
        "total_records": 1,
        "success_count": 1,
        "failed_count": 0,
        "filters": filters,
        "summary": {
            "total_records": 1,
            "success_count": 1,
            "failed_count": 0,
            "complete_record_count": 1,
        },
        "items": [],
        "failed_records": [],
    }
    summary_only_safe = workspace.project_customer_safe_batch_job(
        summary_only_job, hmac_key="synthetic-hmac-key"
    )
    assert summary_only_safe["summary"]["complete_record_count"] == 1

    # 4. 父子任务聚合（不同子任务/轮次）继续沿用展示去重，不受单叶重复校验误伤。
    parent_job = {
        "id": "syn-parent-dedup-control",
        "job_kind": "parent",
        "status": "completed",
        "scene": "final",
        "scope": "all",
        "total_records": 1,
        "success_count": 1,
        "failed_count": 0,
        "filters": filters,
        "summary": {
            "total_records": 1,
            "success_count": 1,
            "failed_count": 0,
        },
        "items": [],
        "child_jobs": [
            {"id": "syn-child-1", "items": [contradictory_items[0]]},
            {"id": "syn-child-2", "items": [contradictory_items[1]]},
        ],
        "failed_records": [],
    }
    parent_safe = workspace.project_customer_safe_batch_job(
        parent_job, hmac_key="synthetic-hmac-key"
    )
    assert parent_safe["summary"]["complete_record_count"] == 1

