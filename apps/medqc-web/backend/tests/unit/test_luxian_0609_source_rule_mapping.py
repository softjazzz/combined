from __future__ import annotations

import json
from types import MappingProxyType

import pytest

from app.services.luxian_0609 import source_registry
from app.services.luxian_0609.phase_scope import get_luxian_0609_phase_scope
from app.services.luxian_0609.rule_contracts import load_luxian_0609_rule_contracts
from app.services.luxian_0609.source_rule_mapping import (
    build_luxian_0609_source_rule_mapping,
    resolve_affected_rules_for_source_keys,
)


EXPECTED_REGISTRY_VERSION = "lx0609-source-registry-v39-primary-documents"
# 物理查询版本未变。合并补充 06-02-02 上级查房取材来源、06-01-04/05 与 06-03-03/04 出院记录兜底来源、围术期/病理正向临床经过支撑来源（MEDQC-611-BUSINESS-FIX-01），CT/MRI 06-01-01~05 方案 B 核验来源（MEDQC-CTMRI-FIX-01），08-01-04/08-01-05 自动出院方案 B 临床治疗与病程交叉核验来源（MEDQC-ONCOLOGY-DISCHARGE-PLAN-FIX-01），06-03-02 零培养方案 B 正向核验出院/病程来源（MEDQC-460-ALTERNATIVE-EVIDENCE-FIX-01），以及 7 条规则恢复（MEDQC-7-RULES-RESTORE-01）新增的 03-01-04 出院记录、04-01-04 与 04-05-02 日常病程来源。
EXPECTED_MAPPING_DIGEST = "68f09ca921986d2bbd9980a9d2783f7f39c3b00ab8131f1c98d822320793b730"


def test_mapping_binds_source_registry_version_and_digest() -> None:
    snapshot = build_luxian_0609_source_rule_mapping()

    assert snapshot.registry_version == source_registry.SOURCE_REGISTRY_VERSION
    assert snapshot.registry_version == EXPECTED_REGISTRY_VERSION, (
        "source_registry 版本已变更，请人工复核来源键到规则集的静态映射并更新基线"
    )
    assert snapshot.mapping_digest == EXPECTED_MAPPING_DIGEST, (
        "source_registry 依赖映射已漂移，请人工复核受影响规则并更新映射摘要基线"
    )
    assert snapshot.rule_count == len(load_luxian_0609_rule_contracts())
    assert snapshot.source_count == len(snapshot.entries)
    assert isinstance(snapshot.entries, MappingProxyType)


