"""只读展示同次失败任务已保存的规范结果，不升级为完整正式交付。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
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


def saved_record_rule_scope(
    filters: Mapping[str, Any],
    ref: CaseRef,
    *,
    allow_lineage_original: bool = False,
) -> list[str]:
    from .effective_result_ledger import effective_record_rule_scope

    effective_scope = effective_record_rule_scope(
        filters,
        ref,
        allow_lineage_original=allow_lineage_original,
    )
    if effective_scope is not None:
        return effective_scope
    scope = frozen_luxian_0609_delivery_scope(filters)
    mapping = filters.get("record_rule_map")
    if not isinstance(mapping, Mapping) or not mapping:
        return scope
    values = mapping.get(ref.as_key(), mapping.get(ref.visit_id))
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError("saved_record_scope_invalid")
    extra_scope_ids: list[str] = []
    for extra_key in ("paused_customer_rule_ids", "gate_only_customer_rule_ids"):
        extra_values = filters.get(extra_key)
        if extra_values is None:
            continue
        if not isinstance(extra_values, (list, tuple)) or any(
            not isinstance(item, str) for item in extra_values
        ):
            raise ValueError("saved_record_scope_invalid")
        extra_scope_ids.extend(item.strip().upper() for item in extra_values if item.strip())
    scoped = list(dict.fromkeys([
        *(value.strip().upper() for value in values),
        *extra_scope_ids,
    ]))
    if not scoped or not set(scoped) <= set(scope):
        raise ValueError("saved_record_scope_invalid")
    return scoped


@dataclass(frozen=True)
class FrozenBatchRuleScopes:
    """按原任务冻结范围解析出的整批与逐病例应交付规则清单。"""

    default_rules: tuple[str, ...]
    expected_rules_by_case: dict[str, tuple[str, ...]]
    strict_per_case: bool


def resolve_frozen_batch_rule_scopes(
    filters: Mapping[str, Any],
    *,
    verified_refs: Sequence[CaseRef],
    case_keys_by_ref: Mapping[CaseRef, Sequence[str]] | None = None,
) -> FrozenBatchRuleScopes:
    """复用单病例冻结范围解析（saved_record_rule_scope），按原任务已核验病例解析逐例应交付规则。

    - 无 ``record_rule_map`` 时：返回整批冻结规则，``strict_per_case=False``。
    - 存在 ``record_rule_map`` 时：仅对 ``verified_refs`` 中的原任务已核验病例调用
      ``saved_record_rule_scope``（兼容旧任务 ``visit_id`` 键且不外溢到未核验病例），
      并将 ``strict_per_case=True`` 交给 ``reconcile_batch_accounting``，确保未核验或
      映射无效的病例不会误计为完整。
    """

    effective_scope = filters.get("effective_result_rule_scope")
    if isinstance(effective_scope, Mapping) and effective_scope.get("rule_ids"):
        default_scope = tuple(
            str(item or "").strip().upper()
            for item in effective_scope.get("rule_ids") or ()
            if str(item or "").strip()
        )
        mapping = effective_scope.get("record_rule_map")
    else:
        default_scope = tuple(frozen_luxian_0609_delivery_scope(filters))
        mapping = filters.get("record_rule_map")
    if not isinstance(mapping, Mapping) or not mapping:
        return FrozenBatchRuleScopes(
            default_rules=default_scope,
            expected_rules_by_case={},
            strict_per_case=False,
        )

    per_case: dict[str, tuple[str, ...]] = {}
    for ref in verified_refs:
        if not all(ref):
            continue
        try:
            scoped: tuple[str, ...] = tuple(saved_record_rule_scope(filters, ref))
        except ValueError:
            scoped = ()
        if case_keys_by_ref is not None:
            for key in case_keys_by_ref.get(ref, ()):
                cleaned_key = str(key or "").strip()
                if cleaned_key:
                    per_case[cleaned_key] = scoped
        else:
            per_case[ref.as_key()] = scoped

    return FrozenBatchRuleScopes(
        default_rules=default_scope,
        expected_rules_by_case=per_case,
        strict_per_case=True,
    )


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
    def from_payload(
        cls,
        *,
        summary: Any,
        items: Any,
        failures: Any,
    ) -> SavedPartialRecordBatch:
        if not (isinstance(summary, Mapping) and isinstance(items, list) and isinstance(failures, list)):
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

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> SavedPartialRecordBatch:
        try:
            summary = json.loads(row["summary_json"])
            items = json.loads(row["items_json"])
            raw_failures = row.get("failed_records_json")
            failures = json.loads(raw_failures) if raw_failures is not None else []
        except (TypeError, ValueError):
            raise ValueError("saved_partial_result_invalid") from None
        return cls.from_payload(summary=summary, items=items, failures=failures)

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
