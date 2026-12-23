from __future__ import annotations

from types import SimpleNamespace
from datetime import datetime, timezone

import pytest

from app.services.luxian_0609 import execution as luxian_execution
from app.services.luxian_0609 import native_basic_timeliness as basic_timeliness
from app.services.luxian_0609 import source_evidence_reader
from app.services.luxian_0609.native_basic_timeliness import (
    BASIC_TIMELINESS_RULE_IDS,
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.evidence_material import build_material_document_refs
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_reducer import CustomerFinalState
from app.services.luxian_0609.decision_model import QcDirection
from app.services.luxian_0609.source_evidence_reader import (
    SourceEvidenceQueryError,
    SourceEvidenceUnavailable,
)
from app.services.luxian_0609_programmatic_rules import (
    evaluate_luxian_0609_programmatic_rules,
)
from app.services.luxian_0609_rule_catalog import load_luxian_0609_rules
from app.services.luxian_0609_result_aggregator import aggregate_luxian_0609_results
from app.services import sample_programmatic_evidence as programmatic_evidence
from app.services.qc_workspace.canonical_result_store import validated_customer_explanation


_LEGACY_RULE_IDS = ("SC-002", "CL-081", "SC-021", "SC-054", "SC-048", "SC-049", "CL-080")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("completion", "expected"),
    [
        (datetime(2026, 10, 5, 1, tzinfo=timezone.utc), CustomerFinalState.COMPLIANT),
        ("2026-10-06T00:00:00Z", CustomerFinalState.COMPLIANT),
        ("2026-10-06T00:00:01Z", CustomerFinalState.NON_COMPLIANT),
    ],
)
def test_001_pg_timezone_completion_keeps_actual_elapsed_boundary(completion, expected):
    session = _typed_basic_session(
        {
            "inpat_registration": [{"admission_datetime": "2026-10-05 08:00:00"}],
            "admission_record": [{
                "document_id": "timezone-admission",
                "record_time": None,
                "record_datetime": completion,
                "submit_datetime": "2026-10-05 09:00:00",
                "record_content": "工程合成病例，一般情况良好，无特殊不适。",
            }],
        },
        selected_rule_ids=("LX0609-01-01-01",),
        evaluation_as_of_date="2026-10-07",
    )
    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))
    assert reduced[0].final_state is expected
    assert getattr(execution, "llm_call_count", 0) == 0


def _typed_basic_session(
    rows_by_source: dict[str, list[dict]],
    *,
    selected_rule_ids: tuple[str, ...] = (
        "LX0609-01-01-01",
        "LX0609-02-01-01",
        "LX0609-02-01-02",
    ),
    failures: dict[str, Exception] | None = None,
    truncated_sources: frozenset[str] = frozenset(),
    evaluation_as_of_date: str | None = "2026-07-16",
):
    def read(**kwargs):
        source_key = kwargs["source_key"]
        if failures and source_key in failures:
            raise failures[source_key]
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows_by_source.get(source_key, []),
            truncated=source_key in truncated_sources,
            limit_rows=50,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=selected_rule_ids,
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-07-16T12:00:00+08:00",
        evaluation_as_of_date=evaluation_as_of_date,
        row_reader=read,
        additional_source_keys=(
            "admission_record",
            "inpat_registration",
            "daily_course_record",
            "first_course_record",
            source_evidence_reader.CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY,
            "rescue_record",
            "senior_course_record",
        ),
    )


@pytest.mark.unit
def test_004_complete_empty_rescue_records_and_orders_are_not_applicable() -> None:
    session = _typed_basic_session(
        {"rescue_record": []},
        selected_rule_ids=("LX0609-09-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))
    canonical = aggregate_luxian_0609_results(
        wrapper_rules=_rules("LX0609-09-01-01"),
        execution_results=[],
        reduced_decisions=reduced,
        customer_display_facts=execution.customer_display_facts,
        # 正式链路携带冻结快照；不适用结果据此生成审计回执。
        audit_context={"evidence_snapshot": session.snapshot, "evidence_materials": session.materials},
        format_evidence=False,
    )[0]

    assert execution.results == ()
    assert reduced[0].final_state is CustomerFinalState.NOT_APPLICABLE
    assert reduced[0].reason_code == "trigger_absent_complete"
    assert canonical["status"] == canonical["result_status"] == "not_applicable"
    assert canonical["reason_code"] == "trigger_absent_complete"
    assert getattr(execution, "llm_call_count", 0) == 0
    assert getattr(execution, "total_tokens", 0) == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rule_id", "evaluation_as_of_date"),
    [
        ("LX0609-01-01-01", "2026-06-02"),
        ("LX0609-01-02-01", "2026-06-01"),
        ("LX0609-02-01-01", "2026-06-03"),
        ("LX0609-02-01-02", "2026-06-04"),
    ],
)
def test_missing_timeliness_document_before_maturity_is_not_non_compliant(
    rule_id: str,
    evaluation_as_of_date: str,
):
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
        },
        selected_rule_ids=(rule_id,),
        evaluation_as_of_date=evaluation_as_of_date,
    )

    _, reduced = _reduce_typed_basic(session, (rule_id,))

    expected_state = (
        CustomerFinalState.NOT_APPLICABLE
        if rule_id == "LX0609-02-01-02"
        else CustomerFinalState.DATA_GAP
    )
    assert reduced[0].final_state is expected_state
    assert reduced[0].reason_code == "evaluation_window_not_mature"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rule_id", "evaluation_as_of_date"),
    [
        ("LX0609-01-01-01", "2026-06-03"),
        ("LX0609-01-02-01", "2026-06-02"),
        ("LX0609-02-01-01", "2026-06-04"),
        ("LX0609-02-01-02", "2026-06-05"),
    ],
)
def test_missing_timeliness_document_after_maturity_is_defect(
    rule_id: str,
    evaluation_as_of_date: str,
):
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
        },
        selected_rule_ids=(rule_id,),
        evaluation_as_of_date=evaluation_as_of_date,
    )

    _, reduced = _reduce_typed_basic(session, (rule_id,))

    assert reduced[0].final_state is CustomerFinalState.NON_COMPLIANT
    assert reduced[0].reason_code == "required_document_missing"


@pytest.mark.unit
def test_001_empty_template_after_maturity_cannot_prove_missing_admission_record():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_id": "empty-template",
                    "document_title": "入院记录",
                    "record_time": "2026-06-01 10:00:00",
                    "chief_complaint": " ",
                    "history_of_present_illness": None,
                    "record_content": "入院记录\n记录时间：2026-06-01 10:00:00\n正文：",
                }
            ],
        },
        selected_rule_ids=("LX0609-01-01-01",),
        evaluation_as_of_date="2026-06-03",
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == "required_field_missing"
    assert execution.customer_display_facts == ()


@pytest.mark.unit
def test_001_empty_template_before_maturity_keeps_evaluation_window_open():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_id": "empty-template",
                    "record_time": "2026-06-01 10:00:00",
                    "record_content": "入院记录 记录时间 2026-06-01 10:00:00 正文",
                }
            ],
        },
        selected_rule_ids=("LX0609-01-01-01",),
        evaluation_as_of_date="2026-06-02",
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == "evaluation_window_not_mature"
    assert execution.customer_display_facts == ()


@pytest.mark.unit
@pytest.mark.parametrize(
    "placeholder_body",
    (
        "。",
        "-",
        "--",
        "无",
        "否",
        "无/否",
        "暂无",
        "无特殊",
        "未填",
        "未填写",
        "不详",
        "未知",
        "null",
        "none",
        "主诉：无；现病史：否",
    ),
)
def test_001_short_placeholder_body_is_not_a_substantive_admission_record(
    placeholder_body: str,
):
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_id": "placeholder-template",
                    "record_time": "2026-06-01 10:00:00",
                    "record_content": placeholder_body,
                }
            ],
        },
        selected_rule_ids=("LX0609-01-01-01",),
        evaluation_as_of_date="2026-06-03",
    )

    _, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == "required_field_missing"


@pytest.mark.unit
@pytest.mark.parametrize(
    "admission_row",
    (
        {"chief_complaint": "腹痛"},
        {"history_of_present_illness": "腹痛3天"},
    ),
)
def test_001_short_clinical_content_is_a_substantive_admission_record(
    admission_row: dict[str, str],
):
    """001只核对文书是否完成，不能把短但真实的临床内容当作空模板。"""

    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_id": "short-clinical-document",
                    "record_time": "2026-06-01 10:00:00",
                    **admission_row,
                }
            ],
        },
        selected_rule_ids=("LX0609-01-01-01",),
        evaluation_as_of_date="2026-06-03",
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert reduced[0].reason_code == "requirement_within_threshold"
    assert "source_document_id" not in dict(execution.customer_display_facts)["LX0609-01-01-01"]
    _assert_selected_document_ref(
        execution,
        session,
        rule_id="LX0609-01-01-01",
        source_key="admission_record",
        document_id="short-clinical-document",
    )


@pytest.mark.unit
def test_001_substantive_admission_record_without_authoritative_time_is_data_gap():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_id": "substantive-without-time",
                    "chief_complaint": "反复腹痛三天",
                }
            ],
        },
        selected_rule_ids=("LX0609-01-01-01",),
        evaluation_as_of_date="2026-06-03",
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == "authoritative_time_missing"
    assert execution.customer_display_facts == ()


@pytest.mark.unit
def test_001_ignores_earlier_empty_template_and_uses_substantive_document():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_id": "empty-template",
                    "record_time": "2026-06-01 09:00:00",
                    "record_content": "入院记录 记录时间 2026-06-01 09:00:00 正文",
                },
                {
                    "document_id": "substantive-document",
                    "record_time": "2026-06-01 10:00:00",
                    "history_of_present_illness": "患者反复腹痛三天后入院。",
                },
            ],
        },
        selected_rule_ids=("LX0609-01-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert reduced[0].reason_code == "requirement_within_threshold"
    facts = dict(execution.customer_display_facts)["LX0609-01-01-01"]
    assert facts["observed_time"] == "2026-06-01 10:00:00"
    assert "source_document_id" not in facts
    _assert_selected_document_ref(
        execution,
        session,
        rule_id="LX0609-01-01-01",
        source_key="admission_record",
        document_id="substantive-document",
    )


@pytest.mark.unit
def test_missing_timeliness_document_with_negative_evaluation_interval_fails_closed():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
        },
        selected_rule_ids=("LX0609-01-01-01",),
        evaluation_as_of_date="2026-05-31",
    )

    _, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.EVALUATION_UNKNOWN
    assert reduced[0].reason_code == "evidence_conflict"


def _settings(*, basic_enabled: bool) -> SimpleNamespace:
    return SimpleNamespace(
        LUXIAN_0609_CUSTOMER_AGGREGATION_ENABLED=True,
        LUXIAN_0609_TRIGGER_GATE_ENABLED=False,
        LUXIAN_0609_LLM_TRIGGER_GATE_ENABLED=False,
        LUXIAN_0609_EVIDENCE_FORMATTER_ENABLED=False,
        LUXIAN_0609_NATIVE_EXECUTION_ENABLED=False,
        LUXIAN_0609_NATIVE_BASIC_TIMELINESS_ENABLED=basic_enabled,
        LUXIAN_0609_NATIVE_MDT_040_ENABLED=False,
    )


def _rules(*rule_ids: str) -> list[dict]:
    selected = set(rule_ids)
    return [rule for rule in load_luxian_0609_rules() if rule["rule_id"] in selected]


def _private_course_rows(attending_time: str, senior_time: str) -> dict[str, list[dict]]:
    return {
        "daily_course_record": [
            {
                "document_id": "safe-attending-ref",
                "title": "主治医师首次查房记录",
                "authored_at": attending_time,
                "source_table": "daily_course_record",
            }
        ],
        "senior_course_record": [
            {
                "document_id": "safe-senior-ref",
                "title": "副主任医师首次查房记录",
                "authored_at": senior_time,
                "source_table": "senior_course_record",
            }
        ],
    }


def _reduce_typed_basic(
    session,
    rule_ids: tuple[str, ...] = (
        "LX0609-01-01-01",
        "LX0609-02-01-01",
        "LX0609-02-01-02",
    ),
):
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=rule_ids,
        decision_rule_ids=rule_ids,
        evidence_payload=None,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=rule_ids,
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    return execution, reduced


def _assert_selected_document_ref(
    execution,
    session,
    *,
    rule_id: str,
    source_key: str,
    document_id: str,
    identity_key: str = "document_id",
) -> None:
    """客户安全 facts 不携带 ID；所选材料仍由 decision fact_refs 精确绑定。"""

    rows = tuple(session.materials.rows(source_key))
    selected_refs = {
        reference
        for reference, row in zip(
            build_material_document_refs(source_key, rows), rows, strict=True
        )
        if row.get(identity_key) == document_id
    }
    assert len(selected_refs) == 1
    decision = next(item for item in execution.decisions if item.rule_id == rule_id)
    assert selected_refs.issubset(decision.fact_refs)