def test_observed_material_supports_course_and_discharge_exclusions() -> None:
    # 文书结构及读取方式不变，沿用 v39 快照。单独锁定本轮新增的规则依赖。
    entries = build_luxian_0609_source_rule_mapping().entries
    assert "LX0609-05-02-01" in entries["senior_course_record"].decision_support_rules
    assert "LX0609-05-01-06" in entries["daily_course_record"].decision_support_rules
    assert {"LX0609-06-04-01", "LX0609-06-04-02"} <= set(entries["first_course_record"].decision_support_rules)
    assert {"LX0609-06-04-01", "LX0609-06-04-02"} <= set(entries["rescue_record"].decision_support_rules)
    assert {"LX0609-06-04-01", "LX0609-06-04-02"} <= set(entries["inpat_nondrug_order"].decision_support_rules)
    # 锁定 MEDQC-CTMRI-FIX-01 方案 B 新增的 CT/MRI 正向无检查核验病程/入出院支撑来源。
    assert {"LX0609-06-01-01", "LX0609-06-01-02", "LX0609-06-01-03", "LX0609-06-01-04", "LX0609-06-01-05"} <= set(
        entries["admission_record"].decision_support_rules
    )
    assert {"LX0609-06-01-01", "LX0609-06-01-02", "LX0609-06-01-03", "LX0609-06-01-04", "LX0609-06-01-05"} <= set(
        entries["discharge_record"].decision_support_rules
    )
    assert "LX0609-06-01-03" in entries["daily_course_record"].decision_support_rules
    assert "LX0609-06-03-02" in entries["discharge_record"].decision_support_rules
    assert "LX0609-06-03-02" in entries["daily_course_record"].decision_support_rules
    assert "LX0609-06-03-02" in entries["senior_course_record"].decision_support_rules
    assert {
        "LX0609-06-01-01",
        "LX0609-06-01-02",
        "LX0609-06-01-04",
        "LX0609-06-01-05",
        "LX0609-06-03-03",
        "LX0609-06-03-04",
    } <= set(entries["transfer_in_record"].decision_support_rules)
    assert {"LX0609-08-01-02", "LX0609-08-01-05"} <= set(entries["death_record"].decision_support_rules)
    assert "LX0609-08-01-05" in entries["inpat_registration"].decision_support_rules
    assert "LX0609-03-01-05" in entries["senior_course_record"].decision_support_rules
    assert "LX0609-03-01-05" in entries["daily_course_record"].decision_support_rules
    assert "LX0609-03-01-05" in entries["discharge_record"].decision_support_rules
    assert "LX0609-03-01-05" in entries["inpat_drug_order"].decision_support_rules
    assert "LX0609-03-01-05" in entries["inpat_nondrug_order"].decision_support_rules
    assert "LX0609-04-05-03" in entries["anesthesia_record"].decision_support_rules
    assert "LX0609-04-05-03" in entries["surgery_safecheck_record"].decision_support_rules
    assert "LX0609-10-03-01" in entries["rescue_record"].decision_support_rules
    assert "LX0609-10-03-01" in entries["death_record"].decision_support_rules
    assert "LX0609-06-02-02" in entries["senior_course_record"].decision_support_rules
    assert {
        "LX0609-06-01-04",
        "LX0609-06-01-05",
        "LX0609-06-03-03",
        "LX0609-06-03-04",
    } <= set(entries["discharge_record"].decision_support_rules)
    # 锁定 MEDQC-ONCOLOGY-DISCHARGE-PLAN-FIX-01 自动出院方案 B 临床治疗与病程交叉核验来源。
    assert {"LX0609-08-01-04", "LX0609-08-01-05"} <= set(entries["inpat_drug_order"].decision_support_rules)
    assert {"LX0609-08-01-04", "LX0609-08-01-05"} <= set(entries["daily_course_record"].decision_support_rules)
    assert {"LX0609-08-01-04", "LX0609-08-01-05"} <= set(entries["senior_course_record"].decision_support_rules)
    assert {"LX0609-08-01-04", "LX0609-08-01-05"} <= set(entries["first_course_record"].decision_support_rules)
    assert "LX0609-08-01-04" in entries["surgery_record"].decision_support_rules
    # 锁定 MEDQC-7-RULES-RESTORE-01 新增来源绑定。
    assert "LX0609-03-01-04" in entries["discharge_record"].decision_support_rules
    assert "LX0609-04-01-04" in entries["daily_course_record"].decision_support_rules
    assert "LX0609-04-05-02" in entries["daily_course_record"].applicable_document_rules


def test_mapping_covers_all_three_dependency_categories_without_loss() -> None:
    snapshot = build_luxian_0609_source_rule_mapping()
    contracts = load_luxian_0609_rule_contracts()
    rule_ids = tuple(contract.rule_id for contract in contracts)

    resolved_applicable = source_registry.resolve_luxian_0609_rule_sources(rule_ids)
    for rule_id in rule_ids:
        for entry in resolved_applicable[rule_id]:
            for key in (entry.document_type, *entry.source_keys):
                assert key in snapshot.entries
                assert rule_id in snapshot.entries[key].applicable_document_rules
                assert rule_id in snapshot.entries[key].all_rules

        for key in source_registry.resolve_luxian_0609_decision_support_source_keys((rule_id,)):
            assert key in snapshot.entries
            assert rule_id in snapshot.entries[key].decision_support_rules
            assert rule_id in snapshot.entries[key].all_rules

        for key in source_registry.resolve_luxian_0609_controlled_fact_source_keys((rule_id,)):
            assert key in snapshot.entries
            assert rule_id in snapshot.entries[key].controlled_fact_rules
            assert rule_id in snapshot.entries[key].all_rules

    for key, entry in snapshot.entries.items():
        assert source_registry.is_registered_luxian_0609_source_key(key)
        assert set(entry.all_rules) == (
            set(entry.applicable_document_rules)
            | set(entry.decision_support_rules)
            | set(entry.controlled_fact_rules)
        )


