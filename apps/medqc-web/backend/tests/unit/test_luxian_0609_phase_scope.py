import json
from itertools import combinations
from pathlib import Path

import pytest

from app.services.luxian_0609_rule_master import load_luxian_0609_rule_master
from app.services.luxian_0609_rule_catalog import load_luxian_0609_rules
from app.services.luxian_0609.phase_scope import (
    FROZEN_PENDING_REASON_MISSING_CODE,
    Luxian0609PhaseScopeEntry,
    build_luxian_0609_pending_definition_result,
    freeze_luxian_0609_paused_rule_reasons,
    load_luxian_0609_phase_scope,
    normalize_luxian_0609_paused_rule_reasons,
    partition_luxian_0609_rule_scope,
)
from app.services.sample_validation_rule_sets import (
    LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS,
    get_luxian_0609_customer_delivery_rule_ids,
    get_luxian_0609_customer_execution_scope,
)


_MASTER_PATH = Path(__file__).resolve().parents[2] / "app/data/luxian_0609_rule_master_v1.json"
_CUSTOMER_EXCLUDED_IDS = frozenset(
    {
        "LX0609-11-01-01",
        "LX0609-11-02-01",
        "LX0609-11-02-02",
        "LX0609-11-03-01",
        "LX0609-11-03-02",
    }
)
_ACCEPTANCE_ONLY_IDS = frozenset(
    {
        "LX0609-04-01-02",
        "LX0609-04-03-01",
    }
)
_PROMOTED_SURGERY_IDS = frozenset(
    {
        "LX0609-04-04-03",
    }
)


def _raw_master():
    """预期直接读取权威 JSON，不经加载器或 phase 投影。"""
    return json.loads(_MASTER_PATH.read_text(encoding="utf-8"))


def test_phase_scope_projects_each_raw_master_rule_in_declared_order() -> None:
    payload = _raw_master()
    raw_rules = payload["rules"]
    entries = load_luxian_0609_phase_scope()
    expected_ids = tuple(raw["rule_id"] for raw in raw_rules)

    assert expected_ids
    assert len(set(expected_ids)) == len(expected_ids)
    assert tuple(entry.rule_id for entry in entries) == expected_ids
    registered_ids = tuple(entry.rule_id for entry in entries if entry.catalog_registered)
    assert registered_ids == tuple(
        raw["rule_id"] for raw in raw_rules if raw["implementation_status"] == "active"
    )
    assert registered_ids == tuple(str(item["rule_id"]) for item in load_luxian_0609_rules())
    assert {entry.definition_version for entry in entries} == {payload["definition_version"]}
    assert payload["definition_version"] == "lx0609-defined-scope-2026-09-22-identity-v1"
    for entry, raw in zip(entries, raw_rules, strict=True):
        assert (
            entry.phase_status,
            entry.catalog_registered,
            entry.active_criteria,
            entry.pending_criteria,
            entry.pending_reason_code,
        ) == (
            raw.get("phase_status", "phase_1_target"),
            raw["implementation_status"] == "active",
            tuple(raw.get("active_criteria", ())),
            tuple(raw.get("pending_criteria", ())),
            raw.get("pending_reason_code", ""),
        ), entry.rule_id
    phase_sets = []
    for status in ("phase_1_target", "phase_1_partial", "pending_definition"):
        expected = tuple(
            raw["rule_id"] for raw in raw_rules
            if raw.get("phase_status", "phase_1_target") == status
        )
        actual = tuple(entry.rule_id for entry in entries if entry.phase_status == status)
        assert actual == expected
        phase_sets.append(set(actual))
    assert all(left.isdisjoint(right) for left, right in combinations(phase_sets, 2))
    assert set().union(*phase_sets) == set(expected_ids)