@pytest.mark.unit
def test_001_005_006_emit_snapshot_bound_python_decisions_from_one_admission_anchor():
    session = _typed_basic_session(
        {
            "inpat_registration": [],
            "admission_record": [
                {
                    "document_id": "safe-admission-ref",
                    "document_title": "入院记录",
                    "admission_datetime": "2026-06-01 08:00:00",
                    "record_time": "2026-06-01 08:00:00",
                    "chief_complaint": "反复腹痛三天",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "safe-attending-ref",
                    "document_title": "主治医师首次查房记录",
                    "record_time": "2026-06-02 08:00:00",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "safe-senior-ref",
                    "document_title": "副主任医师首次查房记录",
                    "record_time": "2026-06-03 08:00:00",
                }
            ],
        }
    )

    execution, reduced = _reduce_typed_basic(session)

    assert execution.results == ()
    assert [item.final_state for item in reduced] == [
        CustomerFinalState.COMPLIANT,
        CustomerFinalState.COMPLIANT,
        CustomerFinalState.COMPLIANT,
    ]
    assert all(item.fact_refs for item in reduced)
    assert execution.customer_display_facts == (
        (
            "LX0609-01-01-01",
            {
                "failure_kind": "timeliness_requirement_satisfied",
                "target_document": "admission_record",
                "source_label": "入院记录",
                "timeliness_state": "within",
                "threshold_hours": 24,
                "anchor_time": "2026-06-01 08:00:00",
                "observed_time": "2026-06-01 08:00:00",
                "elapsed_hours": 0.0,
                "remaining_hours": 24.0,
            },
        ),
        (
            "LX0609-02-01-01",
            {
                "failure_kind": "timeliness_requirement_satisfied",
                "target_document": "attending_course_record",
                "source_label": "主治医师及以上首次查房记录",
                "timeliness_state": "within",
                "threshold_hours": 48,
                "anchor_time": "2026-06-01 08:00:00",
                "observed_time": "2026-06-02 08:00:00",
                "elapsed_hours": 24.0,
                "remaining_hours": 24.0,
            },
        ),
        (
            "LX0609-02-01-02",
            {
                "failure_kind": "timeliness_requirement_satisfied",
                "target_document": "senior_course_record",
                "source_label": "上级医师首次查房记录",
                "timeliness_state": "within",
                "threshold_hours": 72,
                "anchor_time": "2026-06-01 08:00:00",
                "observed_time": "2026-06-03 08:00:00",
                "elapsed_hours": 48.0,
                "remaining_hours": 24.0,
            },
        ),
    )
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-01-01-01", source_key="admission_record",
        document_id="safe-admission-ref",
    )
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-02-01-01", source_key="daily_course_record",
        document_id="safe-attending-ref",
    )
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-02-01-02", source_key="senior_course_record",
        document_id="safe-senior-ref",
    )


@pytest.mark.unit
def test_001_compliant_keeps_time_facts_without_guessing_a_missing_document_id():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_title": "入院记录",
                    "record_time": "2026-06-01 10:00:00",
                    "chief_complaint": "反复腹痛三天",
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [],
        },
        selected_rule_ids=("LX0609-01-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert execution.customer_display_facts == (
        (
            "LX0609-01-01-01",
            {
                "failure_kind": "timeliness_requirement_satisfied",
                "target_document": "admission_record",
                "source_label": "入院记录",
                "timeliness_state": "within",
                "threshold_hours": 24,
                "anchor_time": "2026-06-01 08:00:00",
                "observed_time": "2026-06-01 10:00:00",
                "elapsed_hours": 2.0,
                "remaining_hours": 22.0,
            },
        ),
    )


@pytest.mark.unit
def test_001_time_conflict_exposes_both_times_and_exact_lead_for_customer_projection():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-08-16 22:39:10"}
            ],
            "admission_record": [
                {
                    "document_id": "admission-conflict-document",
                    "document_title": "入院记录",
                    "record_time": "2026-08-16 22:20:29",
                    "chief_complaint": "左侧腹股沟包块伴不适半年",
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [],
        },
        selected_rule_ids=("LX0609-01-01-01",),
        evaluation_as_of_date="2026-08-17",
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.EVALUATION_UNKNOWN
    assert reduced[0].reason_code == "evidence_conflict"
    assert execution.customer_display_facts == (
        (
            "LX0609-01-01-01",
            {
                "failure_kind": "evidence_time_conflict",
                "target_document": "admission_record",
                "source_label": "入院记录",
                "timeliness_state": "before",
                "threshold_hours": 24,
                "anchor_time": "2026-08-16 22:39:10",
                "observed_time": "2026-08-16 22:20:29",
                "time_conflict_seconds": 1121,
            },
        ),
    )
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-01-01-01", source_key="admission_record",
        document_id="admission-conflict-document",
    )


@pytest.mark.unit
def test_typed_basic_timeliness_projects_only_safe_late_or_missing_explanation_facts():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_id": "admission-private-id",
                    "document_title": "入院记录",
                    "record_time": "2026-06-02 10:00:00",
                    "history_of_present_illness": "患者反复腹痛三天后入院。",
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [],
        }
    )

    execution, reduced = _reduce_typed_basic(session)

    assert [item.final_state for item in reduced] == [
        CustomerFinalState.NON_COMPLIANT,
        CustomerFinalState.NON_COMPLIANT,
        CustomerFinalState.NON_COMPLIANT,
    ]
    assert execution.customer_display_facts == (
        (
            "LX0609-01-01-01",
            {
                "failure_kind": "timeliness_requirement_not_met",
                "target_document": "admission_record",
                "source_label": "入院记录",
                "timeliness_state": "late",
                "threshold_hours": 24,
                "anchor_time": "2026-06-01 08:00:00",
                "observed_time": "2026-06-02 10:00:00",
                "elapsed_hours": 26.0,
                "overdue_hours": 2.0,
            },
        ),
        (
            "LX0609-02-01-01",
            {
                "failure_kind": "timeliness_requirement_not_met",
                "target_document": "attending_course_record",
                "source_label": "主治医师及以上首次查房记录",
                "timeliness_state": "missing",
                "threshold_hours": 48,
                "anchor_time": "2026-06-01 08:00:00",
            },
        ),
        (
            "LX0609-02-01-02",
            {
                "failure_kind": "timeliness_requirement_not_met",
                "target_document": "senior_course_record",
                "source_label": "上级医师首次查房记录",
                "timeliness_state": "missing",
                "threshold_hours": 72,
                "anchor_time": "2026-06-01 08:00:00",
            },
        ),
    )
    assert [item.reason_code for item in reduced] == [
        "threshold_exceeded",
        "required_document_missing",
        "required_document_missing",
    ]
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-01-01-01", source_key="admission_record",
        document_id="admission-private-id",
    )


@pytest.mark.unit
def test_002_006_accept_authoritative_submit_datetime_used_by_customer_documents():
    """客户同步文书以 submit_datetime 展示记录时间时，原生时限链必须使用同一权威值。"""

    selected = ("LX0609-01-02-01", "LX0609-02-01-02")
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-13 10:00:00"}
            ],
            "admission_record": [],
            "first_course_record": [
                {
                    "document_id": "safe-first-course-ref",
                    "document_title": "首次病程记录",
                    "record_time": " ",
                    "submit_datetime": "2026-06-13 15:57:27",
                    "record_content": "患者入院后完成病史采集、体格检查及初步诊疗计划。",
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_id": "safe-senior-ref",
                    "document_title": "王飞副主任医师查房记录",
                    "submit_datetime": "2026-06-15 08:00:00",
                }
            ],
        },
        selected_rule_ids=selected,
    )

    _, reduced = _reduce_typed_basic(session, selected)

    assert [item.final_state for item in reduced] == [
        CustomerFinalState.COMPLIANT,
        CustomerFinalState.COMPLIANT,
    ]
    assert {item.reason_code for item in reduced} == {
        "requirement_within_threshold"
    }


@pytest.mark.unit
def test_001_002_accept_the_localized_customer_record_time_and_document_identity():
    """客户源 record_time/sys_index_id 经同步映射后必须形成可定位的确定结论。"""

    selected = ("LX0609-01-01-01", "LX0609-01-02-01")
    session = _typed_basic_session(
        {
            "inpat_registration": [],
            "admission_record": [
                {
                    "document_id": "101",
                    "document_title": "入院记录",
                    "admission_datetime": "2026-08-16 20:00:00",
                    "record_datetime": "2026-08-16 22:20:29",
                    "chief_complaint": "左侧腹股沟包块伴不适半年",
                }
            ],
            "first_course_record": [
                {
                    "document_id": "102",
                    "document_title": "首次病程记录",
                    "record_datetime": "2026-08-16 22:38:08",
                    "case_characteristic": "患者为31岁男性，起病缓，病程长。",
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [],
        },
        selected_rule_ids=selected,
        evaluation_as_of_date="2026-08-17",
    )

    execution, reduced = _reduce_typed_basic(session, selected)

    assert [item.final_state for item in reduced] == [
        CustomerFinalState.COMPLIANT,
        CustomerFinalState.COMPLIANT,
    ]
    facts = dict(execution.customer_display_facts)
    assert all("source_document_id" not in fact for fact in facts.values())
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-01-01-01", source_key="admission_record",
        document_id="101",
    )
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-01-02-01", source_key="first_course_record",
        document_id="102",
    )


def _reduce_with_automatic_scope(
    session, rows, rule, *, source_statuses=None, scope_overrides=None,
):
    from app.services import case_material_snapshot as material
    from app.services.automatic_material_scope import describe_source

    source_statuses = source_statuses or {}
    scope_overrides = scope_overrides or {}
    sources = {
        source_key: {
            **describe_source(
                (),
                source_rows,
                source_statuses.get(source_key, "structure_ready"),
            ),
            **scope_overrides.get(source_key, {}),
        }
        for source_key, source_rows in rows.items()
    }
    with material.activate({
        "automatic_material": {
            "sources": sources,
            "publication": {"status": "metadata_permission_unconfirmed"},
        },
    }):
        return _reduce_typed_basic(session, (rule,))


def _finalize_with_automatic_scope(
    session, rows, rule, *, source_statuses=None, scope_overrides=None,
):
    from app.services import case_material_snapshot as material
    from app.services.automatic_material_scope import describe_source
    from app.services.luxian_0609.canonical_result_finalizer import (
        finalize_luxian_0609_reduced_customer_result,
    )

    source_statuses = source_statuses or {}
    scope_overrides = scope_overrides or {}
    sources = {
        source_key: {
            **describe_source(
                (),
                source_rows,
                source_statuses.get(source_key, "structure_ready"),
            ),
            **scope_overrides.get(source_key, {}),
        }
        for source_key, source_rows in rows.items()
    }
    with material.activate({
        "automatic_material": {
            "sources": sources,
            "publication": {"status": "metadata_permission_unconfirmed"},
        },
    }):
        execution, reduced = _reduce_typed_basic(session, (rule,))
        raw_facts = dict(execution.customer_display_facts).get(rule)
        finalized = finalize_luxian_0609_reduced_customer_result(
            decision=reduced[0],
            raw_customer_display_facts=raw_facts,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        return execution, reduced, finalized


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "time", "has_body", "expected"),
    [
        ("record_time", "16:00:00", True, CustomerFinalState.COMPLIANT),
        ("record_datetime", "10:00:00", True, CustomerFinalState.COMPLIANT),
        ("submit_datetime", "10:56:00", True, CustomerFinalState.COMPLIANT),
        # 16:00:01 超时场景在默认 describe_source 下仍为 DATA_GAP / source_readiness_unproven，
        # 原因已修正为 first_course_record 自身覆盖未知（can_judge_clinical_absence=False，
        # 无法排除漏取更早首次病程），而非未使用的空 inpat_registration 阻断。
        ("submit_datetime", "16:00:01", True, CustomerFinalState.DATA_GAP),
        ("record_time", "16:00:01", True, CustomerFinalState.DATA_GAP),
        ("record_time", "10:00:00", False, CustomerFinalState.DATA_GAP),
        ("record_time", None, True, CustomerFinalState.DATA_GAP),
    ],
)
def test_002_automatic_scope_binds_recorded_first_course(field, time, has_body, expected):
    rule = "LX0609-01-02-01"
    course = {
        "document_id": "synthetic-first-course",
        field: f"2026-07-15 {time}" if time else None,
        "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。" if has_body else "",
    }
    if field == "record_time" and time == "16:00:01":
        course["submit_datetime"] = "2026-07-15 10:56:00"
    rows = {
        "inpat_registration": [],
        "admission_record": [{"admission_datetime": "2026-07-15 08:00:00"}],
        "first_course_record": [course],
    }
    session = _typed_basic_session(rows, selected_rule_ids=(rule,))
    execution, reduced = _reduce_with_automatic_scope(session, rows, rule)
    assert reduced[0].final_state is expected
    if time == "16:00:01" and has_body:
        assert execution.decisions[0].reason_code == "threshold_exceeded"
        assert reduced[0].reason_code == "source_readiness_unproven"
        assert reduced[0].guard_origin_reason_code == "threshold_exceeded"
        refs = execution.decisions[0].fact_refs
        consumed_sources = {
            item.source_key
            for item in session.snapshot.observations
            if item.snapshot_ref.removeprefix("sha256:") in refs
        }
        assert "inpat_registration" not in consumed_sources
        assert consumed_sources == {
            "admission_record",
            "first_course_record",
            source_evidence_reader.EVALUATION_HORIZON_SOURCE_KEY,
        }
    if expected is CustomerFinalState.COMPLIANT:
        _assert_selected_document_ref(
            execution, session, rule_id=rule, source_key="first_course_record",
            document_id="synthetic-first-course",
        )
        facts = dict(execution.customer_display_facts)[rule]
        if field == "submit_datetime":
            from app.services.luxian_0609.basic_timeliness_customer_projection import (
                validate_published_first_course_timeliness_facts,
            )

            assert facts["observed_time_basis"] == "submit"
            assert facts["elapsed_hours"] == 2.93
            assert validate_published_first_course_timeliness_facts(facts) == facts
        else:
            assert "observed_time_basis" not in facts


