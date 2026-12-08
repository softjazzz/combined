"""中断任务的未处理病例补跑范围与结果合并合同。

当批量任务在运行中途崩溃或续约过期、已有部分病例保存进度但剩余病例尚未处理时，
本模块仅针对未处理病例（以及混合场景下部分失败病例的可自动重试失败规则）构建增量补跑范围，
严格复用原任务冻结材料快照（``material_job_id``），绝不重跑已完整保存病例或已成功的规则项，
同时完整保留部分失败病例原有的有效结果与不可重试失败记录。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..case_identity import CaseRef
from ..qc_execution_errors import task_error_blocks_automatic_retry
from .failed_rule_retry import (
    _FAILED_RULE_AUTO_RETRY_PHASES,
    _automatic_retryable_failure,
)
from .partial_record_delivery import select_complete_record_items


_LUXIAN_0609_RULE_SET_KEY = "luxian_0609_qc_v1"
UNPROCESSED_RECORD_RETRY_FILTER_KEY = "unprocessed_record_retry"
UNPROCESSED_RECORD_RETRY_SCHEMA_VERSION = "unprocessed-record-retry-v1"
UNPROCESSED_RECORD_AUTO_RETRY_MAX_ATTEMPTS = 3
_NON_DELIVERED_STATUSES = frozenset({"", "technical_error", "uncertain"})


def _normalize_case_refs(raw_refs: Any) -> list[CaseRef]:
    if not isinstance(raw_refs, list) or not raw_refs:
        return []
    refs: list[CaseRef] = []
    seen: set[CaseRef] = set()
    for item in raw_refs:
        if not isinstance(item, Mapping):
            return []
        ref = CaseRef.from_mapping(item)
        if not all(ref):
            return []
        if ref not in seen:
            seen.add(ref)
            refs.append(ref)
    return refs


def _rule_id(value: Mapping[str, Any]) -> str:
    return str(value.get("rule_id") or value.get("rule_code") or "").strip().upper()


def _result_key(value: Mapping[str, Any]) -> tuple[str, str, str, str]:
    ref = CaseRef.from_mapping(value)
    return (*ref, _rule_id(value))


def _previous_unprocessed_scope(filters: Mapping[str, Any]) -> Mapping[str, Any] | None:
    raw = filters.get(UNPROCESSED_RECORD_RETRY_FILTER_KEY)
    if (
        isinstance(raw, Mapping)
        and raw.get("schema_version") == UNPROCESSED_RECORD_RETRY_SCHEMA_VERSION
    ):
        return raw
    return None


def _is_retryable_rule_failure(
    failure: Mapping[str, Any], *, expected_rule_set: set[str]
) -> bool:
    rule_id = _rule_id(failure)
    if not rule_id or rule_id not in expected_rule_set:
        return False
    phase = str(failure.get("error_phase") or "").strip().lower()
    if phase not in _FAILED_RULE_AUTO_RETRY_PHASES:
        return False
    return _automatic_retryable_failure(failure)


def _normalize_record_rule_map(
    raw_map: Mapping[str, Any] | None,
) -> dict[str, list[str]]:
    if not isinstance(raw_map, Mapping):
        return {}
    normalized: dict[str, list[str]] = {}
    for raw_key, raw_rules in raw_map.items():
        key = str(raw_key or "").strip()
        if not key or not isinstance(raw_rules, Sequence) or isinstance(raw_rules, (str, bytes)):
            continue
        rules = list(
            dict.fromkeys(
                str(rule or "").strip().upper()
                for rule in raw_rules
                if str(rule or "").strip()
            )
        )
        if rules:
            normalized[key] = rules
    return normalized


def _extract_unprocessed_partition(
    job: Mapping[str, Any],
    *,
    include_retryable_failures: bool = True,
) -> (
    tuple[
        list[CaseRef],
        list[CaseRef],
        list[CaseRef],
        list[CaseRef],
        dict[str, list[str]],
        list[str],
        str,
    ]
    | None
):
    """严格拆分原任务冻结病例为：已完整保存、已有失败记录、未处理三类，并给出可重试规则映射与保存源。"""

    if str(job.get("status") or "").strip().lower() != "failed":
        return None
    if str(job.get("job_kind") or "leaf").strip().lower() == "parent":
        return None
    summary = job.get("summary") if isinstance(job.get("summary"), Mapping) else {}
    if task_error_blocks_automatic_retry(summary):
        return None

    filters = job.get("filters") if isinstance(job.get("filters"), Mapping) else {}
    if filters.get("rule_set_key") != _LUXIAN_0609_RULE_SET_KEY:
        return None

    from ..luxian_0609.phase_scope import frozen_luxian_0609_delivery_scope

    try:
        expected_rule_ids = frozen_luxian_0609_delivery_scope(filters)
    except ValueError:
        return None
    if not expected_rule_ids:
        return None
    expected_rule_set = set(expected_rule_ids)

    prev_scope = _previous_unprocessed_scope(filters)
    if prev_scope is not None:
        original_refs = _normalize_case_refs(prev_scope.get("original_record_refs"))
        current_refs = _normalize_case_refs(filters.get("record_refs"))
        if not original_refs or not current_refs or not set(current_refs).issubset(set(original_refs)):
            return None
    else:
        original_refs = _normalize_case_refs(filters.get("record_refs"))
        if not original_refs:
            return None

    items = list(job.get("items") or [])
    failures = list(job.get("failed_records") or [])

    # 链式补跑尚未写出任何进度即再次中断时，直接沿用上一轮已验证的保留边界与保存源。
    if prev_scope is not None and not items and not failures:
        prev_source_job_id = str(prev_scope.get("source_job_id") or "").strip()
        prev_preserved = _normalize_case_refs(prev_scope.get("preserved_record_refs") or [])
        prev_failed = _normalize_case_refs(prev_scope.get("failed_record_refs") or [])
        prev_unprocessed = _normalize_case_refs(
            prev_scope.get("unprocessed_record_refs") or prev_scope.get("record_refs")
        )
        prev_rule_map = _normalize_record_rule_map(prev_scope.get("record_rule_map"))
        retryable_partial_map = {
            ref.as_key(): prev_rule_map[ref.as_key()]
            for ref in prev_failed
            if ref.as_key() in prev_rule_map
        }
        if (
            prev_source_job_id
            and (prev_preserved or prev_failed)
            and prev_unprocessed
            and not (set(prev_preserved) & set(prev_unprocessed))
            and not (set(prev_preserved) & set(prev_failed))
            and not (set(prev_failed) & set(prev_unprocessed))
            and set(prev_preserved).issubset(set(original_refs))
            and set(prev_failed).issubset(set(original_refs))
            and set(prev_unprocessed).issubset(set(original_refs))
        ):
            return (
                original_refs,
                prev_preserved,
                prev_failed,
                prev_unprocessed,
                retryable_partial_map,
                expected_rule_ids,
                prev_source_job_id,
            )
        return None

    # 任一失败项缺少完整病例三坐标时，无法证明未处理边界，必须失败关闭。
    failed_ref_set: set[CaseRef] = set()
    failed_refs_ordered: list[CaseRef] = []
    retryable_rules_by_ref: dict[str, list[str]] = {}
    for failure in failures:
        if not isinstance(failure, Mapping):
            return None
        ref = CaseRef.from_mapping(failure)
        if not all(ref):
            return None
        if ref not in failed_ref_set:
            failed_ref_set.add(ref)
            failed_refs_ordered.append(ref)
        if include_retryable_failures and _is_retryable_rule_failure(
            failure, expected_rule_set=expected_rule_set
        ):
            rule_id = _rule_id(failure)
            bucket = retryable_rules_by_ref.setdefault(ref.as_key(), [])
            if rule_id not in bucket:
                bucket.append(rule_id)

    _, complete_refs_raw = select_complete_record_items(
        items=items,
        failures=failures,
        expected_rule_ids=expected_rule_ids,
    )
    original_set = set(original_refs)
    complete_set = {ref for ref in complete_refs_raw if ref in original_set}
    complete_refs_ordered = [ref for ref in original_refs if ref in complete_set]
    unprocessed_refs = [
        ref
        for ref in original_refs
        if ref not in complete_set and ref not in failed_ref_set
    ]
    if (not complete_refs_ordered and not failed_refs_ordered) or not unprocessed_refs:
        return None

    # 保持原规则顺序。
    ordered_retryable_rules: dict[str, list[str]] = {}
    for key, rules in retryable_rules_by_ref.items():
        rule_set = set(rules)
        ordered = [r for r in expected_rule_ids if r in rule_set]
        if ordered:
            ordered_retryable_rules[key] = ordered

    return (
        original_refs,
        complete_refs_ordered,
        failed_refs_ordered,
        unprocessed_refs,
        ordered_retryable_rules,
        expected_rule_ids,
        str(job.get("id") or ""),
    )


def _resolve_attempt_and_budget(
    job: Mapping[str, Any], *, max_attempts: int | None = None
) -> tuple[int, int]:
    filters = job.get("filters") if isinstance(job.get("filters"), Mapping) else {}
    prev_scope = _previous_unprocessed_scope(filters)
    previous_attempt = (
        max(0, int(prev_scope.get("attempt") or 0))
        if prev_scope is not None
        else 0
    )
    if max_attempts is not None:
        budget = int(max_attempts)
    elif prev_scope is not None and prev_scope.get("max_attempts") is not None:
        budget = int(prev_scope.get("max_attempts") or 0)
    else:
        raw_budget = filters.get("unprocessed_retry_budget")
        budget = (
            int(raw_budget)
            if isinstance(raw_budget, int) and not isinstance(raw_budget, bool)
            else UNPROCESSED_RECORD_AUTO_RETRY_MAX_ATTEMPTS
        )
    return previous_attempt, budget


def is_unprocessed_record_retry_budget_exhausted(
    job: Mapping[str, Any], *, max_attempts: int | None = None
) -> bool:
    """存在可证明的未处理病例，但续跑次数已达到失败预算上限。"""

    partition = _extract_unprocessed_partition(job)
    if partition is None:
        return False
    previous_attempt, budget = _resolve_attempt_and_budget(job, max_attempts=max_attempts)
    return budget <= 0 or previous_attempt >= budget


def build_unprocessed_record_retry_scope(
    job: Mapping[str, Any],
    *,
    max_attempts: int | None = None,
    include_retryable_failures: bool = True,
) -> dict[str, Any] | None:
    """为中断失败的叶子任务构建未处理病例补跑范围。"""

    partition = _extract_unprocessed_partition(
        job, include_retryable_failures=include_retryable_failures
    )
    if partition is None:
        return None
    (
        original_refs,
        complete_refs,
        failed_refs,
        unprocessed_refs,
        retryable_partial_map,
        expected_rule_ids,
        preserved_source_job_id,
    ) = partition
    previous_attempt, budget = _resolve_attempt_and_budget(job, max_attempts=max_attempts)
    if budget <= 0 or previous_attempt >= budget:
        return None

    retryable_partial_refs = [
        ref for ref in failed_refs if ref.as_key() in retryable_partial_map
    ]
    unprocessed_set = set(unprocessed_refs)
    retryable_partial_set = set(retryable_partial_refs)
    execution_refs = [
        ref
        for ref in original_refs
        if ref in unprocessed_set or ref in retryable_partial_set
    ]

    record_rule_map: dict[str, list[str]] = {}
    if retryable_partial_refs:
        for ref in execution_refs:
            key = ref.as_key()
            if ref in retryable_partial_set:
                record_rule_map[key] = list(retryable_partial_map[key])
            else:
                record_rule_map[key] = list(expected_rule_ids)

    filters = job.get("filters") if isinstance(job.get("filters"), Mapping) else {}
    prev_scope = _previous_unprocessed_scope(filters)
    prior_capture_job_ids: list[str] = []
    if prev_scope is not None:
        for candidate_id in list(prev_scope.get("material_capture_job_ids") or []):
            text_id = str(candidate_id or "").strip()
            if text_id and text_id not in prior_capture_job_ids:
                prior_capture_job_ids.append(text_id)
        prev_job_id = str(job.get("id") or "").strip()
        if prev_job_id and prev_job_id not in prior_capture_job_ids:
            prior_capture_job_ids.append(prev_job_id)

    scope: dict[str, Any] = {
        "schema_version": UNPROCESSED_RECORD_RETRY_SCHEMA_VERSION,
        "attempt": previous_attempt + 1,
        "max_attempts": budget,
        "source_job_id": preserved_source_job_id,
        "preserved_record_refs": [ref.as_dict() for ref in complete_refs],
        "failed_record_refs": [ref.as_dict() for ref in failed_refs],
        "unprocessed_record_refs": [ref.as_dict() for ref in unprocessed_refs],
        "record_refs": [ref.as_dict() for ref in execution_refs],
        "original_record_refs": [ref.as_dict() for ref in original_refs],
        "preserved_count": len(complete_refs),
        "remaining_count": len(unprocessed_refs),
        "retryable_partial_count": len(retryable_partial_refs),
    }
    if prior_capture_job_ids:
        scope["material_capture_job_ids"] = prior_capture_job_ids
    if record_rule_map:
        scope["record_rule_map"] = record_rule_map
    return scope


def extract_preserved_unprocessed_retry_results(
    *,
    source_job: Mapping[str, Any],
    retry_scope: Mapping[str, Any],
    expected_rule_ids: Sequence[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """从源尝试中提取已完整保存病例与部分失败病例的有效结果及保留失败项，过滤半截中间结果。"""

    if retry_scope.get("schema_version") != UNPROCESSED_RECORD_RETRY_SCHEMA_VERSION:
        raise ValueError("unprocessed_record_retry_scope_invalid")
    preserved_refs = _normalize_case_refs(retry_scope.get("preserved_record_refs") or [])
    failed_refs = _normalize_case_refs(retry_scope.get("failed_record_refs") or [])
    if not preserved_refs and not failed_refs:
        raise ValueError("unprocessed_record_retry_preserved_refs_missing")
    preserved_set = set(preserved_refs)
    failed_set = set(failed_refs)
    if preserved_set & failed_set:
        raise ValueError("unprocessed_record_retry_scope_invalid")

    expected_rule_set = {
        str(rule_id or "").strip().upper()
        for rule_id in expected_rule_ids
        if str(rule_id or "").strip()
    }
    record_rule_map = _normalize_record_rule_map(retry_scope.get("record_rule_map"))
    retrying_pairs: set[tuple[str, str, str, str]] = set()
    for ref in failed_refs:
        for rule_id in record_rule_map.get(ref.as_key(), ()):
            retrying_pairs.add((*ref, rule_id))

    source_items = list(source_job.get("items") or [])
    source_failures = list(source_job.get("failed_records") or [])
    complete_items, complete_refs = select_complete_record_items(
        items=source_items,
        failures=source_failures,
        expected_rule_ids=expected_rule_ids,
    )
    if preserved_set and not preserved_set.issubset(set(complete_refs)):
        raise ValueError("unprocessed_record_retry_preserved_results_incomplete")

    preserved_items: list[dict[str, Any]] = [
        dict(item)
        for item in complete_items
        if CaseRef.from_mapping(item) in preserved_set
    ]

    all_failed_pairs: set[tuple[str, str, str, str]] = set()
    preserved_failures: list[dict[str, Any]] = []
    for failure in source_failures:
        if not isinstance(failure, Mapping):
            continue
        ref = CaseRef.from_mapping(failure)
        if ref not in failed_set:
            continue
        rule_id = _rule_id(failure)
        pair = (*ref, rule_id)
        if rule_id:
            all_failed_pairs.add(pair)
        if rule_id and pair in retrying_pairs:
            # 属于本轮可自动重试的失败规则，将在本轮重新执行，不再作为旧失败保留。
            continue
        preserved_failures.append(dict(failure))

    seen_partial_keys: set[tuple[str, str, str, str]] = set()
    for raw_item in source_items:
        if not isinstance(raw_item, Mapping):
            continue
        ref = CaseRef.from_mapping(raw_item)
        if ref not in failed_set:
            continue
        rule_id = _rule_id(raw_item)
        status = str(raw_item.get("status") or "").strip().lower()
        if not rule_id or rule_id not in expected_rule_set or status in _NON_DELIVERED_STATUSES:
            continue
        pair = (*ref, rule_id)
        if pair in all_failed_pairs or pair in retrying_pairs:
            continue
        if pair in seen_partial_keys:
            raise ValueError("unprocessed_record_retry_duplicate_item")
        seen_partial_keys.add(pair)
        preserved_items.append(dict(raw_item))

    return preserved_items, preserved_failures


def merge_unprocessed_record_retry_results(
    *,
    preserved_items: Sequence[Mapping[str, Any]],
    preserved_failures: Sequence[Mapping[str, Any]],
    retry_items: Sequence[Mapping[str, Any]],
    retry_failures: Sequence[Mapping[str, Any]],
    preserved_record_refs: Sequence[Mapping[str, Any]],
    remaining_record_refs: Sequence[Mapping[str, Any]],
    failed_record_refs: Sequence[Mapping[str, Any]] = (),
    record_rule_map: Mapping[str, Sequence[str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把原已保存的有效结果与本轮补跑结果严格合并，禁止改写原已成功项或引入越界项。"""

    preserved_set = set(_normalize_case_refs(list(preserved_record_refs)))
    failed_set = set(_normalize_case_refs(list(failed_record_refs))) if failed_record_refs else set()
    remaining_set = set(_normalize_case_refs(list(remaining_record_refs)))
    if (
        (not preserved_set and not failed_set)
        or not remaining_set
        or (preserved_set & remaining_set)
        or (preserved_set & failed_set)
    ):
        raise ValueError("unprocessed_record_retry_scope_invalid")

    normalized_rule_map = _normalize_record_rule_map(record_rule_map)
    partial_retry_refs = failed_set & remaining_set
    for ref in partial_retry_refs:
        if not normalized_rule_map.get(ref.as_key()):
            raise ValueError("unprocessed_record_retry_scope_invalid")

    preserved_allowed_refs = preserved_set | failed_set

    merged_items: list[dict[str, Any]] = []
    seen_item_keys: set[tuple[str, str, str, str]] = set()
    for raw in preserved_items:
        item = dict(raw)
        ref = CaseRef.from_mapping(item)
        key = _result_key(item)
        if ref not in preserved_allowed_refs or not all(key):
            raise ValueError("unprocessed_record_retry_preserved_item_invalid")
        if ref in partial_retry_refs and key[3] in set(normalized_rule_map.get(ref.as_key(), ())):
            raise ValueError("unprocessed_record_retry_preserved_item_invalid")
        if key in seen_item_keys:
            raise ValueError("unprocessed_record_retry_duplicate_item")
        seen_item_keys.add(key)
        merged_items.append(item)

    for raw in retry_items:
        item = dict(raw)
        ref = CaseRef.from_mapping(item)
        key = _result_key(item)
        if ref not in remaining_set or not all(key):
            raise ValueError("unprocessed_record_retry_out_of_scope_item")
        if ref in partial_retry_refs and key[3] not in set(normalized_rule_map.get(ref.as_key(), ())):
            raise ValueError("unprocessed_record_retry_out_of_scope_item")
        if key in seen_item_keys:
            raise ValueError("unprocessed_record_retry_duplicate_item")
        seen_item_keys.add(key)
        merged_items.append(item)

    merged_failures: list[dict[str, Any]] = []
    for raw in preserved_failures:
        failure = dict(raw)
        ref = CaseRef.from_mapping(failure)
        if failed_set and ref not in failed_set:
            raise ValueError("unprocessed_record_retry_preserved_failure_invalid")
        rule_id = _rule_id(failure)
        if rule_id and (*ref, rule_id) in seen_item_keys:
            raise ValueError("unprocessed_record_retry_item_failure_conflict")
        merged_failures.append(failure)

    for raw in retry_failures:
        failure = dict(raw)
        ref = CaseRef.from_mapping(failure)
        if ref not in remaining_set:
            raise ValueError("unprocessed_record_retry_out_of_scope_failure")
        rule_id = _rule_id(failure)
        if ref in partial_retry_refs and rule_id and rule_id not in set(
            normalized_rule_map.get(ref.as_key(), ())
        ):
            raise ValueError("unprocessed_record_retry_out_of_scope_failure")
        if rule_id and (*ref, rule_id) in seen_item_keys:
            raise ValueError("unprocessed_record_retry_item_failure_conflict")
        merged_failures.append(failure)

    return merged_items, merged_failures


__all__ = [
    "UNPROCESSED_RECORD_AUTO_RETRY_MAX_ATTEMPTS",
    "UNPROCESSED_RECORD_RETRY_FILTER_KEY",
    "UNPROCESSED_RECORD_RETRY_SCHEMA_VERSION",
    "build_unprocessed_record_retry_scope",
    "extract_preserved_unprocessed_retry_results",
    "is_unprocessed_record_retry_budget_exhausted",
    "merge_unprocessed_record_retry_results",
]
