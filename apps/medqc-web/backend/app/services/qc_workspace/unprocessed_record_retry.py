"""中断任务的未处理病例补跑范围与结果合并合同。

当批量任务在运行中途崩溃或续约过期、已有部分病例完整落盘但剩余病例尚未处理时，
本模块仅针对“未处理病例”构建增量补跑范围，复用原任务冻结材料快照（``material_job_id``），
绝不重跑已完整保存的病例，也不带走已有失败记录（含不可重试失败）的病例。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..case_identity import CaseRef
from ..qc_execution_errors import task_error_blocks_automatic_retry
from .partial_record_delivery import select_complete_record_items


_LUXIAN_0609_RULE_SET_KEY = "luxian_0609_qc_v1"
UNPROCESSED_RECORD_RETRY_FILTER_KEY = "unprocessed_record_retry"
UNPROCESSED_RECORD_RETRY_SCHEMA_VERSION = "unprocessed-record-retry-v1"
UNPROCESSED_RECORD_AUTO_RETRY_MAX_ATTEMPTS = 3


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


def _extract_unprocessed_partition(
    job: Mapping[str, Any],
) -> tuple[list[CaseRef], list[CaseRef], list[CaseRef], list[CaseRef], list[str], str] | None:
    """严格拆分原任务冻结病例为：已完整保存、已有失败记录、未处理三类，并返回保存源任务 ID。"""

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
        prev_preserved = _normalize_case_refs(prev_scope.get("preserved_record_refs"))
        prev_failed = _normalize_case_refs(prev_scope.get("failed_record_refs") or [])
        prev_remaining = _normalize_case_refs(prev_scope.get("record_refs"))
        if (
            prev_source_job_id
            and prev_preserved
            and prev_remaining
            and not (set(prev_preserved) & set(prev_remaining))
            and set(prev_preserved).issubset(set(original_refs))
            and set(prev_failed).issubset(set(original_refs))
            and set(prev_remaining).issubset(set(original_refs))
        ):
            return (
                original_refs,
                prev_preserved,
                prev_failed,
                prev_remaining,
                expected_rule_ids,
                prev_source_job_id,
            )
        return None

    # 任一失败项缺少完整病例三坐标时，无法证明未处理边界，必须失败关闭。
    failed_ref_set: set[CaseRef] = set()
    failed_refs_ordered: list[CaseRef] = []
    for failure in failures:
        if not isinstance(failure, Mapping):
            return None
        ref = CaseRef.from_mapping(failure)
        if not all(ref):
            return None
        if ref not in failed_ref_set:
            failed_ref_set.add(ref)
            failed_refs_ordered.append(ref)

    _, complete_refs_raw = select_complete_record_items(
        items=items,
        failures=failures,
        expected_rule_ids=expected_rule_ids,
    )
    original_set = set(original_refs)
    complete_set = {ref for ref in complete_refs_raw if ref in original_set}
    complete_refs_ordered = [ref for ref in original_refs if ref in complete_set]
    remaining_refs = [
        ref
        for ref in original_refs
        if ref not in complete_set and ref not in failed_ref_set
    ]
    if not complete_refs_ordered or not remaining_refs:
        return None

    return (
        original_refs,
        complete_refs_ordered,
        failed_refs_ordered,
        remaining_refs,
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
    job: Mapping[str, Any], *, max_attempts: int | None = None
) -> dict[str, Any] | None:
    """为中断失败的叶子任务构建未处理病例补跑范围。"""

    partition = _extract_unprocessed_partition(job)
    if partition is None:
        return None
    (
        original_refs,
        complete_refs,
        failed_refs,
        remaining_refs,
        _expected_rule_ids,
        preserved_source_job_id,
    ) = partition
    previous_attempt, budget = _resolve_attempt_and_budget(job, max_attempts=max_attempts)
    if budget <= 0 or previous_attempt >= budget:
        return None

    return {
        "schema_version": UNPROCESSED_RECORD_RETRY_SCHEMA_VERSION,
        "attempt": previous_attempt + 1,
        "max_attempts": budget,
        "source_job_id": preserved_source_job_id,
        "preserved_record_refs": [ref.as_dict() for ref in complete_refs],
        "failed_record_refs": [ref.as_dict() for ref in failed_refs],
        "record_refs": [ref.as_dict() for ref in remaining_refs],
        "original_record_refs": [ref.as_dict() for ref in original_refs],
        "preserved_count": len(complete_refs),
        "remaining_count": len(remaining_refs),
    }


def extract_preserved_unprocessed_retry_results(
    *,
    source_job: Mapping[str, Any],
    retry_scope: Mapping[str, Any],
    expected_rule_ids: Sequence[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """从源尝试中仅提取已完整保存病例的有效结果与既有失败项，过滤半截中间结果。"""

    if retry_scope.get("schema_version") != UNPROCESSED_RECORD_RETRY_SCHEMA_VERSION:
        raise ValueError("unprocessed_record_retry_scope_invalid")
    preserved_refs = _normalize_case_refs(retry_scope.get("preserved_record_refs"))
    if not preserved_refs:
        raise ValueError("unprocessed_record_retry_preserved_refs_missing")
    preserved_set = set(preserved_refs)

    failed_refs = _normalize_case_refs(retry_scope.get("failed_record_refs") or [])
    failed_set = set(failed_refs)

    source_items = list(source_job.get("items") or [])
    source_failures = list(source_job.get("failed_records") or [])
    complete_items, complete_refs = select_complete_record_items(
        items=source_items,
        failures=source_failures,
        expected_rule_ids=expected_rule_ids,
    )
    if not preserved_set.issubset(set(complete_refs)):
        raise ValueError("unprocessed_record_retry_preserved_results_incomplete")

    preserved_items = [
        dict(item)
        for item in complete_items
        if CaseRef.from_mapping(item) in preserved_set
    ]
    preserved_failures = [
        dict(failure)
        for failure in source_failures
        if isinstance(failure, Mapping) and CaseRef.from_mapping(failure) in failed_set
    ]
    return preserved_items, preserved_failures


def merge_unprocessed_record_retry_results(
    *,
    preserved_items: Sequence[Mapping[str, Any]],
    preserved_failures: Sequence[Mapping[str, Any]],
    retry_items: Sequence[Mapping[str, Any]],
    retry_failures: Sequence[Mapping[str, Any]],
    preserved_record_refs: Sequence[Mapping[str, Any]],
    remaining_record_refs: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把原已完整保存的病例与本轮补跑病例严格合并，禁止改写原病例或引入越界项。"""

    preserved_set = set(_normalize_case_refs(list(preserved_record_refs)))
    remaining_set = set(_normalize_case_refs(list(remaining_record_refs)))
    if not preserved_set or not remaining_set or preserved_set & remaining_set:
        raise ValueError("unprocessed_record_retry_scope_invalid")

    merged_items: list[dict[str, Any]] = []
    seen_item_keys: set[tuple[str, str, str, str]] = set()
    for raw in preserved_items:
        item = dict(raw)
        ref = CaseRef.from_mapping(item)
        key = _result_key(item)
        if ref not in preserved_set or not all(key):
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
        if key in seen_item_keys:
            raise ValueError("unprocessed_record_retry_duplicate_item")
        seen_item_keys.add(key)
        merged_items.append(item)

    merged_failures: list[dict[str, Any]] = [dict(row) for row in preserved_failures]
    for raw in retry_failures:
        failure = dict(raw)
        ref = CaseRef.from_mapping(failure)
        if ref not in remaining_set:
            raise ValueError("unprocessed_record_retry_out_of_scope_failure")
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
