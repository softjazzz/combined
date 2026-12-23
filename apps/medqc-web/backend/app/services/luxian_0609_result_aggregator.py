from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Mapping

from ..core.execution_timing import timed

from .luxian_0609_result_schema import CANONICAL_RESULT_STATUSES
from .luxian_0609.canonical_result_finalizer import (
    CUSTOMER_RESULT_CONTRACT_VIOLATION,
    enforce_luxian_0609_customer_result_contract,
    finalize_luxian_0609_canonical_result,
    finalize_luxian_0609_missing_decision_result,
    finalize_luxian_0609_reduced_customer_result,
)
from .luxian_0609_result_schema import CANONICAL_RESULT_DELIVERY_MODE
from .luxian_0609.decision_reducer import ReducedRuleDecision
from .luxian_0609_legacy_result_adapter import (
    Luxian0609CustomerDisplayFactsError,
    _confidence,
    _copy_customer_fields,
    _copy_native_customer_fields,
    _norm_id,
    _select_best_legacy_result,
    _status,
    adapt_luxian_0609_legacy_customer_result,
    safe_luxian_0609_customer_display_facts,
)
from .luxian_0609_trigger_gate import Luxian0609GateDecision

if TYPE_CHECKING:
    from .luxian_0609.customer_renderer import SafeTraceSink as DecisionTraceSink


logger = logging.getLogger(__name__)
_DEFAULT_FINALIZE_REDUCED_RESULT = finalize_luxian_0609_reduced_customer_result


# 旧单测和外部诊断脚本仍从本模块导入这些私有名称；真实兼容职责已经迁至
# legacy adapter，以下仅保留显式 re-export，不能在聚合器恢复实现。
__all__ = (
    "Luxian0609CustomerDisplayFactsError",
    "_confidence",
    "_copy_customer_fields",
    "_copy_native_customer_fields",
    "_norm_id",
    "_select_best_legacy_result",
    "_status",
    "aggregate_luxian_0609_results",
    "safe_luxian_0609_customer_display_facts",
    "summarize_luxian_0609_results",
)


def _index_reduced_decisions(
    *,
    wrapper_ids: tuple[str, ...],
    reduced_decisions: tuple[ReducedRuleDecision, ...],
) -> dict[str, ReducedRuleDecision]:
    if type(reduced_decisions) is not tuple or any(
        not isinstance(item, ReducedRuleDecision) for item in reduced_decisions
    ):
        raise TypeError("reduced_decisions must be a tuple of ReducedRuleDecision")
    scope = set(wrapper_ids)
    if reduced_decisions and len(wrapper_ids) != len(scope):
        raise ValueError("duplicate customer wrapper scope")
    actual_ids = tuple(item.rule_id for item in reduced_decisions)
    if len(actual_ids) != len(set(actual_ids)):
        raise ValueError("duplicate reduced decision")
    if any(rule_id not in scope for rule_id in actual_ids):
        raise ValueError("reduced decision is outside customer scope")
    actual_id_set = set(actual_ids)
    expected_order = tuple(rule_id for rule_id in wrapper_ids if rule_id in actual_id_set)
    if actual_ids != expected_order:
        raise ValueError("reduced decision order mismatch")
    return {item.rule_id: item for item in reduced_decisions}