@pytest.mark.unit
@pytest.mark.parametrize(
    (
        "first_course_confirmed",
        "registration_rows",
        "registration_scope_override",
        "first_course_time",
        "expected_state",
        "expected_reason",
        "expect_registration_consumed",
    ),
    [
        (
            True,
            [],
            {},
            "2026-07-15 20:00:00",
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
            False,
        ),
        (
            True,
            [],
            {"status": "empty_confirmed", "coverage": "complete", "can_judge_clinical_absence": True},
            "2026-07-15 20:00:00",
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
            False,
        ),
        (
            False,
            [{"admission_datetime": "2026-07-15 08:00:00"}],
            {"coverage": "complete", "can_judge_clinical_absence": True},
            "2026-07-15 20:00:00",
            CustomerFinalState.DATA_GAP,
            "source_readiness_unproven",
            True,
        ),
        (
            True,
            [],
            {},
            "2026-07-15 12:00:00",
            CustomerFinalState.COMPLIANT,
            "requirement_within_threshold",
            False,
        ),
    ],
    ids=(
        "scenario1_first_course_confirmed_empty_unconfirmed_registration_overdue_non_compliant",
        "scenario2_first_course_confirmed_empty_confirmed_registration_overdue_non_compliant",
        "scenario3_first_course_unknown_coverage_matching_registration_overdue_data_gap",
        "scenario4_first_course_confirmed_empty_unconfirmed_registration_timely_compliant",
    ),
)
def test_002_automatic_scope_four_scenario_matrix_full_chain(
    first_course_confirmed: bool,
    registration_rows: list[dict],
    registration_scope_override: dict,
    first_course_time: str,
    expected_state: CustomerFinalState,
    expected_reason: str,
    expect_registration_consumed: bool,
) -> None:
    """按确认口径验证 01-02-01 四场景全链路（执行器 -> 绑定门控 -> 归并 -> Finalizer）。"""

    rule = "LX0609-01-02-01"
    rows = {
        "inpat_registration": registration_rows,
        "admission_record": [{"admission_datetime": "2026-07-15 08:00:00"}],
        "first_course_record": [{
            "document_id": "synthetic-first-course",
            "record_time": first_course_time,
            "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
        }],
    }
    scope_overrides = {
        "admission_record": {
            "coverage": "complete",
            "can_judge_clinical_absence": True,
        },
        "first_course_record": (
            {"coverage": "complete", "can_judge_clinical_absence": True}
            if first_course_confirmed
            else {"coverage": "unknown", "can_judge_clinical_absence": False}
        ),
        "inpat_registration": registration_scope_override,
    }
    session = _typed_basic_session(
        rows, selected_rule_ids=(rule,), evaluation_as_of_date="2026-07-17",
    )
    execution, reduced, finalized = _finalize_with_automatic_scope(
        session, rows, rule, scope_overrides=scope_overrides,
    )

    assert reduced[0].final_state is expected_state
    assert reduced[0].reason_code == expected_reason
    assert finalized["status"] == expected_state.value
    assert finalized["reason_code"] == expected_reason

    refs = execution.decisions[0].fact_refs
    consumed_sources = {
        item.source_key
        for item in session.snapshot.observations
        if item.snapshot_ref.removeprefix("sha256:") in refs
    }
    assert ("inpat_registration" in consumed_sources) is expect_registration_consumed

    if expected_state is CustomerFinalState.DATA_GAP:
        assert execution.decisions[0].reason_code == "threshold_exceeded"
        assert reduced[0].guard_origin_reason_code == "threshold_exceeded"
        assert finalized["data_gap_details"]["trigger_reason_code"] == "threshold_exceeded"
        assert "首次病程记录" in finalized["data_gap_details"]["required_document_types"]
    else:
        _assert_selected_document_ref(
            execution,
            session,
            rule_id=rule,
            source_key="first_course_record",
            document_id="synthetic-first-course",
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    (
        "registration_rows",
        "first_course_rows",
        "failures",
        "truncated",
        "source_statuses",
        "expected_state",
        "expected_reason",
        "expect_registration_in_refs",
    ),
    [
        (
            [],
            [{
                "document_id": "synthetic-first-course",
                "record_time": "2026-07-15 20:00:00",
                "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
            }],
            None,
            frozenset({"first_course_record"}),
            {},
            CustomerFinalState.DATA_GAP,
            "source_truncated",
            True,
        ),
        (
            [],
            [{
                "document_id": "synthetic-first-course",
                "record_time": "2026-07-15 20:00:00",
                "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
            }],
            {"first_course_record": SourceEvidenceQueryError},
            frozenset(),
            {},
            CustomerFinalState.TECHNICAL_ERROR,
            "source_query_error",
            True,
        ),
        (
            [],
            [],
            None,
            frozenset(),
            {"first_course_record": "table_missing"},
            CustomerFinalState.DATA_GAP,
            "source_readiness_unproven",
            True,
        ),
        (
            [],
            [{
                "document_id": "synthetic-first-course",
                "record_time": "2026-07-15 20:00:00",
                "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
            }],
            None,
            frozenset(),
            {"inpat_registration": "table_missing"},
            CustomerFinalState.DATA_GAP,
            "source_readiness_unproven",
            True,
        ),
        (
            [],
            [{
                "document_id": "synthetic-first-course",
                "record_time": "2026-07-15 20:00:00",
                "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
            }],
            None,
            frozenset(),
            {"inpat_registration": "columns_missing"},
            CustomerFinalState.DATA_GAP,
            "source_readiness_unproven",
            True,
        ),
        (
            [],
            [{
                "document_id": "synthetic-first-course",
                "record_time": "2026-07-15 20:00:00",
                "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
            }],
            {"inpat_registration": SourceEvidenceUnavailable},
            frozenset(),
            {"inpat_registration": "table_missing"},
            CustomerFinalState.DATA_GAP,
            "source_readiness_unproven",
            True,
        ),
        (
            [{"admission_datetime": None}],
            [{
                "document_id": "synthetic-first-course",
                "record_time": "2026-07-15 20:00:00",
                "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
            }],
            None,
            frozenset({"inpat_registration"}),
            {},
            CustomerFinalState.DATA_GAP,
            "source_truncated",
            True,
        ),
        (
            [],
            [{
                "document_id": "synthetic-first-course",
                "record_time": "2026-07-15 20:00:00",
                "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
            }],
            {"inpat_registration": SourceEvidenceQueryError},
            frozenset(),
            {},
            CustomerFinalState.TECHNICAL_ERROR,
            "source_query_error",
            True,
        ),
    ],
    ids=(
        "first_course_truncated_stays_data_gap",
        "first_course_query_error_stays_technical_error",
        "first_course_table_missing_stays_data_gap",
        "unused_registration_table_missing_stays_data_gap",
        "unused_registration_columns_missing_stays_data_gap",
        "unused_registration_unavailable_stays_data_gap",
        "unused_registration_truncated_stays_data_gap",
        "unused_registration_query_error_stays_technical_error",
    ),
)
def test_002_automatic_scope_overdue_preserves_incomplete_and_error_source_guards(
    registration_rows: list[dict],
    first_course_rows: list[dict],
    failures: dict | None,
    truncated: frozenset[str],
    source_statuses: dict[str, str],
    expected_state: CustomerFinalState,
    expected_reason: str,
    expect_registration_in_refs: bool,
) -> None:
    """真正来源截断、读取异常、缺表/缺列在超时路径下继续失败关闭。"""

    rule = "LX0609-01-02-01"
    rows = {
        "inpat_registration": registration_rows,
        "admission_record": [{"admission_datetime": "2026-07-15 08:00:00"}],
        "first_course_record": first_course_rows,
    }
    scope_overrides = {
        "admission_record": {
            "coverage": "complete",
            "can_judge_clinical_absence": True,
        },
        "first_course_record": (
            {"coverage": "complete", "can_judge_clinical_absence": True}
            if source_statuses.get("first_course_record") != "table_missing"
            else {}
        ),
    }
    session = _typed_basic_session(
        rows,
        selected_rule_ids=(rule,),
        evaluation_as_of_date="2026-07-17",
        failures={k: err() for k, err in failures.items()} if failures else None,
        truncated_sources=truncated,
    )
    execution, reduced, finalized = _finalize_with_automatic_scope(
        session,
        rows,
        rule,
        source_statuses=source_statuses,
        scope_overrides=scope_overrides,
    )

    assert reduced[0].final_state is expected_state
    assert reduced[0].reason_code == expected_reason
    assert finalized["status"] == expected_state.value
    assert finalized["reason_code"] == expected_reason
    refs = execution.decisions[0].fact_refs
    consumed_sources = {
        item.source_key
        for item in session.snapshot.observations
        if item.snapshot_ref.removeprefix("sha256:") in refs
    }
    assert ("inpat_registration" in consumed_sources) is expect_registration_in_refs


@pytest.mark.unit
@pytest.mark.parametrize(
    ("anchor_source", "has_first_course", "expected_state", "expected_reason"),
    [
        (
            "admission_record",
            True,
            CustomerFinalState.COMPLIANT,
            "requirement_within_threshold",
        ),
        (
            "inpat_registration",
            True,
            CustomerFinalState.COMPLIANT,
            "requirement_within_threshold",
        ),
        (
            "inpat_registration",
            False,
            CustomerFinalState.DATA_GAP,
            "source_readiness_unproven",
        ),
    ],
    ids=(
        "admission_record_anchor_timely_compliant",
        "inpat_registration_anchor_timely_compliant",
        "inpat_registration_anchor_missing_first_course_stays_data_gap",
    ),
)
def test_002_automatic_scope_registration_anchor_matches_admission_anchor_and_preserves_missing_guard(
    anchor_source: str,
    has_first_course: bool,
    expected_state: CustomerFinalState,
    expected_reason: str,
) -> None:
    rule = "LX0609-01-02-01"
    rows = {
        "inpat_registration": [],
        "admission_record": [],
        "first_course_record": (
            [{
                "document_id": "synthetic-first-course",
                "record_time": "2026-07-15 12:00:00",
                "record_content": "患者入院后完成病史采集、体格检查及诊疗计划。",
            }]
            if has_first_course
            else []
        ),
    }
    rows[anchor_source] = [{"admission_datetime": "2026-07-15 08:00:00"}]
    session = _typed_basic_session(
        rows, selected_rule_ids=(rule,), evaluation_as_of_date="2026-07-17",
    )
    execution, reduced = _reduce_with_automatic_scope(session, rows, rule)

    assert reduced[0].final_state is expected_state
    assert reduced[0].reason_code == expected_reason
    if has_first_course:
        refs = execution.decisions[0].fact_refs
        assert {
            item.source_key
            for item in session.snapshot.observations
            if item.snapshot_ref.removeprefix("sha256:") in refs
        } == {
            anchor_source,
            "first_course_record",
            source_evidence_reader.EVALUATION_HORIZON_SOURCE_KEY,
        }
        _assert_selected_document_ref(
            execution,
            session,
            rule_id=rule,
            source_key="first_course_record",
            document_id="synthetic-first-course",
        )
    else:
        assert execution.decisions[0].reason_code == "required_document_missing"


@pytest.mark.unit
@pytest.mark.parametrize(
    (
        "scope_status",
        "read_error",
        "truncated",
        "registration_rows",
        "admission_rows",
        "expected_decision_reason",
        "expected_state",
        "expected_reason",
    ),
    [
        (
            "table_missing",
            None,
            frozenset(),
            [{"admission_datetime": "2026-07-15 08:00:00"}],
            [],
            "requirement_within_threshold",
            CustomerFinalState.DATA_GAP,
            "source_readiness_unproven",
        ),
        (
            "columns_missing",
            None,
            frozenset(),
            [{"admission_datetime": "2026-07-15 08:00:00"}],
            [],
            "requirement_within_threshold",
            CustomerFinalState.DATA_GAP,
            "source_readiness_unproven",
        ),
        (
            "table_missing",
            SourceEvidenceUnavailable,
            frozenset(),
            [{"admission_datetime": "2026-07-15 08:00:00"}],
            [],
            "source_unavailable",
            CustomerFinalState.DATA_GAP,
            "source_unavailable",
        ),
        (
            "empty_unconfirmed",
            SourceEvidenceQueryError,
            frozenset(),
            [{"admission_datetime": "2026-07-15 08:00:00"}],
            [],
            "source_query_error",
            CustomerFinalState.TECHNICAL_ERROR,
            "source_query_error",
        ),
        (
            "structure_ready",
            None,
            frozenset({"admission_record"}),
            [{"admission_datetime": "2026-07-15 08:00:00"}],
            [{"document_id": "synthetic-admission", "admission_datetime": "2026-07-15 08:00:00"}],
            "source_truncated",
            CustomerFinalState.DATA_GAP,
            "source_truncated",
        ),
        (
            "structure_ready",
            None,
            frozenset(),
            [
                {"admission_datetime": "2026-07-15 08:00:00"},
                {"admission_datetime": "2026-07-15 09:00:00"},
            ],
            [],
            "evidence_conflict",
            CustomerFinalState.DATA_GAP,
            "source_readiness_unproven",
        ),
    ],
    ids=(
        "admission_table_missing_scope",
        "admission_columns_missing_scope",
        "admission_unavailable_read_error",
        "admission_query_error",
        "admission_truncated",
        "registration_time_conflict",
    ),
)
def test_002_registration_anchor_keeps_read_error_truncation_and_conflict_guards(
    scope_status: str,
    read_error,
    truncated: frozenset[str],
    registration_rows: list[dict],
    admission_rows: list[dict],
    expected_decision_reason: str,
    expected_state: CustomerFinalState,
    expected_reason: str,
) -> None:
    rule = "LX0609-01-02-01"
    rows = {
        "inpat_registration": registration_rows,
        "admission_record": admission_rows,
        "first_course_record": [{
            "document_id": "synthetic-first-course",
            "record_time": "2026-07-15 12:00:00",
            "record_content": "患者入院后完成病史采集、体格检查及诊疗计划。",
        }],
    }
    session = _typed_basic_session(
        rows,
        selected_rule_ids=(rule,),
        evaluation_as_of_date="2026-07-17",
        failures={"admission_record": read_error()} if read_error else None,
        truncated_sources=truncated,
    )
    execution, reduced = _reduce_with_automatic_scope(
        session,
        rows,
        rule,
        source_statuses={"admission_record": scope_status},
    )

    assert execution.decisions[0].reason_code == expected_decision_reason
    assert reduced[0].final_state is expected_state
    assert reduced[0].reason_code == expected_reason


