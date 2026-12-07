"""LX0609 来源键到受影响规则集的只读静态映射。

本模块仅从 ``source_registry`` 与 ``rule_contracts`` 的三类正式依赖
（applicable_documents、decision_support、controlled_fact）自动推导反向索引，
并与 ``SOURCE_REGISTRY_VERSION`` 绑定以防手工维护漂移。

本模块不接入当前批量或实时执行链，也不修改任务交付范围或结果合并合同。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import json
from types import MappingProxyType
from typing import Any

from .phase_scope import get_luxian_0609_phase_scope, partition_luxian_0609_rule_scope
from .rule_contracts import load_luxian_0609_rule_contracts
from .source_registry import (
    SOURCE_REGISTRY_VERSION,
    _INTERNAL_SOURCE_ENTRIES,
    is_registered_luxian_0609_source_key,
    load_luxian_0609_source_registry,
    resolve_luxian_0609_controlled_fact_source_keys,
    resolve_luxian_0609_decision_support_source_keys,
    resolve_luxian_0609_rule_sources,
)


@dataclass(frozen=True, slots=True)
class SourceRuleMappingEntry:
    """单个已注册来源键的静态规则反向依赖视图。"""

    source_key: str
    applicable_document_rules: tuple[str, ...]
    decision_support_rules: tuple[str, ...]
    controlled_fact_rules: tuple[str, ...]
    all_rules: tuple[str, ...]
    derived_from_source_keys: tuple[str, ...] = ()
    child_source_keys: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_key": self.source_key,
            "applicable_document_rules": list(self.applicable_document_rules),
            "decision_support_rules": list(self.decision_support_rules),
            "controlled_fact_rules": list(self.controlled_fact_rules),
            "all_rules": list(self.all_rules),
            "derived_from_source_keys": list(self.derived_from_source_keys),
            "child_source_keys": list(self.child_source_keys),
        }


@dataclass(frozen=True, slots=True)
class SourceRuleMappingSnapshot:
    """与 SOURCE_REGISTRY_VERSION 绑定的全量静态映射快照。"""

    registry_version: str
    rule_count: int
    source_count: int
    entries: Mapping[str, SourceRuleMappingEntry]
    mapping_digest: str

    def to_report_dict(self) -> dict[str, Any]:
        return {
            "registry_version": self.registry_version,
            "rule_count": self.rule_count,
            "source_count": self.source_count,
            "mapping_digest": self.mapping_digest,
            "entries": {
                key: self.entries[key].to_dict()
                for key in sorted(self.entries)
            },
        }


@dataclass(frozen=True, slots=True)
class AffectedRuleScope:
    """按变更来源键静态筛选出的规则范围（未接入执行）。"""

    registry_version: str
    requested_source_keys: tuple[str, ...]
    expanded_source_keys: tuple[str, ...]
    matched_rule_ids: tuple[str, ...]
    executable_rule_ids: tuple[str, ...]
    withheld_rule_ids: tuple[str, ...]
    paused_rule_ids: tuple[str, ...]


def _normalize_source_key(raw: str) -> str:
    key = str(raw or "").strip().lower()
    if not key or not is_registered_luxian_0609_source_key(key):
        raise ValueError(f"unregistered LX0609 source key: {raw!r}")
    return key


def build_luxian_0609_source_rule_mapping() -> SourceRuleMappingSnapshot:
    """从 source_registry 三类正式依赖自动推导来源键到规则集的静态映射。"""

    contracts = load_luxian_0609_rule_contracts()
    rule_order = {contract.rule_id: index for index, contract in enumerate(contracts)}
    rule_ids = tuple(contract.rule_id for contract in contracts)

    registry = load_luxian_0609_source_registry()
    all_registry_entries = (*registry.values(), *_INTERNAL_SOURCE_ENTRIES)

    derived_from_map: dict[str, set[str]] = {}
    children_map: dict[str, set[str]] = {}
    for entry in all_registry_entries:
        parent_keys = tuple(entry.derived_from_source_keys)
        if parent_keys:
            derived_from_map.setdefault(entry.document_type, set()).update(parent_keys)
            for parent_key in parent_keys:
                children_map.setdefault(parent_key, set()).add(entry.document_type)
        for key in (entry.document_type, *entry.physical_source_keys):
            if "." in key:
                root_key = key.split(".", 1)[0]
                if is_registered_luxian_0609_source_key(root_key):
                    derived_from_map.setdefault(key, set()).add(root_key)
                    children_map.setdefault(root_key, set()).add(key)

    applicable_by_source: dict[str, set[str]] = {}
    decision_by_source: dict[str, set[str]] = {}
    controlled_by_source: dict[str, set[str]] = {}

    resolved_applicable = resolve_luxian_0609_rule_sources(rule_ids)
    for rule_id in rule_ids:
        for entry in resolved_applicable[rule_id]:
            keys_for_entry = (entry.document_type, *entry.source_keys)
            for raw_key in keys_for_entry:
                key = _normalize_source_key(raw_key)
                applicable_by_source.setdefault(key, set()).add(rule_id)

        for raw_key in resolve_luxian_0609_decision_support_source_keys((rule_id,)):
            key = _normalize_source_key(raw_key)
            decision_by_source.setdefault(key, set()).add(rule_id)

        for raw_key in resolve_luxian_0609_controlled_fact_source_keys((rule_id,)):
            key = _normalize_source_key(raw_key)
            controlled_by_source.setdefault(key, set()).add(rule_id)

    all_source_keys = sorted(
        set(applicable_by_source) | set(decision_by_source) | set(controlled_by_source)
    )

    def _ordered_rules(values: set[str]) -> tuple[str, ...]:
        return tuple(sorted(values, key=lambda rid: (rule_order.get(rid, 10**9), rid)))

    entries: dict[str, SourceRuleMappingEntry] = {}
    digest_payload: dict[str, Any] = {
        "registry_version": SOURCE_REGISTRY_VERSION,
        "entries": {},
    }
    for key in all_source_keys:
        app_rules = _ordered_rules(applicable_by_source.get(key, set()))
        ds_rules = _ordered_rules(decision_by_source.get(key, set()))
        cf_rules = _ordered_rules(controlled_by_source.get(key, set()))
        combined = _ordered_rules(set(app_rules) | set(ds_rules) | set(cf_rules))
        derived_parents = tuple(sorted(derived_from_map.get(key, set())))
        child_keys = tuple(sorted(k for k in children_map.get(key, set()) if k in all_source_keys))
        entry = SourceRuleMappingEntry(
            source_key=key,
            applicable_document_rules=app_rules,
            decision_support_rules=ds_rules,
            controlled_fact_rules=cf_rules,
            all_rules=combined,
            derived_from_source_keys=derived_parents,
            child_source_keys=child_keys,
        )
        entries[key] = entry
        digest_payload["entries"][key] = entry.to_dict()

    digest = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return SourceRuleMappingSnapshot(
        registry_version=SOURCE_REGISTRY_VERSION,
        rule_count=len(contracts),
        source_count=len(entries),
        entries=MappingProxyType(entries),
        mapping_digest=digest,
    )


def resolve_affected_rules_for_source_keys(
    source_keys: Iterable[str],
    *,
    delivery_scope: Iterable[str] | None = None,
    expand_derived: bool = True,
    snapshot: SourceRuleMappingSnapshot | None = None,
) -> AffectedRuleScope:
    """静态计算变更来源键影响的规则集合，并与冻结交付范围及暂停门禁取交集。"""

    mapping = snapshot if snapshot is not None else build_luxian_0609_source_rule_mapping()
    requested = tuple(dict.fromkeys(_normalize_source_key(item) for item in source_keys))
    if not requested:
        raise ValueError("at least one registered source key is required")

    expanded: list[str] = list(requested)
    if expand_derived:
        queue = list(requested)
        seen = set(requested)
        while queue:
            current = queue.pop(0)
            entry = mapping.entries.get(current)
            if entry is None:
                continue
            for child in entry.child_source_keys:
                if child not in seen:
                    seen.add(child)
                    expanded.append(child)
                    queue.append(child)

    matched_set: set[str] = set()
    for key in expanded:
        entry = mapping.entries.get(key)
        if entry is not None:
            matched_set.update(entry.all_rules)

    contracts = load_luxian_0609_rule_contracts()
    rule_order = {contract.rule_id: index for index, contract in enumerate(contracts)}

    if delivery_scope is not None:
        normalized_scope = tuple(
            dict.fromkeys(
                str(item or "").strip().upper()
                for item in delivery_scope
                if str(item or "").strip()
            )
        )
        matched_set &= set(normalized_scope)
        ordered_matched = tuple(
            rule_id for rule_id in normalized_scope if rule_id in matched_set
        )
    else:
        ordered_matched = tuple(
            sorted(matched_set, key=lambda rid: (rule_order.get(rid, 10**9), rid))
        )

    catalog_registered_matched = tuple(
        rule_id
        for rule_id in ordered_matched
        if (phase := get_luxian_0609_phase_scope(rule_id)) is not None and phase.catalog_registered
    )
    executable, withheld = partition_luxian_0609_rule_scope(catalog_registered_matched)
    paused = tuple(
        rule_id
        for rule_id in withheld
        if (phase := get_luxian_0609_phase_scope(rule_id)) is not None
        and phase.phase_status == "pending_definition"
    )
    return AffectedRuleScope(
        registry_version=mapping.registry_version,
        requested_source_keys=requested,
        expanded_source_keys=tuple(expanded),
        matched_rule_ids=ordered_matched,
        executable_rule_ids=executable,
        withheld_rule_ids=withheld,
        paused_rule_ids=paused,
    )


__all__ = [
    "AffectedRuleScope",
    "SourceRuleMappingEntry",
    "SourceRuleMappingSnapshot",
    "build_luxian_0609_source_rule_mapping",
    "resolve_affected_rules_for_source_keys",
]
