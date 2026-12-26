"""MEDQC-DEATH-RULES-PAUSE-01 regression suite.

Verifies temporary pausing of the 4 formal death-related QC rules via the
canonical ``phase_status="pending_definition"`` mechanism:
- LX0609-04-02-06 死亡患者无死亡记录
- LX0609-04-02-08 死亡时间缺失
- LX0609-04-02-09 死亡后24小时内完成死亡记录
- LX0609-09-02-01 死亡后7天未书写死亡病历讨论记录
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from app.routers import qc_sample_pools
from app.services.luxian_0609 import execution
from app.services.luxian_0609.native_package import (
    EXTENDED_DOCUMENT_RULE_IDS,
    build_luxian_0609_package_plan,
    load_luxian_0609_dependency_inventory,
)
from app.services.luxian_0609.phase_scope import (
    build_luxian_0609_pending_definition_result,
    freeze_luxian_0609_paused_rule_reasons,
    frozen_luxian_0609_delivery_scope,
    get_luxian_0609_acceptance_only_rule_ids,
    get_luxian_0609_phase_scope,
    partition_luxian_0609_rule_scope,
)
from app.services.luxian_0609.remediation_copy_registry import (
    ALL_REMEDIATION_COPY_SPECS,
    REMEDIATION_COPY_RULE_IDS,
    _PAUSED_REMEDIATION_COPY_SPECS,
    default_enabled_luxian_0609_rule_ids,
    validate_remediation_copy_registry_against_rule_master,
)
from app.services.luxian_0609.remediation_copy_service import build_remediation_copy_payload
from app.services.luxian_0609.rule_contracts import load_luxian_0609_rule_contracts
from app.services.luxian_0609.rule_decision_settings import RULE_DECISION_ROLLOUT_GROUPS
from app.services.luxian_0609_rule_catalog import (
    attach_luxian_0609_customer_policy,
    get_luxian_0609_rule,
    load_luxian_0609_rules,
)
from app.services.luxian_0609_rule_master import get_luxian_0609_rule_master_entry
from app.services.qc_rule_sets import get_sichuan_rule_set
from app.services.qc_workspace.canonical_result_store import (
    canonical_envelope_items_are_consistent,
    envelope_item_from_rule_result,
)
from app.services.qc_workspace.case_ledger import saved_record_counts
from app.services.sample_validation_rule_sets import (
    get_luxian_0609_customer_delivery_rule_ids,
    get_luxian_0609_customer_execution_scope,
)
from app.services.scoring_service import score_result


PAUSED_DEATH_RULE_IDS = (
    "LX0609-04-02-06",
    "LX0609-04-02-08",
    "LX0609-04-02-09",
    "LX0609-09-02-01",
)
EXPECTED_REASON_CODE = "death_quality_control_paused_current_release"


def _default_delivery_scope() -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    acceptance_only = get_luxian_0609_acceptance_only_rule_ids()
    default_delivery = tuple(
        rule_id
        for rule_id in get_luxian_0609_customer_delivery_rule_ids()
        if rule_id not in acceptance_only
    )
    active, paused = partition_luxian_0609_rule_scope(default_delivery)
    return default_delivery, active, paused


def test_counts_are_48_active_35_paused_83_total_across_catalog_and_rule_sets() -> None:
    default_delivery, active, paused = _default_delivery_scope()
    assert len(default_delivery) == 83
    assert len(active) == 48
    assert len(paused) == 35
    assert set(active).isdisjoint(paused)
    assert set(active) | set(paused) == set(default_delivery)

    assert set(PAUSED_DEATH_RULE_IDS).issubset(paused)
    assert set(PAUSED_DEATH_RULE_IDS).isdisjoint(active)
    assert set(PAUSED_DEATH_RULE_IDS).issubset(
        qc_sample_pools._LUXIAN_0609_PAUSED_CUSTOMER_RULE_IDS
    )

    assert default_enabled_luxian_0609_rule_ids() == frozenset(active)
    exec_all, withheld_all = get_luxian_0609_customer_execution_scope()
    assert len(exec_all) == 50  # 48 default + 2 acceptance_only
    assert len(withheld_all) == 35
    assert set(PAUSED_DEATH_RULE_IDS).issubset(withheld_all)

    rule_set_payload = get_sichuan_rule_set("luxian_0609_qc_v1").to_dict()
    assert rule_set_payload["customer_rule_count"] == 85
    assert rule_set_payload["execution_rule_count"] == 50
    assert rule_set_payload["withheld_rule_count"] == 35
    assert set(PAUSED_DEATH_RULE_IDS).issubset(rule_set_payload["withheld_rule_ids"])
    assert set(PAUSED_DEATH_RULE_IDS).isdisjoint(rule_set_payload["execution_rule_ids"])

    # API rule catalog projects phase_status=pending_definition & engine_judgment.withheld=True
    projected_by_id = {
        item["rule_id"]: item
        for item in attach_luxian_0609_customer_policy(load_luxian_0609_rules())
    }
    for rule_id in PAUSED_DEATH_RULE_IDS:
        item = projected_by_id[rule_id]
        assert item["phase_status"] == "pending_definition"
        assert item["pending_reason_code"] == EXPECTED_REASON_CODE
        assert item["pending_definition_note"]
        assert item["engine_judgment"]["withheld"] is True


def test_remediation_copy_and_frontend_counts_stay_aligned_at_48() -> None:
    validate_remediation_copy_registry_against_rule_master()
    assert len(ALL_REMEDIATION_COPY_SPECS) == 48
    assert len(REMEDIATION_COPY_RULE_IDS) == 48
    assert REMEDIATION_COPY_RULE_IDS.isdisjoint(PAUSED_DEATH_RULE_IDS)

    for rule_id in PAUSED_DEATH_RULE_IDS:
        payload = build_remediation_copy_payload(
            item={"rule_id": rule_id, "status": "not_executed", "reason_code": "policy_definition_pending"}
        )
        assert payload["available"] is False
        assert payload["can_copy"] is False

    frontend_root = Path(__file__).resolve().parents[3] / "src" / "views" / "workstation-v4" / "components" / "qc"
    toggle_text = (frontend_root / "QcRemediationCopyToggle.vue").read_text(encoding="utf-8")
    assert "48 条启用规则" in toggle_text
    assert "52 条启用规则" not in toggle_text

    model_text = (frontend_root / "remediationCopyModel.ts").read_text(encoding="utf-8")
    group_blocks = re.findall(
        r"export const GROUP_[ABCD]_RULE_IDS\s*=\s*\[(.*?)\]\s*as const",
        model_text,
        flags=re.DOTALL,
    )
    frontend_active_ids = frozenset(
        rid
        for block in group_blocks
        for rid in re.findall(r"'(LX0609-\d{2}-\d{2}-\d{2})'", block)
    )
    assert len(frontend_active_ids) == 48
    assert frontend_active_ids == REMEDIATION_COPY_RULE_IDS


def test_death_rules_emit_not_executed_with_zero_llm_and_zero_material_reads(monkeypatch) -> None:
    default_delivery, active, paused = _default_delivery_scope()

    # Package planner: full 83-rule default scope -> 48 executable, 35 not_executed
    full_plan = build_luxian_0609_package_plan(
        inventory=load_luxian_0609_dependency_inventory(),
        selected_rule_ids=default_delivery,
        native_sync_enabled=True,
        native_mdt_enabled=True,
        native_extended_document_enabled=True,
        native_basic_timeliness_enabled=True,
        native_consultation_enabled=True,
        native_consultation_execution_link_enabled=True,
        native_exam_lab_enabled=True,
        native_transfusion_enabled=True,
        native_tumor_pathology_enabled=True,
        native_course_quality_enabled=True,
        native_surgery_gate_enabled=True,
        native_surgery_document_enabled=True,
        native_surgery_document_029_enabled=True,
    )
    assert len(full_plan.executable_rule_ids) == 48
    assert len(full_plan.not_executed_rule_ids) == 35
    assert set(PAUSED_DEATH_RULE_IDS).issubset(full_plan.not_executed_rule_ids)
    assert set(PAUSED_DEATH_RULE_IDS).isdisjoint(full_plan.executable_rule_ids)
    planned_batch_rules = {
        rid for _, batch_rids in full_plan.native_executor_batches for rid in batch_rids
    }
    assert set(PAUSED_DEATH_RULE_IDS).isdisjoint(planned_batch_rules)

    # Single-record execution entry: requesting the 4 death rules must touch neither material nor LLM
    def forbidden(*_args, **_kwargs):
        pytest.fail("Paused death rules must never read materials or invoke LLM/executors")

    monkeypatch.setattr(execution, "build_luxian_0609_evidence_snapshot", forbidden)
    monkeypatch.setattr(execution, "build_luxian_0609_evidence_read_session", forbidden)
    values = {name: True for name, _ in RULE_DECISION_ROLLOUT_GROUPS if name}
    values.update(
        LUXIAN_0609_CUSTOMER_AGGREGATION_ENABLED=True,
        LUXIAN_0609_TRIGGER_GATE_ENABLED=False,
        LUXIAN_0609_EVIDENCE_FORMATTER_ENABLED=False,
        LUXIAN_0609_UNIFIED_ENGINE_ENABLED=True,
        LUXIAN_0609_EVIDENCE_SNAPSHOT_SIDECAR_ENABLED=True,
    )

    class _ForbidLlmClient:
        async def __call__(self, *_args, **_kwargs):
            pytest.fail("Paused death rules must never call LLM")

        async def chat_completion(self, *_args, **_kwargs):
            pytest.fail("Paused death rules must never call LLM")

        async def complete(self, *_args, **_kwargs):
            pytest.fail("Paused death rules must never call LLM")

        async def generate(self, *_args, **_kwargs):
            pytest.fail("Paused death rules must never call LLM")

    executable, context = asyncio.run(
        execution.prepare_luxian_0609_execution(
            rule_set_key="luxian_0609_qc_v1",
            prepared_rules=[],
            visit_id="synthetic-death-pause-visit",
            institute_id="synthetic-institute",
            patient_id="synthetic-patient",
            medical_text="",
            evidence_payload=None,
            llm_client=_ForbidLlmClient(),
            settings=SimpleNamespace(**values),
            selected_customer_rule_ids=PAUSED_DEATH_RULE_IDS,
        )
    )
    assert executable == []
    assert context.package_plan.executable_rule_ids == ()
    assert context.package_plan.native_executor_batches == ()
    assert context.native_llm_call_count == 0
    assert context.evidence_snapshot is None

    result = execution.aggregate_luxian_0609_orchestrated_results(
        orchestrated={"results": []},
        context=context,
        visit_id="synthetic-death-pause-visit",
        model_name="unused",
        evidence_payload=None,
    )
    items_by_id = {item["rule_id"]: item for item in result["results"]}
    assert set(items_by_id) == set(PAUSED_DEATH_RULE_IDS)
    for rule_id in PAUSED_DEATH_RULE_IDS:
        item = items_by_id[rule_id]
        assert item["status"] == "not_executed"
        assert item["result_status"] == "not_executed"
        assert item["display_status"] == "not_executed"
        assert item["reason_code"] == "policy_definition_pending"
        assert item["is_compliant"] is None
        assert item["evidence"] == []
        assert item["metadata"]["pending_reason_code"] == EXPECTED_REASON_CODE

    frozen_reasons = freeze_luxian_0609_paused_rule_reasons(paused)
    for rule_id in PAUSED_DEATH_RULE_IDS:
        assert frozen_reasons[rule_id] == EXPECTED_REASON_CODE


def test_death_rules_do_not_enter_scoring_or_effective_execution_statistics() -> None:
    default_delivery, active, paused = _default_delivery_scope()

    items = [
        {
            "rule_id": rule_id,
            "rule_code": rule_id,
            "status": "compliant",
            "result_status": "compliant",
            "display_status": "compliant",
            "is_compliant": True,
        }
        for rule_id in active
    ] + [build_luxian_0609_pending_definition_result(rule_id) for rule_id in paused]

    # Even if a scoring standard has death rules configured as high-deduction veto/critical items,
    # paused rules are outside included_rule_ids (the 48 active rules) and must not affect score or grade.
    standard = {
        "id": "std-death-pause-check",
        "updated_at": "2026-12-26T00:00:00Z",
        "base_score": 100,
        "veto_grade": "丙级",
        "groups": [
            {"group_name": "死亡文书", "max_deduction": 40},
            {"group_name": "基础病历", "max_deduction": 60},
        ],
        "grade_bands": [
            {"name": "甲级", "min_score": 90, "max_score": 100},
            {"name": "乙级", "min_score": 75, "max_score": 90},
            {"name": "丙级", "min_score": 0, "max_score": 75},
        ],
        "items": [
            {
                "rule_id": rule_id,
                "enabled": True,
                "group_name": "死亡文书",
                "deduction": 10,
                "is_veto": True,
                "is_critical": True,
                "department_scope_mode": "all",
                "department_refs": [],
            }
            for rule_id in PAUSED_DEATH_RULE_IDS
        ]
        + [
            {
                "rule_id": active[0],
                "enabled": True,
                "group_name": "基础病历",
                "deduction": 5,
                "is_veto": False,
                "is_critical": False,
                "department_scope_mode": "all",
                "department_refs": [],
            }
        ],
    }

    scored = score_result(items, standard, included_rule_ids=active)
    assert scored["score"] == 100.0
    assert scored["grade"] == "甲级"
    assert scored["veto_hit"] is False
    assert scored["deductions"] == []
    assert scored["formal_included_count"] == 48
    assert scored["evaluable_denominator"] == 48
    assert scored["evaluable_numerator"] == 48
    assert scored["evaluable_coverage"] == 1.0
    assert scored["not_executed_count"] == 0
    assert scored["unevaluated_critical_rule_ids"] == []
    assert scored["grade_withheld"] is False

    counts = saved_record_counts(
        items,
        scope=default_delivery,
        filters={"rule_ids": list(active), "paused_customer_rule_ids": list(paused)},
    )
    assert counts == {
        "execution_rule_count": 48,
        "executable_result_count": 48,
        "paused_placeholder_count": 35,
    }


def test_death_rules_remain_reversible_and_historical_results_stay_intact() -> None:
    # 1. Reversibility: master entries, catalog wrappers, contracts, native executors, and copy specs are preserved
    contracts_by_id = {c.rule_id: c for c in load_luxian_0609_rule_contracts()}
    paused_copy_spec_ids = {s.rule_id for s in _PAUSED_REMEDIATION_COPY_SPECS}
    for rule_id in PAUSED_DEATH_RULE_IDS:
        master_entry = get_luxian_0609_rule_master_entry(rule_id)
        assert master_entry is not None
        assert master_entry.implementation_status == "active"
        assert master_entry.phase_status == "pending_definition"
        assert master_entry.pending_reason_code == EXPECTED_REASON_CODE
        assert get_luxian_0609_rule(rule_id) is not None
        assert rule_id in contracts_by_id
        assert rule_id in EXTENDED_DOCUMENT_RULE_IDS
        assert rule_id in paused_copy_spec_ids
        assert get_luxian_0609_phase_scope(rule_id).catalog_registered is True

    # 2. Historical stored results for all 4 death rules remain readable without rewriting conclusions
    for rule_id in PAUSED_DEATH_RULE_IDS:
        for status, is_compliant in (("compliant", True), ("non_compliant", False)):
            saved = {
                "rule_id": rule_id,
                "rule_code": rule_id,
                "status": status,
                "result_status": status,
                "display_status": status,
                "is_compliant": is_compliant,
                "reason_code": "historical_death_rule_reason",
                "conclusion": "历史任务冻结死亡规则结论",
                "suggestion": "历史任务冻结死亡规则建议",
                "evidence": [],
            }
            assert canonical_envelope_items_are_consistent([saved]) is True
            projected = envelope_item_from_rule_result(saved, hmac_key="synthetic-death-pause-key")
            assert projected["status"] == status
            assert projected["is_compliant"] is is_compliant
            assert projected["conclusion"] == "历史任务冻结死亡规则结论"
            assert projected["suggestion"] == "历史任务冻结死亡规则建议"

    # 3. Historical frozen task scope (old 52 active / 31 paused) is never rewritten by current 48/35 catalog
    default_delivery, active_48, paused_35 = _default_delivery_scope()
    old_active_52 = [*active_48, *PAUSED_DEATH_RULE_IDS]
    old_paused_31 = [rid for rid in paused_35 if rid not in PAUSED_DEATH_RULE_IDS]
    assert len(old_active_52) == 52
    assert len(old_paused_31) == 31
    old_filters = {
        "rule_ids": old_active_52,
        "paused_customer_rule_ids": old_paused_31,
    }
    assert set(frozen_luxian_0609_delivery_scope(old_filters)) == set(default_delivery)
    old_items = [
        {"rule_id": rid, "status": "compliant"} for rid in old_active_52
    ] + [
        {"rule_id": rid, "status": "not_executed"} for rid in old_paused_31
    ]
    assert saved_record_counts(old_items, scope=default_delivery, filters=old_filters) == {
        "execution_rule_count": 52,
        "executable_result_count": 52,
        "paused_placeholder_count": 31,
    }
