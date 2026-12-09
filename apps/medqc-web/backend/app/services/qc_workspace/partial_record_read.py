"""只读展示同次失败任务已保存的规范结果，不升级为完整正式交付。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from typing import Any

from ..case_identity import CaseRef
from ..luxian_0609.phase_scope import frozen_luxian_0609_delivery_scope
from .canonical_result_store import (
    keyed_ref, validated_customer_explanation,
)
from .case_ledger import (
    MATERIAL_PREPARATION_FAILURE_CODES,
    MATERIAL_PREPARATION_FAILURE_STAGES,
    has_exact_case_identity,
    is_valid_material_preparation_failure_row,
    reconcile_case_scope,
    record_material_preparation_failure,
)


def saved_record_rule_scope(filters: Mapping[str, Any], ref: CaseRef) -> list[str]:
    scope = frozen_luxian_0609_delivery_scope(filters)
    mapping = filters.get("record_rule_map")
    if not isinstance(mapping, Mapping) or not mapping:
        return scope
    values = mapping.get(ref.as_key(), mapping.get(ref.visit_id))
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError("saved_record_scope_invalid")
    scoped = list(dict.fromkeys([
        *(value.strip().upper() for value in values),
        *filters.get("paused_customer_rule_ids", []),
        *filters.get("gate_only_customer_rule_ids", []),
    ]))
    if not scoped or not set(scoped) <= set(scope):
        raise ValueError("saved_record_scope_invalid")
    return scoped


def _is_material_failure_terminated(summary: Any, failures: list[Any]) -> bool:
    """仅认 Worker 因同批病例取材失败而终结的失败任务，不放行任意缺摘要任务。"""
    if not isinstance(summary, Mapping):
        return False
    material_failure = summary.get("material_failure")
    if not isinstance(material_failure, Mapping):
        return False
    code = material_failure.get("code")
    if not isinstance(code, str) or code not in MATERIAL_PREPARATION_FAILURE_CODES:
        return False
    return any(is_valid_material_preparation_failure_row(entry) for entry in failures)


@dataclass
class SavedPartialRecordBatch:
    """一次摘要请求内按任务解析并索引，按原始病例三键读回。"""

    has_rule_results: bool
    items: dict[CaseRef, list[dict[str, Any]]]
    failures: dict[CaseRef, list[Mapping[str, Any]]]
    preparation_identities_valid: bool
    stale_interrupted: bool = False
    preserved_complete_allowed: bool = False
    material_failure_terminated: bool = False

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> SavedPartialRecordBatch:
        try:
            summary = json.loads(row["summary_json"])
            items = json.loads(row["items_json"])
            raw_failures = row.get("failed_records_json")
            failures = json.loads(raw_failures) if raw_failures is not None else []
        except (TypeError, ValueError):
            raise ValueError("saved_partial_result_invalid") from None
        if not (isinstance(summary, dict) and isinstance(items, list) and isinstance(failures, list)):
            raise ValueError("saved_partial_result_invalid")
        items_by_ref: dict[CaseRef, list[dict[str, Any]]] = {}
        failures_by_ref: dict[CaseRef, list[Mapping[str, Any]]] = {}
        exact_identities = True
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("saved_partial_result_invalid")
            items_by_ref.setdefault(CaseRef.from_mapping(item), []).append(item)
            exact_identities = exact_identities and has_exact_case_identity(item)
        for failure in failures:
            if not isinstance(failure, Mapping) or not all(ref := CaseRef.from_mapping(failure)):
                raise ValueError("saved_partial_failure_invalid")
            failures_by_ref.setdefault(ref, []).append(failure)
            exact_identities = exact_identities and has_exact_case_identity(failure)
        return cls(
            isinstance(summary.get("rule_results"), list),
            items_by_ref,
            failures_by_ref,
            exact_identities,
            bool(summary.get("stale_attempt")),
            isinstance(summary.get("unprocessed_record_retry"), Mapping),
            _is_material_failure_terminated(summary, failures),
        )

    def read(
        self, *, ref: CaseRef, expected_rules: list[str], projection_key: str,
        projector: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        items = self.items.get(ref, [])
        failures = self.failures.get(ref, [])
        if self.preparation_identities_valid:
            preparation_failure = record_material_preparation_failure(items, failures, ref)
            if preparation_failure:
                return {**preparation_failure, "items": []}
        material_failure_recovery = bool(
            self.material_failure_terminated and self.preparation_identities_valid
        )
        allow_complete_preserved = bool(
            (self.stale_interrupted or self.preserved_complete_allowed or material_failure_recovery)
            and items
            and not failures
        )
        if (
            not self.has_rule_results
            and not (self.stale_interrupted and items and not failures)
            and not material_failure_recovery
        ):
            raise ValueError("saved_partial_result_invalid")
        return _project_saved_partial_record(
            items=items, failures=failures, ref=ref, expected_rules=expected_rules,
            projection_key=projection_key, projector=projector,
            allow_complete_stale_record=allow_complete_preserved,
        )


def read_saved_partial_record_row(
    row: Mapping[str, Any], *, ref: CaseRef, expected_rules: list[str],
    projection_key: str, projector: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """单例详情和批量摘要共用持久失败任务的读取边界。"""
    return SavedPartialRecordBatch.from_row(row).read(
        ref=ref, expected_rules=expected_rules,
        projection_key=projection_key, projector=projector,
    )


def read_saved_partial_record(
    *, summary: Mapping[str, Any], items: list[Any], failures: list[Any], ref: CaseRef,
    expected_rules: list[str], projection_key: str,
    projector: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """从顶层权威成功项校验同病例、同范围；不重判、不拼接其他轮次。"""
    stale_interrupted = isinstance(summary, Mapping) and bool(summary.get("stale_attempt"))
    if (
        not isinstance(summary, Mapping)
        or not isinstance(items, list)
        or not isinstance(failures, list)
    ):
        raise ValueError("saved_partial_result_invalid")
    rows: list[dict[str, Any]] = []
    exact_identities = True
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("saved_partial_result_invalid")
        exact_identities = exact_identities and has_exact_case_identity(item)
        if CaseRef.from_mapping(item) == ref:
            rows.append(item)
    matching_failures = []
    for failure in failures:
        if not isinstance(failure, Mapping) or not all(CaseRef.from_mapping(failure)):
            raise ValueError("saved_partial_failure_invalid")
        exact_identities = exact_identities and has_exact_case_identity(failure)
        if CaseRef.from_mapping(failure) == ref:
            matching_failures.append(failure)
    material_failure_recovery = bool(
        exact_identities and _is_material_failure_terminated(summary, failures)
    )
    allow_complete_stale = bool(stale_interrupted and rows and not matching_failures)
    allow_complete_preserved = bool(
        (
            stale_interrupted
            or isinstance(summary.get("unprocessed_record_retry"), Mapping)
            or material_failure_recovery
        )
        and rows
        and not matching_failures
    )
    if (
        not isinstance(summary.get("rule_results"), list)
        and not allow_complete_stale
        and not material_failure_recovery
    ):
        raise ValueError("saved_partial_result_invalid")
    return _project_saved_partial_record(
        items=rows, failures=matching_failures, ref=ref, expected_rules=expected_rules,
        projection_key=projection_key, projector=projector,
        allow_complete_stale_record=allow_complete_preserved,
    )


def _project_saved_partial_record(
    *, items: list[dict[str, Any]], failures: list[Mapping[str, Any]], ref: CaseRef,
    expected_rules: list[str], projection_key: str,
    projector: Callable[[dict[str, Any]], dict[str, Any]],
    allow_complete_stale_record: bool = False,
) -> dict[str, Any]:
    reconciled = reconcile_case_scope(
        items=items,
        failures=failures,
        ref=ref,
        expected_rules=expected_rules,
        allow_complete_without_failures=allow_complete_stale_record,
        preparation_identities_valid=False,
    )
    failed_rules = list(reconciled.failed_rule_ids)
    # 失败详情只暴露规则身份，不输出原始异常或患者坐标。
    safe_failures = [{"rule_id": rule_id} for rule_id in failed_rules]
    record_ref = keyed_ref("rec", ref.as_key(), hmac_key=projection_key)
    projected = []
    for item in items:
        try:
            validated_customer_explanation(item, rule_id=item["rule_id"], status=item["status"])
            public = projector(item)
        except (KeyError, ValueError):
            raise ValueError("saved_partial_result_invalid") from None
        public["record_ref"] = record_ref
        projected.append(public)
    return {
        "record_ref": record_ref, "items": projected,
        "execution_status": (
            "completed" if reconciled.status == "complete" else reconciled.status
        ),
        "failed_rule_ids": failed_rules, "failed_rule_count": len(failed_rules),
        "failed_rules": safe_failures, "completed_rule_count": len(items),
    }