@pytest.mark.unit
@pytest.mark.parametrize(
    ("registration_time", "completion", "expected", "uses_registration"),
    [
        (None, "2026-07-15 12:03:42", CustomerFinalState.COMPLIANT, False),
        ("2026-07-15 11:20:00", "2026-07-15 12:03:42", CustomerFinalState.COMPLIANT, True),
        (None, "2026-07-16 12:03:42", CustomerFinalState.DATA_GAP, True),
    ],
    ids=("document_anchor_within_24h", "registration_anchor", "late_at_unknown_coverage"),
)
def test_001_automatic_scope_binds_admission_timeliness_sources(
    registration_time, completion, expected, uses_registration
):
    rule = "LX0609-01-01-01"
    rows = {
        "inpat_registration": (
            [{"admission_datetime": registration_time}] if registration_time else []
        ),
        "admission_record": [{
            "document_id": "synthetic-admission",
            "admission_datetime": "2026-07-15 11:23:54",
            "record_datetime": completion,
            "chief_complaint": "合成入院材料，因反复头痛入院。",
        }],
        "discharge_record": [],
    }
    session = _typed_basic_session(
        rows, selected_rule_ids=(rule,), evaluation_as_of_date="2026-07-17",
    )
    execution, reduced = _reduce_with_automatic_scope(session, rows, rule)

    registration = next(
        item for item in session.snapshot.observations
        if item.source_key == "inpat_registration"
    )
    assert reduced[0].final_state is expected
    refs = execution.decisions[0].fact_refs
    assert (registration.snapshot_ref.removeprefix("sha256:") in refs) is uses_registration
    discharge = next(item for item in session.snapshot.observations if item.source_key == "discharge_record")
    assert (discharge.snapshot_ref.removeprefix("sha256:") in refs) is (expected is CustomerFinalState.DATA_GAP)
    _assert_selected_document_ref(
        execution, session, rule_id=rule, source_key="admission_record",
        document_id="synthetic-admission",
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rule", "anchor_source", "anchor_fields", "course_source", "title"),
    [
        (
            "LX0609-02-01-01", "admission_record", {"admission_datetime": "2026-07-15 08:00:00"},
            "senior_course_record", "主治医师首次查房记录",
        ),
        (
            "LX0609-02-01-02", "inpat_registration", {"admission_datetime": "2026-07-15 08:00:00"},
            "daily_course_record", "副主任医师首次查房记录",
        ),
        (
            "LX0609-02-01-02", "discharge_record", {"admission_date": "2026-07-15"},
            "senior_course_record", "副主任医师首次查房记录",
        ),
    ],
    ids=("48h_admission", "72h_registration", "72h_discharge_date"),
)
def test_first_round_automatic_scope_binds_only_selected_evidence(
    rule, anchor_source, anchor_fields, course_source, title
):
    rows = {
        "inpat_registration": [],
        "admission_record": [],
        "discharge_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    rows[anchor_source] = [anchor_fields]
    rows[course_source] = [{
        "document_id": "synthetic-round",
        "document_title": title,
        "record_datetime": "2026-07-16 09:00:00",
    }]
    session = _typed_basic_session(rows, selected_rule_ids=(rule,), evaluation_as_of_date="2026-07-17")
    execution, reduced = _reduce_with_automatic_scope(session, rows, rule)

    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    refs = execution.decisions[0].fact_refs
    assert {
        item.source_key for item in session.snapshot.observations
        if item.snapshot_ref.removeprefix("sha256:") in refs
    } == {
        anchor_source, course_source, source_evidence_reader.EVALUATION_HORIZON_SOURCE_KEY,
    }
    _assert_selected_document_ref(
        execution, session, rule_id=rule, source_key=course_source, document_id="synthetic-round"
    )


@pytest.mark.unit
@pytest.mark.parametrize("rule", ("LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02"))
def test_empty_unconfirmed_timeliness_documents_still_require_coverage(rule):
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-07-10 08:00:00"}],
        "admission_record": [],
        "discharge_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    session = _typed_basic_session(rows, selected_rule_ids=(rule,), evaluation_as_of_date="2026-07-17")
    execution, reduced = _reduce_with_automatic_scope(session, rows, rule)

    assert execution.decisions[0].reason_code == "required_document_missing"
    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == "source_readiness_unproven"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rule", "failed_source", "scope_status", "read_error"),
    [
        ("LX0609-01-01-01", "inpat_registration", "table_missing", SourceEvidenceUnavailable),
        ("LX0609-02-01-02", "daily_course_record", "columns_missing", None),
        ("LX0609-02-01-02", "daily_course_record", "empty_unconfirmed", SourceEvidenceQueryError),
    ],
    ids=("registration_table_missing", "course_columns_missing", "course_query_error"),
)
def test_timely_document_keeps_checks_for_failed_source_reads(rule, failed_source, scope_status, read_error):
    rows = {
        "inpat_registration": [],
        "admission_record": [{
            "document_id": "synthetic-admission",
            "admission_datetime": "2026-07-15 08:00:00",
            "record_datetime": "2026-07-15 09:00:00",
            "chief_complaint": "合成主诉",
        }],
        "discharge_record": [{"document_id": "synthetic-discharge", "admission_date": "2026-07-15"}],
        "daily_course_record": [],
        "senior_course_record": [{
            "document_id": "synthetic-round",
            "document_title": "副主任医师首次查房记录",
            "record_datetime": "2026-07-16 09:00:00",
        }],
    }
    session = _typed_basic_session(
        rows, selected_rule_ids=(rule,), failures={failed_source: read_error()} if read_error else None,
    )
    execution, reduced = _reduce_with_automatic_scope(
        session, rows, rule, source_statuses={failed_source: scope_status},
    )

    assert execution.decisions[0].qc_direction is QcDirection.SATISFIED
    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == "source_readiness_unproven"


@pytest.mark.unit
def test_001_005_006_do_not_use_admission_record_time_as_its_own_anchor():
    session = _typed_basic_session(
        {
            "inpat_registration": [],
            "admission_record": [
                {
                    "document_title": "入院记录",
                    "record_time": "2026-06-01 08:00:00",
                }
            ],
            "daily_course_record": [
                {
                    "document_title": "主治医师首次查房记录",
                    "record_time": "2026-06-02 08:00:00",
                }
            ],
            "senior_course_record": [
                {
                    "document_title": "副主任医师首次查房记录",
                    "record_time": "2026-06-03 08:00:00",
                }
            ],
        }
    )

    _, reduced = _reduce_typed_basic(session)

    assert [item.final_state for item in reduced] == [
        CustomerFinalState.DATA_GAP,
        CustomerFinalState.DATA_GAP,
        CustomerFinalState.DATA_GAP,
    ]
    assert {item.reason_code for item in reduced} == {
        "authoritative_time_missing"
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    (
        "admission_record_time",
        "attending_time",
        "senior_time",
        "expected_state",
        "expected_reason",
    ),
    [
        (
            "2026-06-01 23:59:59",
            "2026-06-02 23:59:59",
            "2026-06-03 23:59:59",
            CustomerFinalState.COMPLIANT,
            "requirement_within_threshold",
        ),
        (
            "2026-06-02 12:00:00",
            "2026-06-03 12:00:00",
            "2026-06-04 12:00:00",
            CustomerFinalState.DATA_GAP,
            "authoritative_time_missing",
        ),
        (
            "2026-06-03 00:00:00",
            "2026-06-04 00:00:00",
            "2026-06-05 00:00:00",
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
        ),
    ],
)
def test_001_005_006_use_discharge_admission_date_only_for_conclusive_boundaries(
    admission_record_time: str,
    attending_time: str,
    senior_time: str,
    expected_state: CustomerFinalState,
    expected_reason: str,
):
    """只有日期时按全天区间计算；边界不确定不得猜测入院时分秒。"""

    session = _typed_basic_session(
        {
            "inpat_registration": [],
            "admission_record": [
                {
                    "document_title": "入院记录",
                    "record_time": admission_record_time,
                    "chief_complaint": "反复腹痛三天",
                }
            ],
            "discharge_record": [{"admission_date": "2026-06-01"}],
            "daily_course_record": [
                {
                    "document_title": "主治医师首次查房记录",
                    "record_time": attending_time,
                }
            ],
            "senior_course_record": [
                {
                    "document_title": "副主任医师首次查房记录",
                    "record_time": senior_time,
                }
            ],
        }
    )

    _, reduced = _reduce_typed_basic(session)

    assert [item.final_state for item in reduced] == [expected_state] * 3
    assert {item.reason_code for item in reduced} == {expected_reason}
    assert all("2026-06" not in repr(item) for item in reduced)


@pytest.mark.unit
def test_001_005_006_exact_admission_datetime_wins_over_discharge_date_fallback():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-10 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_title": "入院记录",
                    "record_time": "2026-06-11 08:00:00",
                    "chief_complaint": "反复腹痛三天",
                }
            ],
            "discharge_record": [{"admission_date": "2026-06-01"}],
            "daily_course_record": [
                {
                    "document_title": "主治医师首次查房记录",
                    "record_time": "2026-06-12 08:00:00",
                }
            ],
            "senior_course_record": [
                {
                    "document_title": "副主任医师首次查房记录",
                    "record_time": "2026-06-13 08:00:00",
                }
            ],
        }
    )

    _, reduced = _reduce_typed_basic(session)

    assert [item.final_state for item in reduced] == [
        CustomerFinalState.COMPLIANT,
        CustomerFinalState.COMPLIANT,
        CustomerFinalState.COMPLIANT,
    ]
    assert {item.reason_code for item in reduced} == {
        "requirement_within_threshold"
    }


@pytest.mark.unit
@pytest.mark.parametrize("incomplete_time", ["2026-06-01", "2026-06-01T08"])
def test_001_005_006_reject_incomplete_admission_datetime(incomplete_time: str):
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": incomplete_time}
            ],
            "admission_record": [
                {
                    "document_title": "入院记录",
                    "record_time": "2026-06-01 09:00:00",
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [],
        }
    )

    _, reduced = _reduce_typed_basic(session)

    assert [item.final_state for item in reduced] == [
        CustomerFinalState.DATA_GAP,
        CustomerFinalState.DATA_GAP,
        CustomerFinalState.DATA_GAP,
    ]
    assert {item.reason_code for item in reduced} == {
        "authoritative_time_missing"
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("record_time", "record_content", "expected_state", "expected_reason"),
    [
        (
            "2026-06-01 16:00:00",
            "患者入院后完成病史采集、体格检查和诊疗计划。",
            CustomerFinalState.COMPLIANT,
            "requirement_within_threshold",
        ),
        (
            "2026-06-01 16:00:01",
            "患者入院后完成病史采集、体格检查和诊疗计划。",
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
        ),
        (
            None,
            "首次病程记录 记录时间",
            CustomerFinalState.DATA_GAP,
            "required_field_missing",
        ),
    ],
)
def test_002_uses_authoritative_first_course_time_without_model(
    record_time,
    record_content: str,
    expected_state: CustomerFinalState,
    expected_reason: str,
):
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [],
            "first_course_record": [
                {
                    "document_title": "首次病程记录",
                    "record_time": record_time,
                    "record_content": record_content,
                }
            ],
        },
        selected_rule_ids=("LX0609-01-02-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-02-01",))

    assert execution.results == ()
    assert reduced[0].final_state is expected_state
    assert reduced[0].reason_code == expected_reason
    assert "诊疗计划" not in repr(reduced[0])


@pytest.mark.unit
def test_002_missing_first_course_after_maturity_has_persistable_explanation():
    session = _typed_basic_session(
        {"inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}]},
        selected_rule_ids=("LX0609-01-02-01",),
        evaluation_as_of_date="2026-06-02",
    )
    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-02-01",))
    canonical = aggregate_luxian_0609_results(
        wrapper_rules=_rules("LX0609-01-02-01"),
        execution_results=[],
        reduced_decisions=reduced,
        customer_display_facts=execution.customer_display_facts,
        audit_context={
            "evidence_snapshot": session.snapshot,
            "evidence_materials": session.materials,
        },
        format_evidence=False,
    )[0]

    assert reduced[0].final_state is CustomerFinalState.NON_COMPLIANT
    assert canonical["status"] == "non_compliant"
    assert canonical["reason_code"] == "required_document_missing"
    facts, _ = validated_customer_explanation(
        canonical, rule_id="LX0609-01-02-01", status=canonical["status"]
    )
    assert facts == dict(execution.customer_display_facts)["LX0609-01-02-01"] == {
        "failure_kind": "timeliness_requirement_not_met",
        "target_document": "first_course_record",
        "source_label": "首次病程记录",
        "timeliness_state": "missing",
        "threshold_hours": 8,
        "anchor_time": "2026-06-01 08:00:00",
    }
    # 缺失文书不能伪造观察时间、文书引用或超时量。
    assert tuple(session.materials.rows("first_course_record")) == ()
    assert canonical.get("customer_evidence", []) == []
    assert reduced[0].fact_refs
    assert set(reduced[0].fact_refs).issubset({
        observation.snapshot_ref.removeprefix("sha256:")
        for observation in session.snapshot.observations
    })


@pytest.mark.unit
@pytest.mark.parametrize(
    ("admission_datetime", "evaluation_as_of_date", "expected_reason"),
    [
        ("2026-06-01 08:00:00", "2026-06-01", "evaluation_window_not_mature"),
        (None, "2026-06-02", "authoritative_time_missing"),
    ],
)
def test_002_missing_first_course_without_mature_anchor_has_no_defect_facts(
    admission_datetime, evaluation_as_of_date, expected_reason
):
    session = _typed_basic_session(
        {"inpat_registration": [{"admission_datetime": admission_datetime}]},
        selected_rule_ids=("LX0609-01-02-01",),
        evaluation_as_of_date=evaluation_as_of_date,
    )
    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-02-01",))

    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == expected_reason
    assert execution.customer_display_facts == ()


def test_002_late_result_exposes_actual_and_overdue_hours():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [],
            "first_course_record": [
                {
                    "document_title": "首次病程记录",
                    "record_time": "2026-06-01 18:30:00",
                    "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
                }
            ],
        },
        selected_rule_ids=("LX0609-01-02-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-02-01",))

    assert reduced[0].final_state is CustomerFinalState.NON_COMPLIANT
    assert dict(execution.customer_display_facts)["LX0609-01-02-01"] == {
        "failure_kind": "timeliness_requirement_not_met",
        "target_document": "first_course_record",
        "source_label": "首次病程记录",
        "timeliness_state": "late",
        "threshold_hours": 8,
        "anchor_time": "2026-06-01 08:00:00",
        "observed_time": "2026-06-01 18:30:00",
        "elapsed_hours": 10.5,
        "overdue_hours": 2.5,
    }