def test_phase_scope_uses_latest_confirmed_contract_and_freezes_only_unresolved_rules() -> None:
    entries = {entry.rule_id: entry for entry in load_luxian_0609_phase_scope()}

    for rule_id in ("LX0609-02-01-05", "LX0609-06-01-02", "LX0609-12-01-02",
                    "LX0609-04-02-01", "LX0609-04-05-03", "LX0609-04-01-01",
                    "LX0609-03-01-01", "LX0609-03-01-04",
                    "LX0609-04-01-03", "LX0609-04-01-04", "LX0609-04-01-05",
                    "LX0609-04-05-01", "LX0609-04-05-02"):
        assert entries[rule_id].phase_status == "phase_1_target"
        assert entries[rule_id].pending_reason_code == ""

    for rule_id in ("LX0609-03-01-02", "LX0609-03-01-03", "LX0609-04-02-07"):
        assert entries[rule_id].phase_status == "pending_definition"
        assert entries[rule_id].pending_reason_code == "consultation_source_document_unavailable_customer_scope"
    assert entries["LX0609-12-02-01"].phase_status == "pending_definition"
    assert entries["LX0609-12-02-01"].pending_reason_code == "diagnosis_change_policy_pending_hospital_confirmation"

    assert entries["LX0609-04-02-04"].phase_status == "pending_definition"
    assert (
        entries["LX0609-04-02-04"].pending_reason_code
        == "implant_five_field_real_gold_pending"
    )
    assert entries["LX0609-05-03-01"].phase_status == "pending_definition"
    assert (
        entries["LX0609-05-03-01"].pending_reason_code
        == "treatment_event_order_course_real_gold_pending"
    )
    assert entries["LX0609-01-01-02"].phase_status == "phase_1_target"
    assert entries["LX0609-01-01-02"].active_criteria == (
        "chief_complaint_length",
        "diagnostic_direction",
    )
    assert entries["LX0609-01-01-02"].pending_criteria == ()
    assert entries["LX0609-01-01-02"].pending_reason_code == ""
    assert entries["LX0609-08-01-03"].phase_status == "pending_definition"
    assert entries["LX0609-08-01-03"].pending_reason_code == "frontpage_comparison_policy_pending"
    raw_pending = {raw["rule_id"] for raw in _raw_master()["rules"]
                   if raw.get("phase_status") == "pending_definition"}
    assert {rule_id for rule_id, entry in entries.items()
            if entry.phase_status == "pending_definition"} == raw_pending



@pytest.mark.parametrize(
    ("rule_id", "pending_reason_code"),
    (
        ("LX0609-07-04-02", "charging_source_unavailable_customer_scope"),
        ("LX0609-05-03-01", "treatment_event_order_course_real_gold_pending"),
        ("LX0609-08-01-03", "frontpage_comparison_policy_pending"),
    ),
)
def test_pending_definition_result_has_one_empty_evidence_contract(
    rule_id: str,
    pending_reason_code: str,
) -> None:
    result = build_luxian_0609_pending_definition_result(rule_id)

    assert result["rule_id"] == rule_id
    assert result["status"] == "not_executed"
    assert result["is_compliant"] is None
    assert result["facts"] == {}
    assert result["evidence"] == []
    assert result["metadata"] == {
        "execution_source": "lx0609_phase_gate",
        "executor_type": "programmatic",
        "reason_code": "policy_definition_pending",
        "pending_reason_code": pending_reason_code,
    }


def test_phase_scope_is_a_read_only_master_projection() -> None:
    master_entries = load_luxian_0609_rule_master()
    phase_entries = load_luxian_0609_phase_scope()

    assert tuple(entry.rule_id for entry in phase_entries) == tuple(
        entry.rule_id for entry in master_entries
    )
    assert [
        (
            entry.phase_status,
            entry.catalog_registered,
            entry.active_criteria,
            entry.pending_criteria,
            entry.pending_reason_code,
        )
        for entry in phase_entries
    ] == [
        (
            entry.phase_status,
            entry.implementation_status == "active",
            entry.active_criteria,
            entry.pending_criteria,
            entry.pending_reason_code,
        )
        for entry in master_entries
    ]


def test_phase_scope_partitions_customer_selection_in_catalog_order() -> None:
    executable, pending = partition_luxian_0609_rule_scope(
        ("LX0609-05-03-01", "LX0609-12-01-02", "LX0609-07-04-02", "LX0609-01-01-01")
    )

    assert executable == ("LX0609-01-01-01", "LX0609-12-01-02")
    assert pending == ("LX0609-07-04-02", "LX0609-05-03-01")


def test_consultation_source_rules_including_023_and_069_are_withheld() -> None:
    """缺少独立申请单/会诊记录单来源的三条会诊规则保持暂停；03-01-01 与 03-01-04 已恢复启用。"""

    entries = {entry.rule_id: entry for entry in load_luxian_0609_phase_scope()}

    withheld_ids = ("LX0609-03-01-02", "LX0609-03-01-03", "LX0609-04-02-07")
    for rule_id in withheld_ids:
        assert entries[rule_id].phase_status == "pending_definition"
        assert (
            entries[rule_id].pending_reason_code
            == "consultation_source_document_unavailable_customer_scope"
        )
        result = build_luxian_0609_pending_definition_result(rule_id)
        assert result["status"] == "not_executed"
        assert result["is_compliant"] is None
        assert result["facts"] == {}
        assert result["evidence"] == []
        assert "请会诊执行记录" in result["findings"]
        assert "LX0609-03-01-04" not in result["suggestion"]

    restored_ids = ("LX0609-03-01-01", "LX0609-03-01-04")
    executable, withheld = partition_luxian_0609_rule_scope(
        (*restored_ids, *withheld_ids)
    )
    assert executable == restored_ids
    assert withheld == withheld_ids


