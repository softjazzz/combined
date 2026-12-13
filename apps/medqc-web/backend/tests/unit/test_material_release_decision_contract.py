"""新任务仅使用已绑定的材料，旧任务兼容性单独对照。"""

from dataclasses import replace

import pytest

from app.services.automatic_material_scope import describe_source
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_executor_customer_display_facts,
)
from app.services.luxian_0609.decision_model import ApplicabilityState, EvidenceState, QcDirection
from app.services.material_review_poc import material_review
from test_luxian_0609_applicability_receipt import _case, _reduce


@pytest.mark.parametrize("scope", [None, describe_source([], [])])
def test_zero_rows_are_not_proof_of_absence(scope, monkeypatch):
    snapshot, store, decision = _case(scope=scope)
    if scope is None:
        assert _reduce(snapshot, store, decision).final_state.value == "not_applicable"

    def duplicate_guard(*args, **kwargs):
        pytest.fail("不适用判定不得再走第二次通用门控")

    monkeypatch.setattr("app.services.automatic_material_scope.guard_decision", duplicate_guard)
    with material_review():
        result = _reduce(snapshot, store, decision)
    assert result.final_state.value == "data_gap"
    assert result.reason_code == "source_empty"


@pytest.mark.parametrize("scope", [None, describe_source([], [{}])])
def test_defect_requires_actual_bound_document_even_without_scope(scope):
    snapshot, store, decision = _case("available", scope=scope)
    defect = replace(decision, applicability=ApplicabilityState.APPLICABLE,
                     qc_direction=QcDirection.DEFECT, reason_code="requirement_violated",
                     fact_refs=tuple(snapshot.document_refs))
    with material_review():
        absent = _reduce(snapshot, store, defect)
        proven = _reduce(snapshot, store, replace(defect, positive_document_refs=defect.fact_refs))
    assert absent.final_state.value == "data_gap"
    assert proven.final_state.value == "non_compliant"


@pytest.mark.parametrize("state,completeness,status,reason", [
    ("empty", "complete", "data_gap", "required_field_missing"),
    ("error", "unproven", "technical_error", "source_query_error"),
    ("unavailable", "unproven", "data_gap", "source_unavailable"),
    ("available", "truncated", "data_gap", "source_truncated"),
])
def test_query_failure_and_missing_field_are_distinct(state, completeness, status, reason):
    snapshot, store, decision = _case(state, completeness, describe_source([], []))
    gap = replace(decision, applicability=ApplicabilityState.UNKNOWN,
                  evidence_state=EvidenceState.DATA_GAP, reason_code="required_field_missing")
    with material_review():
        result = _reduce(snapshot, store, gap)
    assert (result.final_state.value, result.reason_code) == (status, reason)


def test_invalid_display_contract_does_not_invent_model_failure_or_publish_accusation():
    with material_review():
        result, handled = finalize_luxian_0609_executor_customer_display_facts(
            result={"rule_id": "LX0609-03-01-03", "status": "non_compliant",
                    "reason_code": "requirement_violated", "customer_conclusion": "合成指控",
                    "customer_suggestion": "合成整改建议"},
            raw_facts={"unknown": "合成非法输入"},
        )
    assert handled
    assert result["status"] == "technical_error"
    assert result["reason_code"] == "customer_result_contract_violation"
    assert "customer_conclusion" not in result
    assert "customer_suggestion" not in result