def test_002_compliant_result_exposes_actual_interval_and_source_document():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [],
            "first_course_record": [
                {
                    "document_id": "first-course-safe-ref",
                    "document_title": "首次病程记录",
                    "record_time": "2026-06-01 10:30:00",
                    "record_content": "患者入院后完成病史采集、体格检查和诊疗计划。",
                }
            ],
        },
        selected_rule_ids=("LX0609-01-02-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-01-02-01",))

    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert dict(execution.customer_display_facts)["LX0609-01-02-01"] == {
        "failure_kind": "timeliness_requirement_satisfied",
        "target_document": "first_course_record",
        "source_label": "首次病程记录",
        "timeliness_state": "within",
        "threshold_hours": 8,
        "anchor_time": "2026-06-01 08:00:00",
        "observed_time": "2026-06-01 10:30:00",
        "elapsed_hours": 2.5,
        "remaining_hours": 5.5,
    }
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-01-02-01", source_key="first_course_record",
        document_id="first-course-safe-ref",
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("rows", "expected_state", "expected_reason"),
    [
        ([], CustomerFinalState.NOT_APPLICABLE, "trigger_absent_complete"),
        (
            [
                {
                    "record_time": "2026-06-01 14:00:00",
                    "record_content": "抢救结束时间：2026-06-01 08:00:00",
                }
            ],
            CustomerFinalState.COMPLIANT,
            "requirement_within_threshold",
        ),
        (
            [
                {
                    "record_time": "2026-06-01 14:00:01",
                    "record_content": "抢救结束时间：2026-06-01 08:00:00",
                }
            ],
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
        ),
        (
            [
                {
                    "record_time": "2026-06-01 10:00:00",
                    "record_content": "拟抢救结束时间：2026-06-01 08:00:00",
                }
            ],
            CustomerFinalState.DATA_GAP,
            "rescue_end_time_missing",
        ),
    ],
)
def test_004_uses_exact_rescue_end_label_without_model(
    rows: list[dict],
    expected_state: CustomerFinalState,
    expected_reason: str,
):
    session = _typed_basic_session(
        {"rescue_record": rows},
        selected_rule_ids=("LX0609-09-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert execution.results == ()
    assert reduced[0].final_state is expected_state
    assert reduced[0].reason_code == expected_reason
    assert "抢救结束时间" not in repr(reduced[0])


@pytest.mark.unit
def test_004_projects_safe_late_rescue_timeline_facts() -> None:
    session = _typed_basic_session(
        {
            "rescue_record": [
                {
                    "document_id": "rescue-private-id",
                    "record_time": "2026-06-01 16:15:00",
                    "record_content": "抢救结束时间：2026年06月01日 09:00。",
                }
            ]
        },
        selected_rule_ids=("LX0609-09-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert reduced[0].final_state is CustomerFinalState.NON_COMPLIANT
    assert execution.customer_display_facts == (
        (
            "LX0609-09-01-01",
            {
                "failure_kind": "timeliness_requirement_not_met",
                "target_document": "rescue_record",
                "source_label": "抢救记录",
                "timeliness_state": "late",
                "threshold_hours": 6,
                "anchor_time": "2026-06-01 09:00:00",
                "observed_time": "2026-06-01 16:15:00",
                "elapsed_hours": 7.25,
                "overdue_hours": 1.25,
            },
        ),
    )
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-09-01-01", source_key="rescue_record",
        document_id="rescue-private-id",
    )


@pytest.mark.unit
def test_004_compliant_result_projects_worst_rescue_interval() -> None:
    session = _typed_basic_session(
        {
            "rescue_record": [
                {
                    "document_id": "rescue-first",
                    "record_time": "2026-06-01 11:00:00",
                    "record_content": "抢救结束时间：2026年06月01日 09:00。",
                },
                {
                    "document_id": "rescue-worst",
                    "record_time": "2026-06-02 15:30:00",
                    "record_content": "抢救结束时间：2026年06月02日 10:00。",
                },
            ]
        },
        selected_rule_ids=("LX0609-09-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert dict(execution.customer_display_facts)["LX0609-09-01-01"] == {
        "failure_kind": "timeliness_requirement_satisfied",
        "target_document": "rescue_record",
        "source_label": "抢救记录",
        "timeliness_state": "within",
        "threshold_hours": 6,
        "anchor_time": "2026-06-02 10:00:00",
        "observed_time": "2026-06-02 15:30:00",
        "elapsed_hours": 5.5,
        "remaining_hours": 0.5,
        "rescue_events": [
            {
                "event_index": 1,
                "rescue_end_time": "2026-06-01 09:00:00",
                "document_completion_time": "2026-06-01 11:00:00",
                "event_state": "within",
                "elapsed_hours": 2.0,
            },
            {
                "event_index": 2,
                "rescue_end_time": "2026-06-02 10:00:00",
                "document_completion_time": "2026-06-02 15:30:00",
                "event_state": "within",
                "elapsed_hours": 5.5,
            },
        ],
    }
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-09-01-01", source_key="rescue_record",
        document_id="rescue-first",
    )
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-09-01-01", source_key="rescue_record",
        document_id="rescue-worst",
    )


@pytest.mark.unit
def test_004_uses_submit_datetime_and_keeps_late_evidence_ref() -> None:
    session = _typed_basic_session(
        {
            "rescue_record": [
                {
                    "document_id": "rescue-submit-ref",
                    "submit_datetime": "2026-06-01 15:00:01",
                    "record_content": "抢救结束时间：2026-06-01 09:00:00",
                }
            ]
        },
        selected_rule_ids=("LX0609-09-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert reduced[0].final_state is CustomerFinalState.NON_COMPLIANT
    facts = dict(execution.customer_display_facts)["LX0609-09-01-01"]
    assert "source_document_id" not in facts
    assert facts["elapsed_hours"] == pytest.approx(6.0, abs=0.01)
    assert "overdue_hours" not in facts
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-09-01-01", source_key="rescue_record",
        document_id="rescue-submit-ref",
    )


@pytest.mark.unit
def test_conflicting_admission_anchors_fail_closed_for_all_anchor_rules() -> None:
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"},
                {"admission_datetime": "2026-06-01 09:00:00"},
            ],
            "admission_record": [
                {
                    "document_id": "admission-1",
                    "record_time": "2026-06-01 10:00:00",
                }
            ],
            **_private_course_rows(
                "2026-06-02 10:00:00",
                "2026-06-03 10:00:00",
            ),
        }
    )

    _execution, reduced = _reduce_typed_basic(session)

    assert [item.final_state for item in reduced] == [
        CustomerFinalState.EVALUATION_UNKNOWN,
        CustomerFinalState.EVALUATION_UNKNOWN,
        CustomerFinalState.EVALUATION_UNKNOWN,
    ]
    assert {item.reason_code for item in reduced} == {"evidence_conflict"}


@pytest.mark.unit
def test_complete_empty_and_unavailable_rescue_sources_are_distinct() -> None:
    complete = _typed_basic_session({}, selected_rule_ids=("LX0609-09-01-01",))
    unavailable = _typed_basic_session(
        {},
        selected_rule_ids=("LX0609-09-01-01",),
        failures={"rescue_record": SourceEvidenceUnavailable()},
    )

    _complete_execution, complete_reduced = _reduce_typed_basic(
        complete, ("LX0609-09-01-01",)
    )
    _unavailable_execution, unavailable_reduced = _reduce_typed_basic(
        unavailable, ("LX0609-09-01-01",)
    )

    assert complete_reduced[0].final_state is CustomerFinalState.NOT_APPLICABLE
    assert complete_reduced[0].reason_code == "trigger_absent_complete"
    assert unavailable_reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert unavailable_reduced[0].reason_code == "source_unavailable"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("order_status", "read_issue", "expected", "reason"),
    [
        ("structure_ready", None, CustomerFinalState.COMPLIANT, "requirement_within_threshold"),
        ("table_missing", None, CustomerFinalState.DATA_GAP, "source_readiness_unproven"),
        ("structure_ready", "rescue_error", CustomerFinalState.TECHNICAL_ERROR, "source_query_error"),
        ("structure_ready", "order_error", CustomerFinalState.TECHNICAL_ERROR, "source_query_error"),
        ("structure_ready", "order_truncated", CustomerFinalState.DATA_GAP, "source_truncated"),
    ],
    ids=("normally_empty_orders", "missing_order_table", "failed_rescue_read", "failed_order_read", "truncated_orders"),
)
def test_004_timely_rescue_evidence_under_automatic_scope(order_status, read_issue, expected, reason) -> None:
    rule = "LX0609-09-01-01"
    order_source = source_evidence_reader.CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY
    rows = {
        "rescue_record": [{
            "document_id": "synthetic-rescue",
            "record_time": "2026-07-15 15:00:00",
            "record_content": "抢救结束时间：2026-07-15 09:00:00",
        }],
        order_source: (
            [{"order_id": "synthetic-order", "status_state": "effective"}]
            if read_issue in {"order_error", "order_truncated"} else []
        ),
    }
    session = _typed_basic_session(
        rows, selected_rule_ids=(rule,),
        failures={
            "rescue_error": {"rescue_record": SourceEvidenceQueryError()},
            "order_error": {order_source: SourceEvidenceQueryError()},
        }.get(read_issue),
        truncated_sources=frozenset({order_source}) if read_issue == "order_truncated" else frozenset(),
    )

    execution, reduced = _reduce_with_automatic_scope(
        session, rows, rule, source_statuses={order_source: order_status},
    )

    assert reduced[0].final_state is expected
    assert reduced[0].reason_code == reason
    if expected is CustomerFinalState.COMPLIANT:
        assert execution.decisions[0].qc_direction is QcDirection.SATISFIED
        assert {
            item.source_key for item in session.snapshot.observations
            if item.snapshot_ref.removeprefix("sha256:") in reduced[0].fact_refs
        } == {"rescue_record"}
        _assert_selected_document_ref(
            execution, session, rule_id=rule, source_key="rescue_record",
            document_id="synthetic-rescue",
        )


@pytest.mark.unit
def test_004_effective_rescue_order_without_record_is_data_gap() -> None:
    session = _typed_basic_session(
        {
            "rescue_record": [],
            source_evidence_reader.CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY: [
                {
                    "order_id": "rescue-order-ref",
                    "status_state": "effective",
                }
            ],
        },
        selected_rule_ids=("LX0609-09-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == "rescue_record_missing_after_trigger"
    assert dict(execution.customer_display_facts)["LX0609-09-01-01"] == {
        "failure_kind": "rescue_record_missing_after_trigger",
        "target_document": "rescue_record",
        "source_label": "抢救记录",
    }
    _assert_selected_document_ref(
        execution,
        session,
        rule_id="LX0609-09-01-01",
        source_key=source_evidence_reader.CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY,
        document_id="rescue-order-ref",
        identity_key="order_id",
    )


@pytest.mark.unit
def test_004_cancelled_rescue_orders_filtered_by_source_do_not_trigger() -> None:
    session = _typed_basic_session(
        {
            "rescue_record": [],
            source_evidence_reader.CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY: [],
        },
        selected_rule_ids=("LX0609-09-01-01",),
    )

    _execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert reduced[0].final_state is CustomerFinalState.NOT_APPLICABLE
    assert reduced[0].reason_code == "trigger_absent_complete"


@pytest.mark.unit
def test_004_empty_record_with_unavailable_rescue_order_source_is_data_gap() -> None:
    session = _typed_basic_session(
        {"rescue_record": []},
        selected_rule_ids=("LX0609-09-01-01",),
        failures={
            source_evidence_reader.CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY:
                SourceEvidenceUnavailable()
        },
    )

    _execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == "source_unavailable"


@pytest.mark.unit
def test_004_unresolved_rescue_order_status_is_data_gap() -> None:
    session = _typed_basic_session(
        {
            "rescue_record": [],
            source_evidence_reader.CURRENT_VISIT_RESCUE_ORDER_SOURCE_KEY: [
                {"order_id": "unknown-status-ref", "status_state": "unresolved"}
            ],
        },
        selected_rule_ids=("LX0609-09-01-01",),
    )

    _execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == "required_field_missing"


@pytest.mark.unit
def test_004_overdue_event_wins_but_all_rescue_events_remain_projected() -> None:
    session = _typed_basic_session(
        {
            "rescue_record": [
                {
                    "document_id": "late-rescue-ref",
                    "record_time": "2026-06-01 16:01:00",
                    "record_content": "抢救结束时间：2026-06-01 09:00:00",
                },
                {
                    "document_id": "most-overdue-rescue-ref",
                    "record_time": "2026-06-02 18:00:00",
                    "record_content": "抢救结束时间：2026-06-02 09:00:00",
                },
                {
                    "document_id": "missing-end-ref",
                    "record_time": "2026-06-03 11:00:00",
                    "record_content": "抢救结束，患者情况平稳。",
                },
            ]
        },
        selected_rule_ids=("LX0609-09-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert reduced[0].final_state is CustomerFinalState.NON_COMPLIANT
    assert reduced[0].reason_code == "threshold_exceeded"
    facts = dict(execution.customer_display_facts)["LX0609-09-01-01"]
    assert "source_document_id" not in facts
    assert facts["elapsed_hours"] == 9.0
    events = facts["rescue_events"]
    assert all("source_document_id" not in item for item in events)
    assert [item["event_state"] for item in events] == [
        "late",
        "late",
        "rescue_end_time_missing",
    ]
    for document_id in (
        "late-rescue-ref", "most-overdue-rescue-ref", "missing-end-ref"
    ):
        _assert_selected_document_ref(
            execution, session, rule_id="LX0609-09-01-01", source_key="rescue_record",
            document_id=document_id,
        )


@pytest.mark.unit
def test_006_ignores_round_after_frozen_horizon_and_keeps_window_not_mature() -> None:
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-07-15 13:48:49"}
            ],
            "admission_record": [],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_id": "future-round-ref",
                    "document_title": "主任医师首次查房记录",
                    "record_time": "2026-07-17 09:00:00",
                }
            ],
        },
        selected_rule_ids=("LX0609-02-01-02",),
        evaluation_as_of_date="2026-07-16",
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-02-01-02",))

    assert reduced[0].final_state is CustomerFinalState.NOT_APPLICABLE
    assert reduced[0].reason_code == "evaluation_window_not_mature"
    assert execution.customer_display_facts == ()