@timed("result_assembly")
def aggregate_luxian_0609_results(
    *,
    wrapper_rules: list[dict[str, Any]],
    execution_results: list[dict[str, Any]],
    gate_decisions: dict[str, Luxian0609GateDecision] | None = None,
    format_evidence: bool = True,
    audit_context: dict[str, Any] | None = None,
    reduced_decisions: tuple[ReducedRuleDecision, ...] = (),
    canonical_results: tuple[Mapping[str, Any], ...] = (),
    delivery_mode: str = "legacy_compatible",
    customer_display_facts: tuple[tuple[str, Mapping[str, Any]], ...] = (),
    decision_trace_sink: DecisionTraceSink | None = None,
) -> list[dict[str, Any]]:
    """按客户 wrapper 顺序交付 Canonical 结果。

    已裁决结果只走 Finalizer；历史 direct/native/mapped/gate 输出只在显式
    legacy adapter 内保持兼容。此处不解释业务状态、事实或证据。
    """

    if delivery_mode not in {"legacy_compatible", CANONICAL_RESULT_DELIVERY_MODE}:
        raise ValueError("invalid LX0609 delivery mode")
    # 一次规范化，保留原顺序和空编号过滤，供范围校验和逐条交付共用。
    wrappers = [
        (key, item) for item in wrapper_rules
        if (key := _norm_id(item.get("rule_id") or item.get("rule_code")))
    ]
    wrapper_ids = tuple(key for key, _ in wrappers)
    reduced_by_rule = _index_reduced_decisions(
        wrapper_ids=wrapper_ids, reduced_decisions=reduced_decisions,
    )
    wrapper_rule_ids = set(wrapper_ids)
    canonical_by_rule: dict[str, dict[str, Any]] = {}
    for item in canonical_results:
        if not isinstance(item, Mapping):
            raise ValueError("invalid canonical result")
        rule_id = _norm_id(item.get("rule_id") or item.get("rule_code"))
        if (
            not rule_id
            or rule_id not in wrapper_rule_ids
            or rule_id in canonical_by_rule
            or rule_id in reduced_by_rule
        ):
            raise ValueError("invalid canonical result scope")
        canonical_by_rule[rule_id] = finalize_luxian_0609_canonical_result(item)
    raw_display_facts_by_rule: dict[str, Mapping[str, Any]] = {}
    for rule_id, facts in customer_display_facts:
        normalized_rule_id = _norm_id(rule_id)
        if (
            normalized_rule_id in raw_display_facts_by_rule
            or normalized_rule_id not in wrapper_rule_ids
            or not isinstance(facts, Mapping)
        ):
            raise ValueError("invalid customer display facts scope")
        raw_display_facts_by_rule[normalized_rule_id] = facts

    result_by_rule: dict[str, list[dict[str, Any]]] = {}
    if delivery_mode == "legacy_compatible":
        for item in execution_results:
            key = _norm_id(item.get("rule_id") or item.get("rule_code"))
            if key and key not in reduced_by_rule:
                result_by_rule.setdefault(key, []).append(dict(item))

    decisions = gate_decisions or {}
    customer_results: list[dict[str, Any]] = []
    finalizer_is_default = (
        finalize_luxian_0609_reduced_customer_result is _DEFAULT_FINALIZE_REDUCED_RESULT
    )
    for wrapper_id, wrapper in wrappers:
        reduced = reduced_by_rule.get(wrapper_id)
        contract_checked_at_boundary = False
        try:
            if reduced is not None:
                enforce_at_boundary = (
                    delivery_mode == CANONICAL_RESULT_DELIVERY_MODE
                    and finalizer_is_default
                )
                published = finalize_luxian_0609_reduced_customer_result(
                    decision=reduced,
                    raw_customer_display_facts=raw_display_facts_by_rule.get(wrapper_id),
                    evidence_snapshot=(audit_context or {}).get("evidence_snapshot"),
                    evidence_materials=(audit_context or {}).get("evidence_materials"),
                    trace_sink=decision_trace_sink,
                    **({"enforce_contract": True} if enforce_at_boundary else {}),
                )
                # 默认定稿器已在唯一发布边界完成展示事实与解释合同核验，不再二次重验。
                contract_checked_at_boundary = enforce_at_boundary
            elif delivery_mode == CANONICAL_RESULT_DELIVERY_MODE:
                canonical = canonical_by_rule.get(wrapper_id)
                published = (
                    canonical
                    if canonical is not None
                    else finalize_luxian_0609_missing_decision_result(wrapper=wrapper)
                )
                contract_checked_at_boundary = canonical is None
            else:
                published = adapt_luxian_0609_legacy_customer_result(
                    wrapper=wrapper,
                    result_by_rule=result_by_rule,
                    gate_decision=decisions.get(wrapper_id),
                    format_evidence=format_evidence,
                    audit_context=audit_context,
                    raw_customer_display_facts=raw_display_facts_by_rule.get(wrapper_id),
                )
        except (TypeError, ValueError, KeyError) as error:
            # 单条收口失败只隔离本条；身份/范围等整体结构错误已在循环前校验并继续阻断。
            # 旧兼容交付模式保持原有 fail-closed 语义，不在兼容入口改变行为。
            if delivery_mode != CANONICAL_RESULT_DELIVERY_MODE:
                raise
            logger.warning(
                "LX0609 单条客户结果收口失败，按技术错误隔离: rule_id=%s error_kind=%s",
                wrapper_id,
                type(error).__name__,
            )
            failure_diagnostics = (
                {
                    "failure_kind": "finalizer_contract_exception",
                    "original_status": reduced.final_state.customer_status,
                    "original_reason_code": str(getattr(reduced, "reason_code", "") or ""),
                    "original_evidence_count": 0,
                    "original_evidence": [],
                    "original_fact_ref_count": len(getattr(reduced, "fact_refs", ()) or ()),
                }
                if reduced is not None and hasattr(reduced, "final_state")
                else None
            )
            published = finalize_luxian_0609_missing_decision_result(
                wrapper=wrapper, reason_code=CUSTOMER_RESULT_CONTRACT_VIOLATION, diagnostics=failure_diagnostics,
            )
            contract_checked_at_boundary = True
        customer_results.append(
            enforce_luxian_0609_customer_result_contract(published, wrapper=wrapper)
            if delivery_mode == CANONICAL_RESULT_DELIVERY_MODE and not contract_checked_at_boundary
            else published
        )
    return customer_results