def test_customer_delivery_excludes_registration_only_handbook_rules() -> None:
    delivery = get_luxian_0609_customer_delivery_rule_ids()
    executable, withheld = get_luxian_0609_customer_execution_scope()

    raw_rules = _raw_master()["rules"]
    assert LUXIAN_0609_CUSTOMER_EXCLUDED_RULE_IDS == _CUSTOMER_EXCLUDED_IDS
    expected_delivery = tuple(
        raw["rule_id"] for raw in raw_rules
        if raw["implementation_status"] == "active"
        and raw["rule_id"] not in _CUSTOMER_EXCLUDED_IDS
    )
    assert delivery == expected_delivery
    assert executable == tuple(
        raw["rule_id"] for raw in raw_rules
        if raw["rule_id"] in expected_delivery
        and raw.get("phase_status", "phase_1_target") == "phase_1_target"
    )
    assert withheld == tuple(
        raw["rule_id"] for raw in raw_rules
        if raw["rule_id"] in expected_delivery
        and raw.get("phase_status", "phase_1_target") != "phase_1_target"
    )
    assert delivery and executable and withheld
    assert len(set(delivery)) == len(delivery)
    assert "LX0609-04-04-01" in withheld
    assert {"LX0609-03-01-02", "LX0609-03-01-03", "LX0609-04-02-07", "LX0609-12-02-01"}.issubset(withheld)
    assert {
        "LX0609-03-01-01", "LX0609-03-01-04",
        "LX0609-04-01-03", "LX0609-04-01-04", "LX0609-04-01-05",
        "LX0609-04-05-01", "LX0609-04-05-02",
        "LX0609-04-02-01", "LX0609-04-05-03", "LX0609-04-01-01",
    }.issubset(executable)
    assert "LX0609-06-03-01" not in delivery
    assert "LX0609-06-01-01" in executable
    with pytest.raises(ValueError, match="invalid LX0609 customer rule id"):
        partition_luxian_0609_rule_scope(("LX0609-06-03-01",))
    with pytest.raises(ValueError, match="not an LX0609 pending definition"):
        build_luxian_0609_pending_definition_result("LX0609-06-01-01")
    result = build_luxian_0609_pending_definition_result("LX0609-04-04-01")
    assert result["status"] == "not_executed"
    assert result["is_compliant"] is None
    assert "数据源暂不可用" in result["findings"]
    assert "不要求据此补写" in result["suggestion"]
    assert set(executable).isdisjoint(withheld)
    assert set(executable) | set(withheld) == set(delivery)
    catalog_ids = {str(item["rule_id"]) for item in load_luxian_0609_rules()}
    assert _CUSTOMER_EXCLUDED_IDS.issubset(catalog_ids)
    assert set(delivery) == catalog_ids - _CUSTOMER_EXCLUDED_IDS


def test_acceptance_only_registration_is_separate_from_phase_and_customer_selection() -> None:
    """验收元数据出现在选项中，不表示普通业务复检已获发布。"""
    raw_rules = _raw_master()["rules"]
    acceptance_ids = {
        raw["rule_id"] for raw in raw_rules if raw.get("release_scope") == "acceptance_only"
    }
    assert acceptance_ids == _ACCEPTANCE_ONLY_IDS
    entries = {entry.rule_id: entry for entry in load_luxian_0609_rule_master()}
    assert {rule_id for rule_id, entry in entries.items() if entry.release_scope == "acceptance_only"} == acceptance_ids
    assert all(entries[rule_id].implementation_status == "active" for rule_id in acceptance_ids)
    assert all(entries[rule_id].phase_status == "phase_1_target" for rule_id in acceptance_ids)
    assert acceptance_ids.isdisjoint(_CUSTOMER_EXCLUDED_IDS)
    assert acceptance_ids.issubset(get_luxian_0609_customer_delivery_rule_ids())
    for rule_id in _PROMOTED_SURGERY_IDS:
        assert entries[rule_id].release_scope == "default"
        assert entries[rule_id].implementation_status == "active"
        assert entries[rule_id].phase_status == "phase_1_target"
    assert _PROMOTED_SURGERY_IDS.isdisjoint(_CUSTOMER_EXCLUDED_IDS)
    assert _PROMOTED_SURGERY_IDS.issubset(get_luxian_0609_customer_delivery_rule_ids())