@pytest.mark.unit
def test_006_window_not_mature_precedes_ambiguous_candidate_role() -> None:
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-07-15 13:48:49"}
            ],
            "admission_record": [],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_id": "ambiguous-round-ref",
                    "document_title": "医师查房记录",
                    "record_time": "2026-07-16 10:30:02",
                }
            ],
        },
        selected_rule_ids=("LX0609-02-01-02",),
        evaluation_as_of_date="2026-07-16",
    )

    _execution, reduced = _reduce_typed_basic(session, ("LX0609-02-01-02",))

    assert reduced[0].final_state is CustomerFinalState.NOT_APPLICABLE
    assert reduced[0].reason_code == "evaluation_window_not_mature"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("row", "expected_reason"),
    [
        (
            {
                "document_id": "missing-end-ref",
                "record_time": "2026-06-01 10:00:00",
                "record_content": "抢救结束，患者生命体征平稳。",
            },
            "rescue_end_time_missing",
        ),
        (
            {
                "document_id": "missing-completion-ref",
                "record_content": "抢救结束时间：2026-06-01 09:00:00",
            },
            "document_completion_time_missing",
        ),
        (
            {
                "document_id": "conflicting-time-ref",
                "record_time": "2026-06-01 08:59:59",
                "record_content": "抢救结束时间：2026-06-01 09:00:00",
            },
            "authoritative_time_conflict",
        ),
    ],
)
def test_004_distinguishes_missing_and_conflicting_rescue_times(
    row: dict,
    expected_reason: str,
) -> None:
    session = _typed_basic_session(
        {"rescue_record": [row]},
        selected_rule_ids=("LX0609-09-01-01",),
    )

    execution, reduced = _reduce_typed_basic(session, ("LX0609-09-01-01",))

    assert reduced[0].final_state is CustomerFinalState.DATA_GAP
    assert reduced[0].reason_code == expected_reason
    facts = dict(execution.customer_display_facts)["LX0609-09-01-01"]
    assert facts["failure_kind"] == expected_reason
    assert "source_document_id" not in facts
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-09-01-01", source_key="rescue_record",
        document_id=row["document_id"],
    )


@pytest.mark.unit
def test_001_005_006_typed_thresholds_are_exact_and_senior_satisfies_attending_or_above():
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"}
            ],
            "admission_record": [
                {
                    "document_title": "入院记录",
                    "record_time": "2026-06-02 08:00:01",
                    "chief_complaint": "反复腹痛三天",
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_title": "副主任医师首次查房记录",
                    "record_time": "2026-06-03 08:00:00",
                }
            ],
        }
    )

    _, reduced = _reduce_typed_basic(session)

    assert [item.final_state for item in reduced] == [
        CustomerFinalState.NON_COMPLIANT,
        CustomerFinalState.COMPLIANT,
        CustomerFinalState.COMPLIANT,
    ]
    assert [item.reason_code for item in reduced] == [
        "threshold_exceeded",
        "requirement_within_threshold",
        "requirement_within_threshold",
    ]


@pytest.mark.unit
def test_2496813_basic_timeliness_002_004_005_matches_source_truth():
    selected = ("LX0609-01-02-01", "LX0609-09-01-01", "LX0609-02-01-01")
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-07-07 13:55:17"}
            ],
            "admission_record": [],
            "first_course_record": [
                {
                    "document_title": "首次病程记录",
                    "record_datetime": "2026-07-07 18:00:41",
                    "record_content": "",
                    "case_characteristic": (
                        "患者为54岁女性，起病急，病程短；摔倒致头面部外伤、"
                        "持续出血、呼唤无反应，伴肢体不自主抖动。"
                    ),
                }
            ],
            "rescue_record": [
                {
                    "record_time": "2026-07-07 17:50:15",
                    "record_content": (
                        "抢救开始时间：2026年07月07日 14:20       "
                        "抢救结束时间:2026年07月07日 14:30 "
                        "患者经抢救后生命体征相对稳定。"
                    ),
                }
            ],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_title": "主刀医师韩平副主任医师查房记录",
                    "record_time": "2026-07-07 15:10:30",
                }
            ],
        },
        selected_rule_ids=selected,
    )

    execution, reduced = _reduce_typed_basic(session, selected)

    assert execution.results == ()
    assert [item.final_state for item in reduced] == [
        CustomerFinalState.COMPLIANT,
        CustomerFinalState.COMPLIANT,
        CustomerFinalState.COMPLIANT,
    ]
    assert {item.reason_code for item in reduced} == {
        "requirement_within_threshold"
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("scenario", "expected_state", "expected_reason"),
    [
        ("missing_time", CustomerFinalState.DATA_GAP, "authoritative_time_missing"),
        ("ambiguous_role", CustomerFinalState.DATA_GAP, "required_field_missing"),
        ("unavailable", CustomerFinalState.DATA_GAP, "source_unavailable"),
        ("query_error", CustomerFinalState.TECHNICAL_ERROR, "source_query_error"),
        ("truncated", CustomerFinalState.DATA_GAP, "source_truncated"),
    ],
)
def test_005_006_typed_fail_closed_without_text_time_guess(
    scenario: str,
    expected_state: CustomerFinalState,
    expected_reason: str,
):
    failures = {}
    truncated = frozenset()
    rows = {
        "inpat_registration": [],
        "admission_record": [
            {
                "document_title": "入院记录",
                "admission_datetime": "2026-06-01 07:00:00",
                "record_time": "2026-06-01 08:00:00",
            }
        ],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    if scenario == "missing_time":
        rows["senior_course_record"] = [
            {
                "document_title": "副主任医师首次查房记录",
                "record_time": None,
                "update_time": "2026-06-02 08:00:00",
            }
        ]
    elif scenario == "ambiguous_role":
        rows["senior_course_record"] = [
            {
                "document_title": "医师查房记录",
                "record_time": "2026-06-02 08:00:00",
            }
        ]
    elif scenario == "unavailable":
        failures["senior_course_record"] = SourceEvidenceUnavailable()
    elif scenario == "query_error":
        failures["senior_course_record"] = SourceEvidenceQueryError()
    else:
        rows["senior_course_record"] = [
            {
                "document_title": "主治医师首次查房记录",
                "record_time": "2026-06-02 08:00:00",
            }
        ]
        truncated = frozenset({"senior_course_record"})
    session = _typed_basic_session(
        rows,
        failures=failures,
        truncated_sources=truncated,
    )

    _, reduced = _reduce_typed_basic(session)

    # 006 正好覆盖高级别查房；005在同一来源异常/字段缺失时也必须保守。
    target = reduced[2]
    assert target.final_state is expected_state
    assert target.reason_code == expected_reason
    assert "2026-06" not in repr(target)


@pytest.mark.unit
def test_005_006_accept_customer_standard_upper_physician_round_without_rank_reproof():
    selected = ("LX0609-02-01-01", "LX0609-02-01-02")
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-07-15 13:48:49"}
            ],
            "admission_record": [],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_id": "safe-upper-round-ref",
                    "document_title": "上级医师查房记录",
                    "record_time": "2026-07-16 10:30:02",
                }
            ],
        },
        selected_rule_ids=selected,
    )

    execution, reduced = _reduce_typed_basic(session, selected)

    assert execution.results == ()
    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert reduced[0].reason_code == "requirement_within_threshold"
    facts = dict(execution.customer_display_facts)
    assert "source_document_id" not in facts["LX0609-02-01-01"]
    assert facts["LX0609-02-01-01"]["elapsed_hours"] == 20.69
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-02-01-01", source_key="senior_course_record",
        document_id="safe-upper-round-ref",
    )
    # #07 B（MEDQC-611 确认口径）：通用“上级医师查房记录”缺少副高/主任医师及以上职称依据，
    # 02-01-01（48h 主治及以上）可合规，02-01-02（72h 最高级别）必须输出数据不足（缺少查房医师职称依据）。
    assert reduced[1].final_state is CustomerFinalState.DATA_GAP
    assert reduced[1].reason_code == "required_field_missing"


@pytest.mark.unit
def test_005_accepts_senior_course_source_without_redundant_document_title():
    selected = ("LX0609-02-01-01", "LX0609-02-01-02")
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-07-15 13:48:49"}
            ],
            "admission_record": [],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_id": "upper-round-without-title",
                    "record_time": "2026-07-16 10:30:02",
                    "record_content": "上级医师查房记录正文。",
                }
            ],
        },
        selected_rule_ids=selected,
    )

    execution, reduced = _reduce_typed_basic(session, selected)

    assert execution.results == ()
    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert reduced[0].reason_code == "requirement_within_threshold"
    facts = dict(execution.customer_display_facts)
    assert "source_document_id" not in facts["LX0609-02-01-01"]
    assert facts["LX0609-02-01-01"]["elapsed_hours"] == 20.69
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-02-01-01", source_key="senior_course_record",
        document_id="upper-round-without-title",
    )
    # #07 B：无标题且无副高/主任职称依据的 senior_course_record 不得直接判 02-01-02 合规。
    assert reduced[1].final_state is CustomerFinalState.DATA_GAP
    assert reduced[1].reason_code == "required_field_missing"
    class _LLM:
        async def generate(self, _prompt: str) -> dict:
            raise AssertionError("结构化职称已明确时不应调用模型")

    selected = ("LX0609-02-01-02",)
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-07-15 13:48:49"}
            ],
            "admission_record": [],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_id": "explicit-senior-round-ref",
                    "document_title": "主任医师首次查房记录",
                    "record_time": "2026-07-16 10:30:02",
                    "record_content": "今日主任医师查房。",
                },
                {
                    "document_id": "generic-upper-round-ref",
                    "document_title": "上级医师查房记录",
                    "record_time": "2026-07-16 11:00:02",
                    "record_content": "今日上级医师查房。",
                },
            ],
        },
        selected_rule_ids=selected,
    )

    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=selected,
        decision_rule_ids=selected,
        evidence_payload=None,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=_LLM(),
    )
    assert not hasattr(execution, "__await__")
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=selected,
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )

    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert reduced[0].reason_code == "requirement_within_threshold"


@pytest.mark.unit
def test_006_future_semantic_candidate_does_not_call_llm_before_window_matures():
    class _LLM:
        async def generate(self, _prompt: str) -> dict:
            raise AssertionError("评价时点后的查房记录不得进入语义判定")

    selected = ("LX0609-02-01-02",)
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-07-15 13:48:49"}
            ],
            "admission_record": [],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_id": "future-upper-round-ref",
                    "document_title": "上级医师查房记录",
                    "record_time": "2026-07-17 10:30:02",
                    "record_content": "今日彭中主任医师联合神经疾病相关专业医师查房。",
                }
            ],
        },
        selected_rule_ids=selected,
        evaluation_as_of_date="2026-07-16",
    )

    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=selected,
        decision_rule_ids=selected,
        evidence_payload=None,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=_LLM(),
    )

    assert not hasattr(execution, "__await__")
    assert getattr(execution, "llm_call_count", 0) == 0
    assert execution.decisions[0].reason_code == "evaluation_window_not_mature"


@pytest.mark.unit
def test_006_recognizes_explicit_senior_round_role_from_customer_record_body():
    selected = ("LX0609-02-01-02",)
    session = _typed_basic_session(
        {
            "inpat_registration": [
                {"admission_datetime": "2026-08-13 10:13:00"}
            ],
            "admission_record": [],
            "daily_course_record": [],
            "senior_course_record": [
                {
                    "document_id": "zhang-yunhai-senior-round",
                    "record_time": "2026-08-14 09:30:38",
                    "record_content": (
                        "今日张云海副主任医师查房后指出:患者一般情况尚可。"
                    ),
                }
            ],
        },
        selected_rule_ids=selected,
        evaluation_as_of_date="2026-08-15",
    )

    execution, reduced = _reduce_typed_basic(session, selected)

    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert reduced[0].reason_code == "requirement_within_threshold"
    facts = dict(execution.customer_display_facts)
    assert "source_document_id" not in facts["LX0609-02-01-02"]
    assert facts["LX0609-02-01-02"]["elapsed_hours"] == 23.29
    _assert_selected_document_ref(
        execution, session, rule_id="LX0609-02-01-02", source_key="senior_course_record",
        document_id="zhang-yunhai-senior-round",
    )
    assert not hasattr(execution, "__await__")