def summarize_luxian_0609_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    from .scoring_service import (
        evaluate_coverage_and_grade_protection,
        resolve_cross_rule_deduplication,
    )

    status_counts: dict[str, int] = {status: 0 for status in CANONICAL_RESULT_STATUSES}
    for item in results:
        # 汇总层只消费 Canonical 结果；不再从 is_compliant 推断临床状态。
        status = str(item.get("status") or "").strip().lower()
        if status not in CANONICAL_RESULT_STATUSES:
            status = "technical_error"
        status_counts[status] += 1
    total = len(results)
    not_applicable = status_counts["not_applicable"]
    data_gap = status_counts["data_gap"]
    not_executed = status_counts["not_executed"]
    technical_error = status_counts["technical_error"]
    compliance_denominator = max(0, total - not_applicable - data_gap - not_executed - technical_error)
    compliant = status_counts["compliant"]
    ai_suggested_non_compliant = status_counts["ai_suggested_non_compliant"]
    ai_suggested_compliant = status_counts["ai_suggested_compliant"]
    confirmed_compliance_rate = (
        round((compliant / compliance_denominator * 100.0), 2)
        if compliance_denominator
        else None
    )
    coverage = evaluate_coverage_and_grade_protection(results)
    dedup_links = resolve_cross_rule_deduplication(results)
    return {
        "customer_rule_count": total,
        "status_counts": status_counts,
        "seven_state_counts": coverage["seven_state_counts"],
        "defect_count": status_counts["non_compliant"],
        "suppressed_deduction_count": len(dedup_links),
        "dedup_links": dedup_links,
        "ai_suggested_non_compliant_count": ai_suggested_non_compliant,
        "ai_suggested_compliant_count": ai_suggested_compliant,
        "not_applicable_count": not_applicable,
        "data_gap_count": data_gap,
        "uncertain_count": status_counts["uncertain"],
        "not_executed_count": not_executed,
        "technical_error_count": technical_error,
        # 确定合规与 AI 建议合规分开计数；零分母时合规率不可计算，返回 None 而非 100.0。
        "confirmed_compliant_count": compliant,
        "compliant_count": compliant,
        "compliance_denominator": compliance_denominator,
        "compliance_rate_calculable": compliance_denominator > 0,
        "confirmed_compliance_rate": confirmed_compliance_rate,
        "compliance_rate": confirmed_compliance_rate,
        # #15 B 可评价覆盖率与暂未评级保护
        "evaluable_coverage": coverage["evaluable_coverage"],
        "evaluable_coverage_pct": coverage["evaluable_coverage_pct"],
        "evaluable_denominator": coverage["evaluable_denominator"],
        "grade_withheld": coverage["grade_withheld"],
        "grade_withheld_reasons": coverage["grade_withheld_reasons"],
        "coverage_summary": coverage["coverage_summary"],
    }
