"""新任务仅使用已绑定的材料，旧任务兼容性单独对照。"""

from dataclasses import replace

import pytest

from app.services.automatic_material_scope import describe_source
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_executor_customer_display_facts,
)
from app.services.luxian_0609.decision_model import ApplicabilityState, EvidenceState, QcDirection
from app.services.material_review import material_review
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


def test_new_gap_explanation_does_not_attribute_absence_to_sync_or_change_history():
    from app.services.luxian_0609.canonical_result_finalizer import finalize_luxian_0609_canonical_result as finalize

    result = dict(rule_id="LX0609-12-01-01", status="data_gap", reason_code="source_readiness_unproven",
                  data_gap_details={"required_document_types": ["入院记录", "首次病程记录"]})
    old = finalize(result)
    with material_review():
        current = finalize(result)
        assert "同步" not in current["customer_message"]
        assert "入院记录" in current["customer_message"]
        assert current["data_gap_details"]["reason_label"] == "本次材料不足以确认"
        assert finalize(old) == old
    assert finalize(current) == current
    assert current["status"] == old["status"] == "data_gap"


def test_bound_defect_does_not_visit_legacy_coverage(monkeypatch):
    """已经绑定具体文书的独立缺陷不应再扫描备用表。"""
    snapshot, store, decision = _case("available", scope=describe_source([], [{}]))
    refs = tuple(snapshot.document_refs)
    defect = replace(
        decision, applicability=ApplicabilityState.APPLICABLE, qc_direction=QcDirection.DEFECT,
        reason_code="requirement_violated", fact_refs=refs, positive_document_refs=refs,
    )

    def forbidden(*args, **kwargs):
        pytest.fail("独立文书判定不应读取历史覆盖标签")

    monkeypatch.setattr("app.services.automatic_material_scope.bound_scope", forbidden)
    with material_review():
        assert _reduce(snapshot, store, defect).final_state.value == "non_compliant"


def test_observed_report_reader_needs_query_result_only(monkeypatch):
    from app.services.luxian_0609.handbook_exam_lab import _read_source

    snapshot, store, _ = _case("available")
    key = snapshot.observations[0].source_key

    def forbidden(*args, **kwargs):
        pytest.fail("读已见文书不应先判断能否断言未发生")

    monkeypatch.setattr(type(store), "permits_absence", forbidden)
    with material_review():
        result = _read_source(snapshot, store, key)
    assert result.query_complete and len(result.rows) == 1


@pytest.mark.parametrize("content,expected", [
    ('<think>{}</think>{"is_compliant":false}', False),
    ('{"is_compliant":true}', True),
    ('{"is_compliant":"false"}', None),
    ('{"is_compliant":1}', None),
    ('{"is_compliant":', None),
])
def test_common_model_response_requires_json_boolean(content, expected):
    from app.services.luxian_0609.model_io import parse_is_compliant

    assert parse_is_compliant({"choices": [{"message": {"content": content}}]}) is expected
    assert parse_is_compliant({"text": content}) is expected