@pytest.mark.unit
@pytest.mark.parametrize(("source_key", "title", "body"), [
    ("senior_course_record", "上级医师查房记录", ""),
    ("senior_course_record", "上级医生查房记录", "今日上级医师查房，病情稳定。"),
    ("senior_course_record", "", ""),
    ("daily_course_record", "上级医师查房记录", "今日查房，继续当前治疗。"),
    ("daily_course_record", "上级医师查房记录", "拟请相关专科主任医师会诊。"),
])
def test_006_customer_upper_round_identity_requires_no_name_title_or_model(source_key, title, body):
    """#07 B：通用标题“上级医师查房记录”缺少副高/主任医师及以上资质依据时，02-01-02 严禁直接判合规，必须输出数据不足。"""
    class NoModel:
        async def generate(self, *args, **kwargs):
            raise AssertionError("确定性职称缺口判定不应调用未注册模型")

    selected = ("LX0609-02-01-02",)
    session = _typed_basic_session({
        "inpat_registration": [{"admission_datetime": "2026-07-15 13:48:49"}],
        "admission_record": [], "daily_course_record": [], "senior_course_record": [],
        source_key: [{"document_id": "safe-upper-round-ref", "document_title": title,
                      "record_time": "2026-07-16 10:30:02", "record_content": body}],
    }, selected_rule_ids=selected, evaluation_as_of_date="2026-07-20")
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=selected, decision_rule_ids=selected, evidence_payload=None,
        evidence_snapshot=session.snapshot, evidence_materials=session.materials,
        llm_client=NoModel(),
    )
    assert not hasattr(execution, "__await__")
    assert getattr(execution, "llm_call_count", 0) == 0
    assert execution.decisions[0].evidence_state.value == "data_gap"
    assert execution.decisions[0].reason_code == "required_field_missing"
    _assert_selected_document_ref(execution, session, rule_id=selected[0],
                                  source_key=source_key, document_id="safe-upper-round-ref")


@pytest.mark.unit
@pytest.mark.parametrize(("record_time", "reason"), [
    ("2026-07-18 13:48:49", "requirement_within_threshold"),
    ("2026-07-18 13:48:50", "threshold_exceeded"),
    (None, "authoritative_time_missing"),
])
def test_006_customer_upper_round_keeps_72_hour_and_authoritative_time_checks(record_time, reason):
    """#07 B：核实为副高/主任医师查房后，严格保留 72 小时精确界线与权威时间缺失校验。"""
    selected = ("LX0609-02-01-02",)
    session = _typed_basic_session({
        "inpat_registration": [{"admission_datetime": "2026-07-15 13:48:49"}],
        "admission_record": [], "daily_course_record": [],
        "senior_course_record": [{"document_title": "副主任医师查房记录", "record_time": record_time}],
    }, selected_rule_ids=selected, evaluation_as_of_date="2026-07-20")
    execution, reduced = _reduce_typed_basic(session, selected)
    assert not hasattr(execution, "__await__")
    assert reduced[0].reason_code == reason


@pytest.mark.unit
def test_006_does_not_count_planned_upper_round_in_an_ordinary_daily_note():
    selected = ("LX0609-02-01-02",)
    session = _typed_basic_session({
        "inpat_registration": [{"admission_datetime": "2026-07-15 13:48:49"}],
        "admission_record": [], "senior_course_record": [],
        "daily_course_record": [{"document_title": "日常病程记录", "record_time": "2026-07-16 10:30:02",
                                  "record_content": "拟请上级医师查房。"}],
    }, selected_rule_ids=selected, evaluation_as_of_date="2026-07-20")
    _, reduced = _reduce_typed_basic(session, selected)
    assert reduced[0].final_state is CustomerFinalState.NON_COMPLIANT
    assert reduced[0].reason_code == "required_document_missing"


@pytest.mark.unit
def test_course_reader_uses_exact_coordinates_stable_order_and_safe_refs(monkeypatch):
    captured: list[tuple[str, dict]] = []

    class _Rows:
        def __init__(self, rows):
            self.rows = rows

        def mappings(self):
            return self

        def all(self):
            return list(self.rows)

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, statement, params):
            sql = str(statement)
            captured.append((sql, dict(params)))
            return _Rows(
                [
                    {
                        "document_id": "RAW-DOCUMENT-ID",
                        "document_title": "副主任医师查房记录",
                        "record_time": "2026-06-02 08:00:00",
                    }
                ]
            )

    class _Engine:
        def connect(self):
            return _Connection()

    monkeypatch.setattr(source_evidence_reader.bundle_assembly, "engine", _Engine())
    monkeypatch.setattr(
        source_evidence_reader.bundle_assembly,
        "_default_source_schema",
        lambda: "cdm",
    )
    monkeypatch.setattr(
        source_evidence_reader.bundle_assembly,
        "_get_table_columns",
        lambda *_args: {
            "institute_id",
            "patient_id",
            "visit_id",
            "document_id",
            "document_title",
            "record_time",
        },
    )
    monkeypatch.setattr(
        source_evidence_reader.bundle_assembly,
        "_qualified_table",
        lambda _schema, table: f'"cdm"."{table}"',
    )

    rows = source_evidence_reader.read_luxian_0609_course_round_timeline(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
    )

    assert len(captured) == 2
    for sql, params in captured:
        assert '"institute_id" = :institute_id' in sql
        assert '"patient_id" = :patient_id' in sql
        assert '"visit_id" = :visit_id' in sql
        assert sql.index('ORDER BY "record_time" ASC NULLS LAST') < sql.index("LIMIT")
        assert params["institute_id"] == "I"
        assert params["patient_id"] == "P"
        assert params["visit_id"] == "V"
        assert params["limit_rows"] == (
            source_evidence_reader._source_limit("daily_course_record") + 1
        )
    assert "RAW-DOCUMENT-ID" not in repr(rows)
    assert len(rows["daily_course_record"][0]["document_id"]) == 64


@pytest.mark.unit
def test_course_reader_rejects_truncated_source(monkeypatch):
    class _Rows:
        def mappings(self):
            return self

        def all(self):
            return [
                {
                    "document_id": f"doc-{index}",
                    "document_title": "主治医师查房记录",
                    "record_time": f"2026-06-0{index + 1} 08:00:00",
                }
                for index in range(3)
            ]

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _statement, params):
            assert params["limit_rows"] == 3
            return _Rows()

    class _Engine:
        def connect(self):
            return _Connection()

    monkeypatch.setattr(source_evidence_reader.bundle_assembly, "engine", _Engine())
    monkeypatch.setattr(
        source_evidence_reader.bundle_assembly,
        "_default_source_schema",
        lambda: "cdm",
    )
    monkeypatch.setattr(
        source_evidence_reader.bundle_assembly,
        "_get_table_columns",
        lambda *_args: {
            "institute_id",
            "patient_id",
            "visit_id",
            "document_id",
            "document_title",
            "record_time",
        },
    )
    monkeypatch.setattr(
        source_evidence_reader.bundle_assembly,
        "_qualified_table",
        lambda _schema, table: f'"cdm"."{table}"',
    )
    monkeypatch.setattr(source_evidence_reader, "_source_limit", lambda _source: 2)

    with pytest.raises(source_evidence_reader.SourceEvidenceTruncated):
        source_evidence_reader.read_luxian_0609_course_round_timeline(
            institute_id="I",
            patient_id="P",
            visit_id="V",
            source_schema=None,
        )


@pytest.mark.unit
def test_live_course_source_uses_private_time_only_rows_for_005_and_006(
    monkeypatch,
):
    """正式执行只读权威标题/时间，不把查房正文扩进共享证据。"""

    calls: list[dict] = []

    def _read(**kwargs):
        calls.append(kwargs)
        return {
            "daily_course_record": [
                {
                    "document_id": "safe-attending-ref",
                    "title": "主治医师首次查房记录",
                    "authored_at": "2026-06-02 08:00:00",
                    "source_table": "daily_course_record",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "safe-senior-ref",
                    "title": "副主任医师首次查房记录",
                    "authored_at": "2026-06-03 08:00:00",
                    "source_table": "senior_course_record",
                }
            ],
        }

    monkeypatch.setattr(basic_timeliness, "read_luxian_0609_course_round_timeline", _read)
    payload = {
        "programmatic_timeline": {
            "admission_time": "2026-06-01 08:00:00",
            "admission_time_basis": "timeline_primary_admission_datetime",
            "admission_time_trusted": True,
            "documents": {"daily_course_record": [{"raw_text": "MUST_STAY_PRIVATE"}]},
        }
    }

    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload=payload,
        institute_id="I",
        patient_id="P",
        visit_id="V",
    )

    assert [item["status"] for item in execution.results] == ["compliant", "compliant"]
    assert calls == [
        {
            "institute_id": "I",
            "patient_id": "P",
            "visit_id": "V",
            "source_schema": None,
        }
    ]
    assert payload["programmatic_timeline"]["documents"] == {
        "daily_course_record": [{"raw_text": "MUST_STAY_PRIVATE"}]
    }
    assert "MUST_STAY_PRIVATE" not in repr(execution.results)


@pytest.mark.unit
def test_basic_timeliness_consumes_shared_course_material_without_live_reader(
    monkeypatch,
):
    rows_by_source = {
        "daily_course_record": [
            {
                "document_id": "private-attending-id",
                "document_title": "主治医师首次查房记录",
                "record_time": "2026-06-02 08:00:00",
                "record_content": "private body",
            }
        ],
        "senior_course_record": [
            {
                "document_id": "private-senior-id",
                "document_title": "副主任医师首次查房记录",
                "record_time": "2026-06-03 08:00:00",
                "record_content": "private body",
            }
        ],
    }

    def read(**kwargs):
        source_key = kwargs["source_key"]
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows_by_source.get(source_key, []),
            truncated=False,
            limit_rows=50,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-07-16T12:00:00+08:00",
        row_reader=read,
        additional_source_keys=("daily_course_record", "senior_course_record"),
    )
    monkeypatch.setattr(
        basic_timeliness,
        "read_luxian_0609_course_round_timeline",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("shared material path must not query")
        ),
    )
    payload = {
        "programmatic_timeline": {
            "admission_time": "2026-06-01 08:00:00",
            "admission_time_basis": "timeline_primary_admission_datetime",
            "admission_time_trusted": True,
            "documents": {},
        }
    }

    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload=payload,
        institute_id="I",
        patient_id="P",
        visit_id="V",
        evidence_materials=session.materials,
    )

    assert [item["status"] for item in execution.results] == [
        "compliant",
        "compliant",
    ]
    assert "private body" not in repr(execution.results)


@pytest.mark.unit
def test_course_source_read_failure_is_data_gap_only_for_005_and_006(monkeypatch):
    """查房源读取异常必须失败关闭，且不改变001的既有确定性判断。"""

    def _raise(**_kwargs):
        raise RuntimeError("sensitive database failure")

    monkeypatch.setattr(basic_timeliness, "read_luxian_0609_course_round_timeline", _raise)
    payload = programmatic_evidence.build_programmatic_evidence_payload(
        bundle={
            "institute_id": "i",
            "patient_id": "p",
            "visit_id": "v",
            "timeline_facts": [
                {
                    "source_table": "inpat_registration",
                    "field": "admission_datetime",
                    "value": "2026-06-01 08:00:00",
                }
            ],
            "structured_context": {
                "documents": {
                    "admission_record": [
                        {
                            "source_table": "admission_record",
                            "record_time": "2026-06-02 08:00:00",
                        }
                    ]
                }
            },
        }
    )

    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload=payload,
        institute_id="I",
        patient_id="P",
        visit_id="V",
    )

    assert [item["status"] for item in execution.results] == [
        "compliant",
        "data_gap",
        "data_gap",
    ]
    assert {
        item["metadata"]["reason_code"] for item in execution.results[1:]
    } == {"course_source_read_unavailable"}
    assert "sensitive database failure" not in repr(execution.results)


@pytest.mark.unit
def test_missing_source_coordinates_fail_closed_for_005_and_006():
    payload = programmatic_evidence.build_programmatic_evidence_payload(
        bundle={
            "timeline_facts": [
                {
                    "source_table": "inpat_registration",
                    "field": "admission_datetime",
                    "value": "2026-06-01 08:00:00",
                }
            ],
            "structured_context": {"documents": {}},
        }
    )

    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload=payload,
    )

    assert [item["status"] for item in execution.results] == [
        "data_gap",
        "data_gap",
    ]
    assert {
        item["metadata"]["reason_code"] for item in execution.results
    } == {"course_source_read_unavailable"}


@pytest.mark.unit
@pytest.mark.parametrize(
    "first_course_rows",
    [
        [],
        [{"title": "首次病程记录", "authored_at": "2026-06-01 10:00:00"}],
        [
            {
                "title": "首次病程记录",
                "authored_at": "2026-06-01 10:00:00",
                "text_preview": "仅供列表展示的预览",
                "content_preview": "首次病程记录",
            }
        ],
        [
            {
                "title": "首次病程记录",
                "authored_at": "2026-06-01 10:00:00",
                "assembly_status": "partial",
                "source_fields": [{"field": "record_time"}],
                "sections": [],
                "data_quality_flags": ["body_missing"],
            }
        ],
        [
            {
                "title": "首次病程记录",
                "authored_at": "2026-06-01 10:00:00",
                "content": (
                    "source_table:first_course_record；文书类型：首次病程记录；"
                    "记录时间：2026-06-01 10:00:00；assembly_status:partial"
                ),
            }
        ],
        [
            {
                "title": "首次病程记录",
                "authored_at": "2026-06-01 10:00:00",
                "content": "首次病程记录 2026年06月01日10时00分00秒",
            }
        ],
    ],
)
def test_first_course_shell_or_missing_body_is_data_gap_without_content_echo(
    first_course_rows: list[dict],
):
    marker = "SHELL_MARKER_MUST_NOT_ECHO"
    rows = [dict(item, text_preview=marker) for item in first_course_rows]
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-02-01",),
        evidence_payload={
            "programmatic_timeline": {
                "admission_time": "2026-06-01 08:00:00",
                "documents": {"first_course_record": rows},
            }
        },
    )

    assert execution.planned_rule_ids == ("LX0609-01-02-01",)
    assert len(execution.results) == 1
    result = execution.results[0]
    assert result["status"] == "data_gap"
    assert (
        result["metadata"]["reason_code"]
        == "first_course_substantive_content_unavailable"
    )
    assert result["metadata"]["prompt_tokens"] == 0
    assert result["metadata"]["completion_tokens"] == 0
    assert result["metadata"]["total_tokens"] == 0
    assert marker not in repr(result)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("authored_at", "expected_status"),
    [
        ("2026-06-01 16:00:00", "compliant"),
        ("2026-06-01 16:01:00", "non_compliant"),
    ],
)
def test_first_course_substantive_body_keeps_eight_hour_boundary(
    authored_at: str,
    expected_status: str,
):
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-02-01",),
        evidence_payload={
            "programmatic_timeline": {
                "admission_time": "2026-06-01 08:00:00",
                "documents": {
                    "first_course_record": [
                        {
                            "title": "首次病程记录",
                            "authored_at": authored_at,
                            "content": "患者入院后完成病史采集、体格检查和初步诊疗分析，记录诊断依据及后续处理计划。",
                        }
                    ]
                },
            }
        },
    )

    assert execution.results[0]["status"] == expected_status
    assert execution.results[0]["metadata"]["total_tokens"] == 0