def test_phase_scope_fails_closed_for_partial_rule_until_criterion_projection_exists(
    monkeypatch,
) -> None:
    entries = (
        Luxian0609PhaseScopeEntry(
            rule_id="LX0609-01-01-01",
            phase_status="phase_1_target",
            catalog_registered=True,
            definition_version="v-test",
        ),
        Luxian0609PhaseScopeEntry(
            rule_id="LX0609-01-02-01",
            phase_status="phase_1_partial",
            catalog_registered=True,
            definition_version="v-test",
            active_criteria=("criterion_ready",),
            pending_criteria=("criterion_pending",),
        ),
        Luxian0609PhaseScopeEntry(
            rule_id="LX0609-04-02-01",
            phase_status="pending_definition",
            catalog_registered=True,
            definition_version="v-test",
            pending_reason_code="pending_contract",
        ),
    )
    monkeypatch.setattr(
        "app.services.luxian_0609.phase_scope.load_luxian_0609_phase_scope",
        lambda: entries,
    )

    executable, withheld = partition_luxian_0609_rule_scope(
        ("LX0609-04-02-01", "LX0609-01-02-01", "LX0609-01-01-01")
    )

    assert executable == ("LX0609-01-01-01",)
    assert withheld == ("LX0609-01-02-01", "LX0609-04-02-01")


def test_pending_definition_result_supports_frozen_reason_and_safe_fallback_after_catalog_upgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frozen = freeze_luxian_0609_paused_rule_reasons(
        ("LX0609-07-04-02", "LX0609-03-01-02", "LX0609-12-01-01")
    )
    assert frozen == {
        "LX0609-07-04-02": "charging_source_unavailable_customer_scope",
        "LX0609-03-01-02": "consultation_source_document_unavailable_customer_scope",
    }

    upgraded_entries = tuple(
        Luxian0609PhaseScopeEntry(
            rule_id=entry.rule_id,
            phase_status="phase_1_target",
            catalog_registered=entry.catalog_registered,
            definition_version=entry.definition_version,
        )
        if entry.rule_id == "LX0609-07-04-02"
        else entry
        for entry in load_luxian_0609_phase_scope()
    )
    monkeypatch.setattr(
        "app.services.luxian_0609.phase_scope.load_luxian_0609_phase_scope",
        lambda: upgraded_entries,
    )

    # 建单后目录启用该规则，但冻结原因仍能生成合法 not_executed 结果。
    frozen_result = build_luxian_0609_pending_definition_result(
        "LX0609-07-04-02",
        pending_reason_code=frozen["LX0609-07-04-02"],
    )
    assert frozen_result["status"] == "not_executed"
    assert frozen_result["reason_code"] == "policy_definition_pending"
    assert frozen_result["is_compliant"] is None
    assert frozen_result["evidence"] == []
    assert (
        frozen_result["metadata"]["pending_reason_code"]
        == "charging_source_unavailable_customer_scope"
    )
    assert "frozen_pending_reason_missing" not in frozen_result["metadata"]

    # 未传冻结原因且未允许旧任务兜底时，仍严格拒绝已启用规则。
    with pytest.raises(ValueError, match="not an LX0609 pending definition"):
        build_luxian_0609_pending_definition_result("LX0609-07-04-02")

    # 历史旧任务缺失冻结原因元数据时，仅该规则失败关闭为 not_executed。
    fallback_result = build_luxian_0609_pending_definition_result(
        "LX0609-07-04-02",
        allow_missing_frozen_reason=True,
    )
    assert fallback_result["status"] == "not_executed"
    assert fallback_result["reason_code"] == "policy_definition_pending"
    assert fallback_result["is_compliant"] is None
    assert fallback_result["evidence"] == []
    assert (
        fallback_result["metadata"]["pending_reason_code"]
        == FROZEN_PENDING_REASON_MISSING_CODE
    )
    assert fallback_result["metadata"]["frozen_pending_reason_missing"] is True
    assert "不参与正式结论" in fallback_result["findings"]

    # 未注册规则即使允许兜底或传入冻结原因也必须拒绝。
    with pytest.raises(ValueError, match="not an LX0609 pending definition"):
        build_luxian_0609_pending_definition_result(
            "LX0609-06-03-01",
            pending_reason_code="synthetic_reason",
            allow_missing_frozen_reason=True,
        )

    # 已有冻结原因在升级后重试/规范化时保持原值，非法项被忽略。
    assert normalize_luxian_0609_paused_rule_reasons(
        {" lx0609-07-04-02 ": " charging_source_unavailable_customer_scope ", "bad": None, "": "x"}
    ) == {"LX0609-07-04-02": "charging_source_unavailable_customer_scope"}
    assert freeze_luxian_0609_paused_rule_reasons(
        ("LX0609-07-04-02",),
        existing_reasons=frozen,
    ) == {"LX0609-07-04-02": "charging_source_unavailable_customer_scope"}
