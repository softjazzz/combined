"""Batch job storage payload compaction and read-time hydration for qc.custom_qc_batch_jobs.

Eliminates three structural bloat multipliers on disk without losing any clinical
result, evidence, display fact, diagnostic trace, or aggregate performance metric:

1. ``summary_json["rule_results"][*]["items"]`` duplicated the entire top-level
   ``items_json`` array inside ``summary_json`` (2x full-payload duplication).
2. ``luxian_0609_input_profile`` / ``input_profile`` (per-record source table stats)
   was copied into every rule item's ``metadata``, ``performance_profile``, and
   ``summary.performance_profile.results[*]`` (~82x-246x per-record duplication),
   even though batch-level ``summary.performance_profile.input_profile`` already
   holds the aggregated summary.
3. ``item["metadata"]["performance_profile"]`` and identical
   ``item["metadata"]["diagnostic_trace"]`` duplicated fields already stored at
   top level on each item, while ``summary.performance_profile.results`` and
   ``summary.last_retry_performance_profile.results`` duplicated per-item profiles
   again inside ``summary_json``.

Compacted rows are transparently re-hydrated in ``_row_to_batch_job`` when
``include_items=True``, keeping all existing Python callers, customer-safe
projections, admin ``/debug`` diagnostics, partial-record reads, and failure
recovery contracts unchanged.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Tuple


STORAGE_COMPACTION_VERSION = 1
_ITEMS_OMITTED_KEY = "_items_omitted"
_RESULTS_OMITTED_KEY = "_results_omitted"
_STORAGE_COMPACTION_KEY = "_storage_compaction"


def _safe_rule_key(entry: Mapping[str, Any], fallback_rule_code: str = "") -> str:
    for field in ("rule_code", "rule_id"):
        raw = entry.get(field)
        if raw is not None:
            text = str(raw).strip().upper()
            if text:
                return text
    return str(fallback_rule_code or "").strip().upper()


def _compact_performance_entry(entry: Any) -> Any:
    if not isinstance(entry, dict):
        return entry
    if "input_profile" not in entry:
        return dict(entry)
    cleaned = dict(entry)
    cleaned.pop("input_profile", None)
    return cleaned


def _compact_item(raw_item: Any) -> Any:
    if not isinstance(raw_item, dict):
        return raw_item
    item = dict(raw_item)
    item.pop("luxian_0609_input_profile", None)

    top_perf = item.get("performance_profile")
    has_top_perf = isinstance(top_perf, dict)
    if has_top_perf:
        item["performance_profile"] = _compact_performance_entry(top_perf)

    raw_meta = item.get("metadata")
    if isinstance(raw_meta, dict):
        meta = dict(raw_meta)
        meta.pop("luxian_0609_input_profile", None)
        if has_top_perf:
            meta.pop("performance_profile", None)
        elif isinstance(meta.get("performance_profile"), dict):
            meta["performance_profile"] = _compact_performance_entry(
                meta["performance_profile"]
            )
        top_trace = item.get("diagnostic_trace")
        if isinstance(top_trace, dict) and meta.get("diagnostic_trace") == top_trace:
            meta.pop("diagnostic_trace", None)
        item["metadata"] = meta

    return item


def _compact_performance_profile_dict(
    raw_profile: Mapping[str, Any],
    *,
    drop_results: bool,
    mark_results_omitted: bool,
) -> Dict[str, Any]:
    profile = dict(raw_profile)
    slow_results = profile.get("slow_results")
    if isinstance(slow_results, list):
        profile["slow_results"] = [
            _compact_performance_entry(entry) for entry in slow_results
        ]

    raw_results = profile.get("results")
    if isinstance(raw_results, list):
        if drop_results:
            profile.pop("results", None)
            if mark_results_omitted:
                profile[_RESULTS_OMITTED_KEY] = True
        else:
            profile["results"] = [
                _compact_performance_entry(entry) for entry in raw_results
            ]

    raw_children = profile.get("children")
    if isinstance(raw_children, list):
        compact_children: List[Any] = []
        for child in raw_children:
            if not isinstance(child, dict):
                compact_children.append(child)
                continue
            child_copy = dict(child)
            child_perf = child_copy.get("performance_profile")
            if isinstance(child_perf, dict):
                child_copy["performance_profile"] = _compact_performance_profile_dict(
                    child_perf,
                    drop_results=True,
                    mark_results_omitted=False,
                )
            compact_children.append(child_copy)
        profile["children"] = compact_children

    return profile


def _compact_rule_results(
    raw_rule_results: List[Any],
    *,
    top_counts: Counter[str],
    fallback_rule_code: str,
) -> Tuple[List[Any], bool]:
    any_omitted = False
    compacted: List[Any] = []
    for raw_rr in raw_rule_results:
        if not isinstance(raw_rr, dict):
            compacted.append(raw_rr)
            continue
        rr_items = raw_rr.get("items")
        if not isinstance(rr_items, list) or not rr_items:
            compacted.append(dict(raw_rr))
            continue

        rr_key = _safe_rule_key(raw_rr, fallback_rule_code)
        all_match_rule = bool(rr_key) and all(
            isinstance(it, dict) and _safe_rule_key(it, rr_key) == rr_key
            for it in rr_items
        )
        if all_match_rule and top_counts.get(rr_key, 0) == len(rr_items):
            rr_copy = dict(raw_rr)
            rr_copy.pop("items", None)
            rr_copy[_ITEMS_OMITTED_KEY] = True
            compacted.append(rr_copy)
            any_omitted = True
        else:
            rr_copy = dict(raw_rr)
            rr_copy["items"] = [_compact_item(it) for it in rr_items]
            compacted.append(rr_copy)

    return compacted, any_omitted


def compact_batch_job_storage_payload(
    *,
    summary: Optional[Mapping[str, Any]],
    items: Optional[List[Any]],
    fallback_rule_code: str = "",
) -> Tuple[Optional[Dict[str, Any]], Optional[List[Any]]]:
    """Return non-mutating compacted copies of ``summary`` and ``items`` for DB storage."""

    # 压缩结果时同时统计顶层规则数，避免保存进度和终态时再次扫描全部条目。
    raw_rule_results = summary.get("rule_results") if isinstance(summary, Mapping) else None
    count_rules = isinstance(raw_rule_results, list) and bool(raw_rule_results)
    top_counts: Counter[str] = Counter()
    compact_items = items
    if isinstance(items, list):
        compact_items = []
        for raw in items:
            item = _compact_item(raw)
            compact_items.append(item)
            if count_rules and isinstance(item, dict):
                key = _safe_rule_key(item, fallback_rule_code)
                if key:
                    top_counts[key] += 1

    if not isinstance(summary, Mapping):
        return (dict(summary) if isinstance(summary, dict) else None), compact_items

    compact_summary: Dict[str, Any] = dict(summary)
    compaction_flags: Dict[str, Any] = {}

    if isinstance(raw_rule_results, list):
        compact_rr, any_omitted = _compact_rule_results(
            raw_rule_results,
            top_counts=top_counts,
            fallback_rule_code=fallback_rule_code,
        )
        compact_summary["rule_results"] = compact_rr
        if any_omitted:
            compaction_flags["rule_results_items_omitted"] = True

    raw_perf = compact_summary.get("performance_profile")
    if isinstance(raw_perf, dict):
        raw_results = raw_perf.get("results")
        can_reconstruct = (
            isinstance(raw_results, list)
            and len(raw_results) > 0
            and isinstance(compact_items, list)
            and len(compact_items) >= len(raw_results)
        )
        compact_summary["performance_profile"] = _compact_performance_profile_dict(
            raw_perf,
            drop_results=can_reconstruct,
            mark_results_omitted=can_reconstruct,
        )
        if can_reconstruct:
            compaction_flags["performance_results_omitted"] = True

    raw_retry_perf = compact_summary.get("last_retry_performance_profile")
    if isinstance(raw_retry_perf, dict) and raw_retry_perf:
        compact_summary["last_retry_performance_profile"] = (
            _compact_performance_profile_dict(
                raw_retry_perf,
                drop_results=True,
                mark_results_omitted=False,
            )
        )
        compaction_flags["retry_performance_results_dropped"] = True

    if compaction_flags:
        compact_summary[_STORAGE_COMPACTION_KEY] = {
            "version": STORAGE_COMPACTION_VERSION,
            **compaction_flags,
        }

    return compact_summary, compact_items


def hydrate_batch_job_storage_payload(
    *,
    summary: Optional[Mapping[str, Any]],
    normalized_items: List[Dict[str, Any]],
    include_items: bool,
    fallback_rule_code: str = "",
    hydrate_rule_results: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """Re-hydrate compacted ``summary`` on read.

    When ``hydrate_rule_results`` is True (or ``include_items=True``), omitted
    ``rule_results[*].items`` arrays are reconstructed from ``normalized_items`` so
    list-view summary consumers (``_compact_workspace_summary`` and LX0609 customer
    safe list projection) retain exact pre-compaction parity even when top-level
    ``include_items=False``.
    """

    if not isinstance(summary, Mapping):
        return None

    hydrated = dict(summary)
    hydrated.pop(_STORAGE_COMPACTION_KEY, None)
    should_hydrate_rules = include_items if hydrate_rule_results is None else bool(hydrate_rule_results)

    raw_rule_results = hydrated.get("rule_results")
    if isinstance(raw_rule_results, list):
        needs_rule_hydration = any(
            isinstance(rr, dict) and rr.get(_ITEMS_OMITTED_KEY) is True
            for rr in raw_rule_results
        )
        if needs_rule_hydration:
            items_by_rule: Dict[str, List[Dict[str, Any]]] = {}
            if should_hydrate_rules and normalized_items:
                for item in normalized_items:
                    key = _safe_rule_key(item, fallback_rule_code)
                    if key:
                        items_by_rule.setdefault(key, []).append(item)
            next_rule_results: List[Any] = []
            for raw_rr in raw_rule_results:
                if not isinstance(raw_rr, dict):
                    next_rule_results.append(raw_rr)
                    continue
                rr_copy = dict(raw_rr)
                was_omitted = rr_copy.pop(_ITEMS_OMITTED_KEY, False) is True
                if was_omitted:
                    if should_hydrate_rules:
                        rr_key = _safe_rule_key(rr_copy, fallback_rule_code)
                        rr_copy["items"] = list(items_by_rule.get(rr_key, ()))
                    else:
                        rr_copy["items"] = []
                next_rule_results.append(rr_copy)
            hydrated["rule_results"] = next_rule_results

    raw_perf = hydrated.get("performance_profile")
    if isinstance(raw_perf, dict) and raw_perf.get(_RESULTS_OMITTED_KEY) is True:
        perf_copy = dict(raw_perf)
        perf_copy.pop(_RESULTS_OMITTED_KEY, None)
        if include_items:
            perf_copy["results"] = [
                dict(it["performance_profile"])
                for it in normalized_items
                if isinstance(it.get("performance_profile"), dict)
            ]
        hydrated["performance_profile"] = perf_copy

    return hydrated