@pytest.mark.unit
@pytest.mark.parametrize("admission_time_trusted", [False, None])
def test_admission_anchor_rules_reject_untrusted_or_unattested_legal_datetime(
    admission_time_trusted: bool | None,
):
    timeline = {
        "admission_time": "2026-06-01 08:00:00",
        "documents": {
            "admission_record": [
                {"title": "入院记录", "authored_at": "2026-06-01 09:00:00"}
            ],
            "senior_course_record": [
                {
                    "title": "主治医师首次查房记录",
                    "author_title": "主治医师",
                    "authored_at": "2026-06-02 09:00:00",
                },
                {
                    "title": "主任医师首次查房记录",
                    "author_title": "主任医师",
                    "authored_at": "2026-06-03 09:00:00",
                },
            ],
        },
    }
    if admission_time_trusted is not None:
        timeline["admission_time_trusted"] = admission_time_trusted

    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload={"programmatic_timeline": timeline},
    )

    assert [item["status"] for item in execution.results] == ["data_gap"] * 3
    assert {
        item["metadata"]["reason_code"] for item in execution.results
    } == {"trusted_admission_anchor_unavailable"}
    assert all(item["metadata"]["total_tokens"] == 0 for item in execution.results)
    assert "2026-06-01" not in repr(execution.results)


@pytest.mark.unit
def test_untrusted_admission_anchor_does_not_change_002_or_004():
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-02-01", "LX0609-09-01-01"),
        evidence_payload={
            "programmatic_timeline": {
                "admission_time": "2026-06-01 08:00:00",
                "admission_time_trusted": False,
                "documents": {
                    "first_course_record": [
                        {
                            "title": "首次病程记录",
                            "authored_at": "2026-06-01 16:00:00",
                            "content": "患者入院后完成病史采集、体格检查、诊断分析及后续诊疗计划。",
                        }
                    ],
                    "rescue_record": [
                        {
                            "title": "抢救记录",
                            "authored_at": "2026-06-01 15:00:00",
                            "content": "抢救开始时间：2026-06-01 08:30；抢救结束时间：2026-06-01 09:00。",
                        }
                    ],
                },
            }
        },
    )

    assert [item["status"] for item in execution.results] == [
        "compliant",
        "compliant",
    ]
    assert all(item["metadata"]["total_tokens"] == 0 for item in execution.results)


@pytest.mark.unit
def test_admission_anchor_rules_reject_forged_trusted_flag_without_approved_basis():
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload={
            "programmatic_timeline": {
                "admission_time": "2026-06-01 08:00:00",
                "admission_time_basis": "caller_claimed_admission_time",
                "admission_time_trusted": True,
                "documents": {},
            }
        },
    )

    assert [item["status"] for item in execution.results] == ["data_gap"] * 3
    assert all(
        item["metadata"]["reason_code"]
        == "trusted_admission_anchor_unavailable"
        for item in execution.results
    )


@pytest.mark.unit
def test_admission_record_time_is_approved_for_0426_timeliness_rules(monkeypatch):
    monkeypatch.setattr(
        basic_timeliness,
        "read_luxian_0609_course_round_timeline",
        lambda **_kwargs: _private_course_rows(
            "2026-06-03 08:00:00", "2026-06-04 08:00:00"
        ),
    )
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload={
            "programmatic_timeline": {
                "admission_time": "2026-06-01 08:00:00",
                "admission_time_basis": "admission_record_record_time_fallback",
                "admission_time_trusted": False,
                "documents": {
                    "admission_record": [
                        {
                            "source_table": "admission_record",
                            "title": "入院记录",
                            "authored_at": "2026-06-01 08:00:00",
                        }
                    ],
                    "senior_course_record": [
                        {
                            "title": "主治医师首次查房记录",
                            "author_title": "主治医师",
                            "authored_at": "2026-06-03 08:00:00",
                        },
                        {
                            "title": "主任医师首次查房记录",
                            "author_title": "主任医师",
                            "authored_at": "2026-06-04 08:00:00",
                        },
                    ],
                },
            }
        },
        institute_id="I",
        patient_id="P",
        visit_id="V",
    )

    assert [item["status"] for item in execution.results] == [
        "compliant",
        "compliant",
        "compliant",
    ]
    assert all(item["metadata"]["total_tokens"] == 0 for item in execution.results)


@pytest.mark.unit
@pytest.mark.parametrize(
    "admission_rows",
    [
        [],
        [
            {
                "source_table": "admission_record",
                "title": "入院记录",
                "authored_at": "2026-06-01 09:00:00",
            }
        ],
        [
            {
                "source_table": "discharge_record",
                "title": "入院记录",
                "authored_at": "2026-06-01 08:00:00",
            }
        ],
    ],
)
def test_customer_approved_admission_basis_must_bind_same_admission_record_time(
    admission_rows: list[dict[str, str]],
):
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload={
            "programmatic_timeline": {
                "admission_time": "2026-06-01 08:00:00",
                "admission_time_basis": "admission_record_record_time_fallback",
                "admission_time_trusted": False,
                "documents": {
                    "admission_record": admission_rows,
                    "senior_course_record": [],
                },
            }
        },
    )

    assert [item["status"] for item in execution.results] == ["data_gap"] * 3
    assert {
        item["metadata"]["reason_code"] for item in execution.results
    } == {"trusted_admission_anchor_unavailable"}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("admission_record_time", "attending_time", "senior_time", "expected"),
    [
        (
            "2026-06-02 08:00:00",
            "2026-06-03 08:00:00",
            "2026-06-04 08:00:00",
            ["compliant", "compliant", "compliant"],
        ),
        (
            "2026-06-02 08:01:00",
            "2026-06-03 08:01:00",
            "2026-06-04 08:01:00",
            ["non_compliant", "non_compliant", "non_compliant"],
        ),
    ],
)
def test_trusted_admission_anchor_keeps_24_48_72_hour_boundaries(
    admission_record_time: str,
    attending_time: str,
    senior_time: str,
    expected: list[str],
    monkeypatch,
):
    monkeypatch.setattr(
        basic_timeliness,
        "read_luxian_0609_course_round_timeline",
        lambda **_kwargs: _private_course_rows(attending_time, senior_time),
    )
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=("LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02"),
        evidence_payload={
            "programmatic_timeline": {
                "admission_time": "2026-06-01 08:00:00",
                "admission_time_basis": "timeline_primary_admission_datetime",
                "admission_time_trusted": True,
                "documents": {
                    "admission_record": [
                        {"title": "入院记录", "authored_at": admission_record_time}
                    ],
                    "senior_course_record": [
                        {
                            "title": "主治医师首次查房记录",
                            "author_title": "主治医师",
                            "authored_at": attending_time,
                        },
                        {
                            "title": "主任医师首次查房记录",
                            "author_title": "主任医师",
                            "authored_at": senior_time,
                        },
                    ],
                },
            }
        },
        institute_id="I",
        patient_id="P",
        visit_id="V",
    )

    assert [item["status"] for item in execution.results] == expected
    assert all(item["metadata"]["total_tokens"] == 0 for item in execution.results)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("record_time", "expected_status"),
    [
        ("2026-06-01 15:00:00", "compliant"),
        ("2026-06-01 15:01:00", "non_compliant"),
    ],
)
def test_rescue_record_uses_strict_end_label_and_six_hour_boundary(
    record_time: str,
    expected_status: str,
):
    results = evaluate_luxian_0609_programmatic_rules(
        wrapper_rules=_rules("LX0609-09-01-01"),
        evidence_payload={
            "programmatic_timeline": {
                "documents": {
                    "rescue_record": [
                        {
                            "title": "抢救记录",
                            "authored_at": record_time,
                            "content": "抢救开始时间：2026-06-01 08:30；抢救结束时间：2026-06-01 09:00。",
                        }
                    ]
                }
            }
        },
    )

    assert len(results) == 1
    assert results[0]["status"] == expected_status
    assert results[0]["metadata"]["tokens_used"] == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "抢救结束，患者生命体征稳定。",
        "计划于2026-06-01 09:00结束抢救。",
        "抢救结束时间：",
        "记录完成时间：2026-06-01 09:00。",
    ],
)
def test_rescue_record_rejects_nonexact_or_missing_end_time(content: str):
    results = evaluate_luxian_0609_programmatic_rules(
        wrapper_rules=_rules("LX0609-09-01-01"),
        evidence_payload={
            "programmatic_timeline": {
                "documents": {
                    "rescue_record": [
                        {
                            "title": "抢救记录",
                            "authored_at": "2026-06-01 10:00:00",
                            "content": content,
                        }
                    ]
                }
            }
        },
    )

    assert results[0]["status"] == "data_gap"


@pytest.mark.unit
def test_native_basic_family_returns_five_results_in_catalog_order_without_llm(
    monkeypatch,
):
    monkeypatch.setattr(
        basic_timeliness,
        "read_luxian_0609_course_round_timeline",
        lambda **_kwargs: _private_course_rows(
            "2026-06-02 09:00:00", "2026-06-03 09:00:00"
        ),
    )
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=BASIC_TIMELINESS_RULE_IDS,
        evidence_payload={
            "programmatic_timeline": {
                "admission_time": "2026-06-01 08:00:00",
                "admission_time_basis": "timeline_primary_admission_datetime",
                "admission_time_trusted": True,
                "documents": {
                    "admission_record": [
                        {"title": "入院记录", "authored_at": "2026-06-01 09:00:00"}
                    ],
                    "first_course_record": [
                        {
                            "title": "首次病程记录",
                            "authored_at": "2026-06-01 10:00:00",
                            "content": "患者入院后已完成病史采集和体格检查，并记录诊断依据、鉴别诊断及后续诊疗计划。",
                        }
                    ],
                    "rescue_record": [],
                    "senior_course_record": [
                        {
                            "title": "主治医师首次查房记录",
                            "author_title": "主治医师",
                            "authored_at": "2026-06-02 09:00:00",
                        },
                        {
                            "title": "主任医师首次查房记录",
                            "author_title": "主任医师",
                            "authored_at": "2026-06-03 09:00:00",
                        },
                    ],
                },
            }
        },
        institute_id="I",
        patient_id="P",
        visit_id="V",
    )

    assert execution.planned_rule_ids == BASIC_TIMELINESS_RULE_IDS
    assert tuple(item["rule_id"] for item in execution.results) == BASIC_TIMELINESS_RULE_IDS
    assert [item["status"] for item in execution.results] == [
        "compliant",
        "compliant",
        "not_applicable",
        "compliant",
        "compliant",
    ]
    assert all(item["metadata"]["execution_source"] == "lx0609_native" for item in execution.results)
    assert all(int(item["metadata"].get("total_tokens") or 0) == 0 for item in execution.results)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_basic_family_enabled_removes_all_seven_legacy_rules_at_package_entry():
    evidence_payload = {
        "programmatic_timeline": {
            "admission_time": "2026-06-01 08:00:00",
            "documents": {
                "admission_record": [{"authored_at": "2026-06-01 09:00:00"}],
                "first_course_record": [{"authored_at": "2026-06-01 10:00:00"}],
                "rescue_record": [],
                "senior_course_record": [],
            },
        }
    }

    executable, context = await luxian_execution.prepare_luxian_0609_execution(
        rule_set_key="luxian_0609_qc_v1",
        prepared_rules=[{"rule_id": rule_id} for rule_id in _LEGACY_RULE_IDS],
        visit_id="visit-basic-native",
        medical_text="",
        evidence_payload=evidence_payload,
        llm_client=None,
        settings=_settings(basic_enabled=True),
        selected_customer_rule_ids=BASIC_TIMELINESS_RULE_IDS,
    )

    assert executable == []
    assert context.legacy_wrapper_rules == []
    assert tuple(item["rule_id"] for item in context.native_results) == BASIC_TIMELINESS_RULE_IDS
    assert context.package_plan is not None
    assert context.package_plan.bypassed_execution_rule_ids == _LEGACY_RULE_IDS


@pytest.mark.unit
@pytest.mark.asyncio
async def test_basic_family_flag_off_preserves_all_legacy_rules():
    raw_rules = [{"rule_id": rule_id} for rule_id in _LEGACY_RULE_IDS]

    executable, context = await luxian_execution.prepare_luxian_0609_execution(
        rule_set_key="luxian_0609_qc_v1",
        prepared_rules=raw_rules,
        visit_id="visit-basic-compatibility",
        medical_text="",
        evidence_payload={},
        llm_client=None,
        settings=_settings(basic_enabled=False),
        selected_customer_rule_ids=BASIC_TIMELINESS_RULE_IDS,
    )

    assert executable == raw_rules
    assert context.native_results == []
    assert [item["rule_id"] for item in context.legacy_wrapper_rules] == list(
        BASIC_TIMELINESS_RULE_IDS
    )
