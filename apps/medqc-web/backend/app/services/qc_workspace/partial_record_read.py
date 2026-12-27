"""只读展示同次失败任务已保存的规范结果，不升级为完整正式交付。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
from typing import Any

from ..case_identity import CaseRef
from ..luxian_0609.phase_scope import (
    frozen_luxian_0609_delivery_scope,
    get_luxian_0609_acceptance_only_rule_ids,
)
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


def saved_record_formal_rule_scope(filters: Mapping[str, Any], ref: CaseRef) -> list[str]:
    """解析单病例冻结的正式实评规则清单（不含暂停占位、仅门控及仅验收规则）。

    与 :func:`saved_record_rule_scope`（完整冻结交付清单，含暂停占位）严格分离：
    - 保留历史任务的冻结边界（如旧任务 59 启用 + 24 暂停 -> 返回 59 条）；
    - 默认交付 83 条（55 启用 + 28 暂停）-> 返回 55 条；
    - 仅验收规则（如 04-01-02/04-03-01）绝不进入正式实评清单。
    """
    delivery_scope = saved_record_rule_scope(filters, ref)
    excluded: set[str] = set(get_luxian_0609_acceptance_only_rule_ids())
    for excl_key in (
        "paused_customer_rule_ids",
        "gate_only_customer_rule_ids",
        "acceptance_only_rule_ids",
    ):
        raw_values = filters.get(excl_key)
        if raw_values is None:
            continue
        if not isinstance(raw_values, (list, tuple)) or any(
            not isinstance(item, str) for item in raw_values
        ):
            raise ValueError("saved_record_scope_invalid")
        excluded.update(item.strip().upper() for item in raw_values if item.strip())

    raw_formal = filters.get("formal_evaluation_rule_ids")
    if isinstance(raw_formal, (list, tuple)) and raw_formal and all(
        isinstance(item, str) and item.strip() for item in raw_formal
    ):
        formal_set = {item.strip().upper() for item in raw_formal}
        return [
            rid
            for rid in delivery_scope
            if rid in formal_set and rid not in excluded
        ]
    return [rid for rid in delivery_scope if rid not in excluded]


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
    retry_degraded: bool = False

    @classmethod
    def from_payload(
        cls,
        *,
        summary: Any,
        items: Any,
        failures: Any, verified_retry: bool = False,
    ) -> SavedPartialRecordBatch:
        if not (isinstance(summary, Mapping) and isinstance(items, list) and isinstance(failures, list)):
            raise ValueError("saved_partial_result_invalid")
        retry_degraded = bool(summary.get("retry_result_error"))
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
                if retry_degraded:
                    exact_identities = False
                    continue
                raise ValueError("saved_partial_failure_invalid")
            failures_by_ref.setdefault(ref, []).append(failure)
            exact_identities = exact_identities and has_exact_case_identity(failure)
        return cls(
            isinstance(summary.get("rule_results"), list),
            items_by_ref,
            failures_by_ref,
            exact_identities,
            bool(summary.get("stale_attempt")),
            verified_retry or isinstance(summary.get("unprocessed_record_retry"), Mapping),
            _is_material_failure_terminated(summary, failures),
            retry_degraded,
        )

    @classmethod
    def from_job(cls, job):
        # 历史补跑可能没有根信封。只允许本次解析过完整派生链的结果使用此回退。
        return cls.from_payload(
            summary=job.get("summary"), items=job.get("items"), failures=job.get("failed_records"),
            verified_retry=bool(job.get("_verified_retry_ids")),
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
            retry_degraded=self.retry_degraded,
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
    return SavedPartialRecordBatch.from_payload(summary=summary, items=items, failures=failures).read(
        ref=ref, expected_rules=expected_rules, projection_key=projection_key, projector=projector,
    )


def _project_saved_partial_record(
    *, items: list[dict[str, Any]], failures: list[Mapping[str, Any]], ref: CaseRef,
    expected_rules: list[str], projection_key: str,
    projector: Callable[[dict[str, Any]], dict[str, Any]],
    allow_complete_stale_record: bool = False,
    retry_degraded: bool = False,
) -> dict[str, Any]:
    from .case_ledger import canonical_envelope_items_are_consistent, rule_id_from_mapping

    degraded_missing_rules: list[str] = []
    try:
        reconciled = reconcile_case_scope(
            items=items,
            failures=failures,
            ref=ref,
            expected_rules=expected_rules,
            allow_complete_without_failures=allow_complete_stale_record,
            preparation_identities_valid=False,
        )
        failed_rules = list(reconciled.failed_rule_ids)
        execution_status = (
            "completed" if reconciled.status == "complete" else reconciled.status
        )
    except ValueError as exc:
        if not (retry_degraded and items and str(exc) == "saved_partial_scope_invalid"):
            raise
        # 历史补跑链失信降级且原失败清单被清空或残缺时：仍严格逐条校验原尝试已保存的合法条目，
        # 并以应交付规则差集明确标记为未完成（partial_failed），绝不升级为完整交付。
        expected_set = set(expected_rules)
        delivered_rules: list[str] = []
        for item in items:
            if not isinstance(item, Mapping) or CaseRef.from_mapping(item) != ref:
                raise ValueError("saved_partial_result_invalid") from None
            rule_id = rule_id_from_mapping(item)
            if not rule_id or rule_id not in expected_set:
                raise ValueError("saved_partial_result_invalid") from None
            delivered_rules.append(rule_id)
        if not canonical_envelope_items_are_consistent(list(items)):
            raise ValueError("saved_partial_result_invalid") from None
        delivered_set = set(delivered_rules)
        degraded_missing_rules = [r for r in expected_rules if r not in delivered_set]
        if not degraded_missing_rules:
            raise ValueError("saved_partial_scope_invalid") from None
        failed_rules = list(degraded_missing_rules)
        execution_status = "partial_failed"
    # 失败详情只暴露规则身份与经白名单校验的交付合同/模型故障诊断，不输出原始异常、原文或患者坐标。
    from .execution_failure import (
        _safe_preserved_delivery_contract_diagnostics,
        _safe_preserved_model_failure_diagnostics,
    )

    failure_by_rule: dict[str, Mapping[str, Any]] = {}
    for failure in failures:
        if not isinstance(failure, Mapping):
            continue
        rid = rule_id_from_mapping(failure)
        if rid and rid not in failure_by_rule:
            failure_by_rule[rid] = failure
    safe_failures: list[dict[str, Any]] = []
    for rule_id in failed_rules:
        entry: dict[str, Any] = {"rule_id": rule_id}
        raw_failure = failure_by_rule.get(rule_id)
        if raw_failure is not None:
            failure_status = str(
                raw_failure.get("failure_status") or raw_failure.get("status") or "technical_error"
            )
            failure_reason = str(raw_failure.get("reason_code") or "")
            preserved_diag = _safe_preserved_delivery_contract_diagnostics(
                failure_status=failure_status,
                reason_code=failure_reason,
                item=raw_failure,
            )
            preserved_model_diag = _safe_preserved_model_failure_diagnostics(
                failure_status=failure_status,
                item=raw_failure,
                expected_rule_id=rule_id,
            )
            if preserved_diag or preserved_model_diag:
                if failure_reason.strip():
                    entry["reason_code"] = failure_reason.strip().lower()
                entry.update(preserved_diag)
                entry.update(preserved_model_diag)
        safe_failures.append(entry)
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
        "execution_status": execution_status,
        "failed_rule_ids": failed_rules, "failed_rule_count": len(failed_rules),
        "failed_rules": safe_failures, "completed_rule_count": len(items),
    }