def test_mapping_detects_added_and_removed_source_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = build_luxian_0609_source_rule_mapping()

    # 1. 新增一条 decision_support 依赖必须导致映射摘要变化。
    mutated_decision = dict(source_registry._DECISION_SUPPORT_SOURCES_BY_RULE)
    mutated_decision["LX0609-01-01-01"] = (
        *mutated_decision["LX0609-01-01-01"],
        "surgery_record",
    )
    monkeypatch.setattr(
        source_registry,
        "_DECISION_SUPPORT_SOURCES_BY_RULE",
        MappingProxyType(mutated_decision),
    )
    added = build_luxian_0609_source_rule_mapping()
    assert added.mapping_digest != baseline.mapping_digest
    assert "LX0609-01-01-01" in added.entries["surgery_record"].decision_support_rules
    monkeypatch.undo()

    # 2. 删除一条 controlled_fact 依赖必须导致映射摘要变化。
    monkeypatch.setattr(
        source_registry,
        "_CONTROLLED_FACT_SOURCES_BY_RULE",
        MappingProxyType({}),
    )
    removed = build_luxian_0609_source_rule_mapping()
    assert removed.mapping_digest != baseline.mapping_digest
    assert "inpat_nondrug_order.unstable_order" not in removed.entries
    monkeypatch.undo()

    # 3. 注入未注册来源键必须失败关闭。
    bad_decision = dict(source_registry._DECISION_SUPPORT_SOURCES_BY_RULE)
    bad_decision["LX0609-01-01-01"] = (*bad_decision["LX0609-01-01-01"], "unregistered_custom_table")
    monkeypatch.setattr(
        source_registry,
        "_DECISION_SUPPORT_SOURCES_BY_RULE",
        MappingProxyType(bad_decision),
    )
    with pytest.raises(ValueError, match="unregistered LX0609 source key"):
        build_luxian_0609_source_rule_mapping()


def test_affected_rules_expand_derived_and_respect_delivery_scope_and_phase_gate() -> None:
    expanded = resolve_affected_rules_for_source_keys(["inpat_nondrug_order"], expand_derived=True)
    direct = resolve_affected_rules_for_source_keys(["inpat_nondrug_order"], expand_derived=False)

    assert "inpat_nondrug_order.unstable_order" in expanded.expanded_source_keys
    assert "medical_order" in expanded.expanded_source_keys
    assert "LX0609-02-01-03" in expanded.matched_rule_ids
    assert set(direct.matched_rule_ids) <= set(expanded.matched_rule_ids)
    assert set(expanded.executable_rule_ids).isdisjoint(expanded.withheld_rule_ids)
    assert set(expanded.paused_rule_ids) <= set(expanded.withheld_rule_ids)
    for rule_id in expanded.paused_rule_ids:
        phase = get_luxian_0609_phase_scope(rule_id)
        assert phase is not None and phase.phase_status == "pending_definition"

    # 与冻结交付范围取交集后不得越界，暂停规则仍归入 paused_rule_ids。
    sample_scope = (*expanded.executable_rule_ids[:2], *expanded.paused_rule_ids[:1])
    narrowed = resolve_affected_rules_for_source_keys(
        ["inpat_nondrug_order"],
        delivery_scope=sample_scope,
        expand_derived=True,
    )
    assert set(narrowed.matched_rule_ids) == set(sample_scope)
    assert set(narrowed.executable_rule_ids) == set(expanded.executable_rule_ids[:2])
    assert set(narrowed.paused_rule_ids) == set(expanded.paused_rule_ids[:1])

    with pytest.raises(ValueError, match="at least one registered source key"):
        resolve_affected_rules_for_source_keys([])
    with pytest.raises(ValueError, match="unregistered LX0609 source key"):
        resolve_affected_rules_for_source_keys(["unknown_document_type"])


def test_report_dict_is_deterministic_and_json_serializable() -> None:
    first = build_luxian_0609_source_rule_mapping().to_report_dict()
    second = build_luxian_0609_source_rule_mapping().to_report_dict()

    assert first == second
    serialized = json.dumps(first, ensure_ascii=False, sort_keys=True)
    assert EXPECTED_REGISTRY_VERSION in serialized
    assert EXPECTED_MAPPING_DIGEST in serialized
