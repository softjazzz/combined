"""历史独立补跑链的只读结果合并合同（新任务不再创建或触发业务补跑）。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..case_identity import CaseRef


FAILED_RULE_RETRY_FILTER_KEY = "failed_rule_retry"
FAILED_RULE_RETRY_SCHEMA_VERSION = "failed-rule-retry-v1"


def _rule_id(value: Mapping[str, Any]) -> str:
    return str(value.get("rule_id") or value.get("rule_code") or "").strip().upper()


def _case_ref(value: Mapping[str, Any]) -> CaseRef:
    return CaseRef.from_mapping(value)


def _result_key(value: Mapping[str, Any]) -> tuple[str, str, str, str]:
    case_ref = _case_ref(value)
    return (*case_ref, _rule_id(value))


def merge_failed_rule_retry_results(
    *,
    base_items: Sequence[Mapping[str, Any]],
    base_failures: Sequence[Mapping[str, Any]],
    retry_items: Sequence[Mapping[str, Any]],
    retry_failures: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """只允许补跑结果替换原失败病例规则对，避免改写既有有效结果。"""

    pending = {_result_key(value): dict(value) for value in base_failures}
    if any(not all(key) for key in pending):
        raise ValueError("失败规则补跑合并缺少完整病例三坐标或规则号")

    retried_items: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    retried_failures: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for raw_item in retry_items:
        item = dict(raw_item)
        key = _result_key(item)
        if key not in pending:
            raise ValueError("失败规则补跑返回了范围外的临床结果")
        if key in retried_items:
            raise ValueError("失败规则补跑对同一病例规则返回了重复结果")
        retried_items[key] = item
    for raw_failure in retry_failures:
        failure = dict(raw_failure)
        key = _result_key(failure)
        if key not in pending:
            raise ValueError("失败规则补跑返回了范围外的失败项")
        if key in retried_failures:
            raise ValueError("失败规则补跑对同一病例规则返回了重复失败项")
        retried_failures[key] = failure
    if set(retried_items) & set(retried_failures):
        raise ValueError("失败规则补跑对同一病例规则同时返回结果和失败")

    merged_items = [dict(value) for value in base_items]
    merged_items.extend(retried_items.values())
    merged_failures = [
        retried_failures.get(key, original)
        for key, original in pending.items()
        if key not in retried_items
    ]
    return merged_items, merged_failures


def merge_failed_rule_retry_rule_results(
    *,
    base_rule_results: Sequence[Mapping[str, Any]],
    retry_rule_results: Sequence[Mapping[str, Any]],
    merged_items: Sequence[Mapping[str, Any]],
    merged_failures: Sequence[Mapping[str, Any]],
    total_records: int,
) -> list[dict[str, Any]]:
    """重建规则视图，复用统一 case_ledger 使明细、失败数与任务合并结果保持一致。"""

    from .case_ledger import (
        case_key_from_mapping,
        is_material_capture_failure_row,
        reconcile_rule_counts,
    )

    ordered_rule_ids: list[str] = []
    templates: dict[str, dict[str, Any]] = {}
    for raw in [*base_rule_results, *retry_rule_results]:
        rule_result = dict(raw)
        rule_id = _rule_id(rule_result)
        if not rule_id:
            continue
        if rule_id not in templates:
            ordered_rule_ids.append(rule_id)
        templates[rule_id] = {**templates.get(rule_id, {}), **rule_result}

    items_by_rule: dict[str, list[dict[str, Any]]] = {}
    failures_by_rule: dict[str, list[dict[str, Any]]] = {}
    material_blocked_keys: list[str] = []
    for raw in merged_items:
        item = dict(raw)
        items_by_rule.setdefault(_rule_id(item), []).append(item)
    for raw in merged_failures:
        failure = dict(raw)
        if is_material_capture_failure_row(failure):
            case_key = case_key_from_mapping(failure)
            if case_key:
                material_blocked_keys.append(case_key)
            continue
        failures_by_rule.setdefault(_rule_id(failure), []).append(failure)

    rebuilt: list[dict[str, Any]] = []
    for rule_id in ordered_rule_ids:
        template = templates[rule_id]
        items = items_by_rule.get(rule_id, [])
        failures = failures_by_rule.get(rule_id, [])
        ledger = reconcile_rule_counts(
            rule_items=items,
            rule_failures=failures,
            total_records=total_records,
            full_item_mode=True,
            material_blocked_record_keys=material_blocked_keys,
        )
        rebuilt.append(
            {
                **template,
                "rule_code": str(template.get("rule_code") or rule_id).strip().upper(),
                "status": "failed" if failures else "completed",
                "items": items,
                "failed_records": failures,
                "total_records": ledger.total_records,
                "success_count": ledger.success_count,
                "failed_count": ledger.failed_count,
                "material_blocked_records": ledger.material_blocked_records,
                "issue_records": ledger.issue_records,
                "uncertain_records": ledger.uncertain_records,
                "data_quality_gap_records": ledger.data_quality_gap_records,
                "rejected_by_system_records": ledger.rejected_by_system_records,
                "not_applicable_records": ledger.not_applicable_records,
                "compliant_records": ledger.compliant_records,
            }
        )
    return rebuilt
