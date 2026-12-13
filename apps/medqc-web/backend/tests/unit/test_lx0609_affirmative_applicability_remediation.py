"""生产协议（case-material-v1 + cdm-auto-v1）下正向可证不适用（affirmative_applicability）回归测试。

覆盖 6 条经严格审计确认的 A 类规则：
- LX0609-06-03-05 / LX0609-06-03-06：住院 <= 48 小时血/尿常规不适用
- LX0609-02-01-02：住院 < 72 小时最高级别上级医师首次查房未成熟不适用
- LX0609-02-01-03：住院 < 72 小时且无可见查房记录时稳定患者查房未成熟不适用
- LX0609-08-01-02 / LX0609-08-01-05：确认死亡记录排除普通出院带药/诊疗经过核对

同时验证：
- 所有 B 类多事件规则（如 LX0609-10-02-01）与显式排除的死亡规则（如 LX0609-04-02-09）保持原门控不变。
- 全部用例走真实冻结快照 -> 原生执行器 -> bind_and_reduce -> applicability_receipt -> canonical 聚合 -> 医生侧 envelope 投影，
  不连接数据库、不调用外部模型、不改写 coverage=unknown / can_judge_clinical_absence=False。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_context
from app.services.luxian_0609.applicability_receipt import build_applicability_receipt
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evaluation_horizon import (
    build_record_evaluation_horizon_snapshot,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.routine_lab_presence import (
    BLOOD_ITEMS,
    ITEM_SOURCE as ROUTINE_ITEM_SOURCE,
)
from app.services.luxian_0609.source_evidence_reader import (
    CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY,
    CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY,
    EVALUATION_HORIZON_SOURCE_KEY,
    SnapshotSourceRows,
    SourceEvidenceUnavailable,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.qc_workspace.canonical_result_store import (
    envelope_item_from_rule_result,
)

_DEFAULT_SOURCE_COLUMNS: dict[str, tuple[str, ...]] = {
    "inpat_registration": ("admission_datetime", "discharge_datetime", "record_content"),
    "admission_record": ("document_id", "admission_datetime", "record_time", "record_content"),
    "discharge_record": (
        "document_id",
        "document_title",
        "discharge_datetime",
        "discharge_condition",
        "discharge_order",
        "treatment_course",
        "record_content",
    ),
    "death_record": ("document_id", "death_datetime", "document_status", "record_content"),
    "daily_course_record": ("document_id", "document_title", "record_time", "record_content"),
    "senior_course_record": ("document_id", "document_title", "record_time", "record_content"),
    "first_course_record": ("document_id", "document_title", "record_time", "record_content"),
    "labtest_master": ("test_id", "report_datetime", "labtest_subject"),
    "labtest_item_report": ("test_id", "item_code", "item_name", "result", "report_time"),
    "inpat_nondrug_order": ("order_id", "order_name", "order_status", "prescribed_datetime"),
    "inpat_prescription": ("prescription_id", "order_type", "order_status"),
    "inpat_prescription_item": ("prescription_id", "generic_name"),
    "transfer_in_record": ("document_id", "record_time", "record_content"),
    "transfer_out_record": ("document_id", "record_time", "record_content"),
}


def _auto_material_state(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    status_overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """严格使用真实 describe_source 生成物理表 cdm-auto-v1（coverage=unknown, can_judge=False）。"""
    status_overrides = status_overrides or {}
    all_keys = {
        key.split(".")[0]
        for key in (set(_DEFAULT_SOURCE_COLUMNS) | set(rows_by_source) | set(status_overrides))
        if not key.startswith("evaluation_context.")
    }
    sources: dict[str, dict[str, Any]] = {}
    for key in sorted(all_keys):
        rows = list(rows_by_source.get(key, ()))
        columns = _DEFAULT_SOURCE_COLUMNS.get(key, ())
        status = status_overrides.get(key, "structure_ready")
        described = auto_scope.describe_source(columns, rows, status=status)
        assert described["protocol"] == "cdm-auto-v1"
        assert described["coverage"] == "unknown"
        assert described["can_judge_clinical_absence"] is False
        sources[key] = described
    return {
        "tables": {key: list(rows) for key, rows in rows_by_source.items()},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": sources,
        },
    }


def _make_row_reader(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    truncated_sources: Sequence[str] = (),
    unavailable_sources: Sequence[str] = (),
):
    truncated_set = set(truncated_sources)
    unavailable_set = set(unavailable_sources)

    def reader(**kwargs: Any) -> SnapshotSourceRows:
        source_key = kwargs["source_key"]
        if source_key in unavailable_set:
            raise SourceEvidenceUnavailable(f"{source_key}_unavailable")
        rows = tuple(rows_by_source.get(source_key, ()))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=source_key in truncated_set,
            limit_rows=50,
        )

    return reader


def _project_pipeline(
    *,
    rule_id: str,
    decisions: tuple[Any, ...],
    display_facts: Sequence[tuple[str, Mapping[str, Any]]],
    session: Any,
) -> tuple[Any, dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    reduced_tuple = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=decisions,
        expected_rule_ids=(rule_id,),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced = reduced_tuple[0]
    receipt = (
        build_applicability_receipt(
            decision=reduced,
            snapshot=session.snapshot,
            materials=session.materials,
        )
        if reduced.final_state.value == "not_applicable"
        else None
    )
    canonical = aggregate_luxian_0609_results(
        wrapper_rules=[{"rule_id": rule_id, "name": rule_id}],
        execution_results=[],
        reduced_decisions=reduced_tuple,
        delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
        customer_display_facts=tuple(display_facts),
        audit_context={
            "evidence_snapshot": session.snapshot,
            "evidence_materials": session.materials,
        },
    )[0]
    envelope = envelope_item_from_rule_result(canonical)
    return reduced, canonical, envelope, receipt


async def _run_rule_under_cdm_auto(
    *,
    rule_id: str,
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    horizon_rows: Sequence[Mapping[str, Any]] = (),
    created_at: str = "2026-06-05T10:00:00+08:00",
    evaluation_as_of_date: str | None = "2026-06-05",
    truncated_sources: Sequence[str] = (),
    unavailable_sources: Sequence[str] = (),
    status_overrides: Mapping[str, str] | None = None,
):
    effective_rows = dict(rows_by_source)
    effective_as_of = evaluation_as_of_date
    horizon_snapshot: Mapping[str, Any] | None = None
    if horizon_rows:
        horizon = dict(horizon_rows[0])
        basis = horizon.get("basis")
        if basis == "discharge_date":
            discharge_value = horizon.get("horizon_datetime") or horizon.get("horizon_date")
            effective_rows[CURRENT_VISIT_DISCHARGE_HORIZON_SOURCE_KEY] = [
                {"discharge_datetime": discharge_value}
            ]
            effective_as_of = None
            if rule_id == "LX0609-02-01-02":
                admit_value = (
                    (effective_rows.get("inpat_registration") or [{}])[0].get("admission_datetime")
                    or (effective_rows.get("admission_record") or [{}])[0].get("admission_datetime")
                    or "2026-06-01 08:00:00"
                )
                horizon_snapshot = build_record_evaluation_horizon_snapshot(
                    [
                        {
                            "record_id": "REC-AUTO",
                            "institute_id": "INST-AUTO",
                            "patient_id": "PAT-AUTO",
                            "visit_id": "VIS-AUTO",
                            "scope": "final",
                            "admission_datetime": admit_value,
                            "discharge_datetime": discharge_value,
                        }
                    ],
                    task_frozen_date=created_at[:10],
                )[0]
        elif basis == "evaluation_as_of":
            effective_as_of = horizon.get("horizon_date") or effective_as_of
    state = _auto_material_state(
        effective_rows,
        status_overrides=status_overrides,
    )
    reader = _make_row_reader(
        effective_rows,
        truncated_sources=truncated_sources,
        unavailable_sources=unavailable_sources,
    )
    with snapshot_context.activate(state):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=(rule_id,),
            institute_id="INST-AUTO",
            patient_id="PAT-AUTO",
            visit_id="VIS-AUTO",
            source_schema=None,
            created_at=created_at,
            evaluation_as_of_date=effective_as_of,
            evaluation_horizon_snapshot=horizon_snapshot,
            row_reader=reader,
        )
        if rule_id in {"LX0609-06-03-05", "LX0609-06-03-06"}:
            execution = await execute_luxian_0609_native_exam_lab_rules(
                rule_ids=(rule_id,),
                decision_rule_ids=(rule_id,),
                wrapper_rules=[{"rule_id": rule_id}],
                evidence_payload=None,
                llm_client=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        elif rule_id == "LX0609-02-01-02":
            execution = execute_luxian_0609_native_basic_timeliness(
                rule_ids=(rule_id,),
                decision_rule_ids=(rule_id,),
                evidence_payload=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        elif rule_id == "LX0609-02-01-03":
            execution = await execute_luxian_0609_native_course_quality_rules(
                rule_ids=(rule_id,),
                decision_rule_ids=(rule_id,),
                wrapper_rules=[{"rule_id": rule_id}],
                evidence_payload=None,
                institute_id="INST-AUTO",
                patient_id="PAT-AUTO",
                visit_id="VIS-AUTO",
                source_schema=None,
                llm_client=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        else:
            execution = await execute_luxian_0609_native_extended_document_rules(
                rule_ids=(rule_id,),
                decision_rule_ids=(rule_id,),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                llm_client=None,
            )
        reduced, canonical, envelope, receipt = _project_pipeline(
            rule_id=rule_id,
            decisions=execution.decisions,
            display_facts=execution.customer_display_facts,
            session=session,
        )
    return execution.decisions[0], reduced, canonical, envelope, receipt


# ---------------------------------------------------------------------------
# 1. LX0609-06-03-05 & LX0609-06-03-06：住院 <= 48 小时血/尿常规不适用
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("rule_id", ("LX0609-06-03-05", "LX0609-06-03-06"))
@pytest.mark.parametrize(
    ("horizon_row", "expected_status", "expected_reason", "expect_affirmative"),
    [
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-03",
                "horizon_datetime": "2026-06-03 07:59:59",
            },
            "not_applicable",
            "trigger_absent_complete",
            True,
        ),
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-03",
                "horizon_datetime": "2026-06-03 08:00:00",
            },
            "not_applicable",
            "trigger_absent_complete",
            True,
        ),
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-03",
                "horizon_datetime": "2026-06-03 08:00:01",
            },
            "data_gap",
            "source_readiness_unproven",
            False,
        ),
        (
            {"basis": "evaluation_as_of", "horizon_date": "2026-06-02"},
            "not_applicable",
            "trigger_absent_complete",
            True,
        ),
        (
            {"basis": "evaluation_as_of", "horizon_date": "2026-06-03"},
            "data_gap",
            "authoritative_time_missing",
            False,
        ),
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-01",
                "horizon_datetime": "2026-06-01 07:59:59",
            },
            "data_gap",
            "authoritative_time_missing",
            False,
        ),
    ],
    ids=(
        "before_48h_exact",
        "at_48h_exact_inclusive",
        "after_48h_1s_data_gap",
        "date_only_strictly_within_48h",
        "date_only_straddling_48h_boundary",
        "horizon_before_admission_conflict",
    ),
)
async def test_routine_lab_48h_affirmative_boundaries_under_cdm_auto(
    rule_id, horizon_row, expected_status, expected_reason, expect_affirmative
):
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
    }
    raw, reduced, canonical, envelope, receipt = await _run_rule_under_cdm_auto(
        rule_id=rule_id,
        rows_by_source=rows,
        horizon_rows=(horizon_row,),
    )
    assert reduced.final_state.value == expected_status
    assert reduced.reason_code == expected_reason
    assert reduced.affirmative_applicability is expect_affirmative
    assert raw.affirmative_applicability is expect_affirmative
    assert canonical["status"] == expected_status
    assert envelope["status"] == expected_status
    if expect_affirmative:
        assert receipt is not None
        assert receipt["affirmative_applicability"] is True
        depended = {
            item["source_key"] for item in receipt["source_checks"] if item["depended_on"]
        }
        assert depended == {"inpat_registration", EVALUATION_HORIZON_SOURCE_KEY}


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("rule_id", ("LX0609-06-03-05", "LX0609-06-03-06"))
async def test_routine_lab_48h_admission_record_fallback_and_negative_controls(rule_id):
    horizon = (
        {
            "basis": "discharge_date",
            "horizon_date": "2026-06-02",
            "horizon_datetime": "2026-06-02 20:00:00",
        },
    )
    # 1) 空 inpat_registration 回退到 admission_record 仍可正向证明 <=48h。
    _, reduced_fb, canonical_fb, envelope_fb, receipt_fb = await _run_rule_under_cdm_auto(
        rule_id=rule_id,
        rows_by_source={
            "admission_record": [
                {
                    "document_id": "ADM-FB-1",
                    "admission_datetime": "2026-06-01 08:00:00",
                    "record_content": "入院记录正文",
                }
            ]
        },
        horizon_rows=horizon,
    )
    assert reduced_fb.final_state.value == "not_applicable"
    assert reduced_fb.affirmative_applicability is True
    assert canonical_fb["status"] == "not_applicable"
    assert envelope_fb["status"] == "not_applicable"
    assert receipt_fb is not None
    assert {
        item["source_key"] for item in receipt_fb["source_checks"] if item["depended_on"]
    } == {"admission_record", EVALUATION_HORIZON_SOURCE_KEY}

    # 2) 移除正向入院时间 -> data_gap
    _, reduced_zero, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id=rule_id, rows_by_source={}, horizon_rows=horizon
    )
    assert reduced_zero.final_state.value == "data_gap"
    assert reduced_zero.affirmative_applicability is False

    # 3) 非空来源但无入院时间 -> data_gap
    _, reduced_notime, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id=rule_id,
        rows_by_source={"inpat_registration": [{"admission_datetime": None}]},
        horizon_rows=horizon,
    )
    assert reduced_notime.final_state.value == "data_gap"
    assert reduced_notime.reason_code == "authoritative_time_missing"

    # 4) 必需来源截断 -> 保留 source_truncated
    _, reduced_trunc, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id=rule_id,
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "labtest_master": [{"test_id": "T-TRUNC", "report_datetime": "2026-06-02 10:00:00"}],
        },
        horizon_rows=horizon,
        truncated_sources=("labtest_master",),
    )
    assert reduced_trunc.final_state.value == "data_gap"
    assert reduced_trunc.reason_code == "source_truncated"

    # 4b) 冲突入院锚点 -> authoritative_time_conflict
    _, reduced_conflict, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id=rule_id,
        rows_by_source={
            "inpat_registration": [
                {"admission_datetime": "2026-06-01 08:00:00"},
                {"admission_datetime": "2026-06-01 12:00:00"},
            ]
        },
        horizon_rows=horizon,
    )
    assert reduced_conflict.final_state.value == "data_gap"
    assert reduced_conflict.reason_code == "authoritative_time_conflict"
    assert reduced_conflict.affirmative_applicability is False

    # 5) 超过 48 小时且具备完整血常规组合 -> 合规无回归（仅检验血常规组合）
    if rule_id == "LX0609-06-03-05":
        when = "2026-06-03 12:00:00"
        panel_rows = [
            {
                "test_id": "T-BLOOD-1",
                "document_id": f"ITEM-{code}",
                "item_code": code,
                "item_name": name,
                "result": "5.2",
                "report_time": when,
            }
            for code, name in BLOOD_ITEMS.items()
        ]
        _, reduced_ok, canonical_ok, envelope_ok, _ = await _run_rule_under_cdm_auto(
            rule_id=rule_id,
            rows_by_source={
                "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
                "labtest_master": [
                    {
                        "test_id": "T-BLOOD-1",
                        "report_datetime": when,
                        "labtest_subject": "临检",
                    }
                ],
                "labtest_item_report": panel_rows,
                ROUTINE_ITEM_SOURCE: panel_rows,
            },
            horizon_rows=(
                {
                    "basis": "discharge_date",
                    "horizon_date": "2026-06-04",
                    "horizon_datetime": "2026-06-04 08:00:00",
                },
            ),
        )
        assert reduced_ok.final_state.value == "compliant"
        assert canonical_ok["status"] == "compliant"
        assert envelope_ok["status"] == "compliant"


# ---------------------------------------------------------------------------
# 2. LX0609-02-01-02：住院 < 72 小时最高级别上级医师首次查房未成熟不适用
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("horizon_row", "expected_status", "expected_reason", "expect_affirmative"),
    [
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-04",
                "horizon_datetime": "2026-06-04 07:59:59",
            },
            "not_applicable",
            "evaluation_window_not_mature",
            True,
        ),
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-04",
                "horizon_datetime": "2026-06-04 08:00:00",
            },
            "data_gap",
            "source_readiness_unproven",
            False,
        ),
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-04",
                "horizon_datetime": "2026-06-04 08:00:01",
            },
            "data_gap",
            "source_readiness_unproven",
            False,
        ),
        (
            {"basis": "evaluation_as_of", "horizon_date": "2026-06-03"},
            "not_applicable",
            "evaluation_window_not_mature",
            True,
        ),
        (
            {"basis": "evaluation_as_of", "horizon_date": "2026-06-04"},
            "data_gap",
            "source_readiness_unproven",
            False,
        ),
        (
            {"basis": "discharge_date", "horizon_date": "2026-06-04"},
            "data_gap",
            "authoritative_time_missing",
            False,
        ),
    ],
    ids=(
        "before_72h_exact",
        "at_72h_exact_strict_lt_data_gap",
        "after_72h_1s_data_gap",
        "date_only_strictly_before_deadline_day",
        "date_only_as_of_straddling_72h_day",
        "date_only_discharge_straddling_72h_day",
    ),
)
async def test_020102_72h_affirmative_boundaries_under_cdm_auto(
    horizon_row, expected_status, expected_reason, expect_affirmative
):
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
    }
    raw, reduced, canonical, envelope, receipt = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02",
        rows_by_source=rows,
        horizon_rows=(horizon_row,),
    )
    assert reduced.final_state.value == expected_status
    assert reduced.reason_code == expected_reason
    assert reduced.affirmative_applicability is expect_affirmative
    assert raw.affirmative_applicability is expect_affirmative
    assert canonical["status"] == expected_status
    assert envelope["status"] == expected_status
    if expect_affirmative:
        assert receipt is not None
        assert receipt["affirmative_applicability"] is True
        depended = {
            item["source_key"] for item in receipt["source_checks"] if item["depended_on"]
        }
        assert depended == {"inpat_registration", EVALUATION_HORIZON_SOURCE_KEY}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_020102_72h_negative_controls_and_existing_compliant_regression():
    short_horizon = (
        {
            "basis": "discharge_date",
            "horizon_date": "2026-06-03",
            "horizon_datetime": "2026-06-03 08:00:00",
        },
    )
    # 1) 空登记回退 admission_record 仍正向不适用
    _, reduced_fb, _, _, receipt_fb = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02",
        rows_by_source={
            "admission_record": [
                {
                    "document_id": "ADM-020102",
                    "admission_datetime": "2026-06-01 08:00:00",
                    "record_content": "入院记录正文",
                }
            ]
        },
        horizon_rows=short_horizon,
    )
    assert reduced_fb.final_state.value == "not_applicable"
    assert reduced_fb.affirmative_applicability is True
    assert receipt_fb is not None

    # 2) 无入院锚点 -> data_gap
    _, reduced_zero, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02",
        rows_by_source={},
        horizon_rows=short_horizon,
    )
    assert reduced_zero.final_state.value == "data_gap"

    # 3) daily_course_record 真实截断 -> 保留 source_truncated
    _, reduced_trunc, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "DC-TRUNC",
                    "document_title": "日常病程记录",
                    "record_time": "2026-06-02 09:00:00",
                    "record_content": "日常病程正文",
                }
            ],
        },
        horizon_rows=short_horizon,
        truncated_sources=("daily_course_record",),
    )
    assert reduced_trunc.final_state.value == "data_gap"
    assert reduced_trunc.reason_code == "source_truncated"

    # 4) 存在早于入院时间的上级查房记录（时间冲突）-> 不得判 not_applicable
    _, reduced_before, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "senior_course_record": [
                {
                    "document_id": "SR-BEFORE",
                    "document_title": "主任医师首次查房记录",
                    "record_time": "2026-05-31 20:00:00",
                    "record_content": "主任医师查房内容",
                }
            ],
        },
        horizon_rows=short_horizon,
    )
    assert reduced_before.final_state.value == "data_gap"
    assert reduced_before.affirmative_applicability is False

    # 5) 72h 内已有合规上级医师查房 -> 仍判 compliant（不回归）
    _, reduced_ok, canonical_ok, envelope_ok, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "senior_course_record": [
                {
                    "document_id": "SR-OK",
                    "document_title": "副主任医师首次查房记录",
                    "record_time": "2026-06-02 09:00:00",
                    "record_content": "副主任医师查房内容",
                }
            ],
        },
        horizon_rows=short_horizon,
    )
    assert reduced_ok.final_state.value == "compliant"
    assert canonical_ok["status"] == "compliant"
    assert envelope_ok["status"] == "compliant"

    # 6) 存在晚于 72h 的上级查房记录（与 <72h 终点矛盾）-> 不得误判不适用，保持 data_gap
    _, reduced_overdue, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "senior_course_record": [
                {
                    "document_id": "SR-AFTER-72H",
                    "document_title": "副主任医师首次查房记录",
                    "record_time": "2026-06-05 10:00:00",
                    "record_content": "副主任医师查房内容",
                }
            ],
        },
        horizon_rows=short_horizon,
    )
    assert reduced_overdue.final_state.value == "data_gap"
    assert reduced_overdue.affirmative_applicability is False

    # 7) 72h 内存在级别不明的查房病程（CourseRoundRole.AMBIGUOUS -> ambiguous_before_deadline）-> 保持 data_gap
    _, reduced_ambig, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "DC-AMBIG",
                    "document_title": "查房记录",
                    "record_time": "2026-06-02 09:00:00",
                    "record_content": "今日上级查房，患者生命体征平稳，继续观察。",
                }
            ],
        },
        horizon_rows=short_horizon,
    )
    assert reduced_ambig.final_state.value == "data_gap"
    assert reduced_ambig.affirmative_applicability is False


# ---------------------------------------------------------------------------
# 3. LX0609-02-01-03：住院 < 72 小时且无可见查房记录时稳定查房未成熟不适用
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("horizon_row", "expected_status", "expected_reason", "expect_affirmative"),
    [
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-04",
                "horizon_datetime": "2026-06-04 07:59:59",
            },
            "not_applicable",
            "evaluation_window_not_mature",
            True,
        ),
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-04",
                "horizon_datetime": "2026-06-04 08:00:00",
            },
            "data_gap",
            "source_readiness_unproven",
            False,
        ),
        (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-06-04",
                "horizon_datetime": "2026-06-04 08:00:01",
            },
            "data_gap",
            "source_readiness_unproven",
            False,
        ),
        (
            {"basis": "evaluation_as_of", "horizon_date": "2026-06-03"},
            "not_applicable",
            "evaluation_window_not_mature",
            True,
        ),
        (
            {"basis": "evaluation_as_of", "horizon_date": "2026-06-04"},
            "data_gap",
            "source_readiness_unproven",
            False,
        ),
    ],
    ids=(
        "before_72h_exact",
        "at_72h_exact_strict_lt_data_gap",
        "after_72h_1s_data_gap",
        "date_only_strictly_before_deadline_day",
        "date_only_straddling_72h_day",
    ),
)
async def test_020103_72h_affirmative_boundaries_under_cdm_auto(
    horizon_row, expected_status, expected_reason, expect_affirmative
):
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
        CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
    }
    raw, reduced, canonical, envelope, receipt = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-03",
        rows_by_source=rows,
        horizon_rows=(horizon_row,),
    )
    assert reduced.final_state.value == expected_status
    assert reduced.reason_code == expected_reason
    assert reduced.affirmative_applicability is expect_affirmative
    assert raw.affirmative_applicability is expect_affirmative
    assert canonical["status"] == expected_status
    assert envelope["status"] == expected_status
    if expect_affirmative:
        assert receipt is not None
        assert receipt["affirmative_applicability"] is True
        depended = {
            item["source_key"] for item in receipt["source_checks"] if item["depended_on"]
        }
        assert depended == {"inpat_registration", EVALUATION_HORIZON_SOURCE_KEY}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_020103_72h_negative_controls_and_reverse_triggers():
    short_horizon = (
        {
            "basis": "discharge_date",
            "horizon_date": "2026-06-03",
            "horizon_datetime": "2026-06-03 08:00:00",
        },
    )
    # 1) 住院 <72h 但已有病危/病重医嘱 -> 仍优先走 eligibility_not_met
    _, reduced_unstable, canonical_unstable, envelope_unstable, _ = (
        await _run_rule_under_cdm_auto(
            rule_id="LX0609-02-01-03",
            rows_by_source={
                "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
                "inpat_nondrug_order": [{"order_id": "O-CRIT", "order_name": "病危"}],
                CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [{"present": True}],
            },
            horizon_rows=short_horizon,
        )
    )
    assert reduced_unstable.final_state.value == "not_applicable"
    assert reduced_unstable.reason_code == "eligibility_not_met"
    assert canonical_unstable["status"] == "not_applicable"
    assert envelope_unstable["status"] == "not_applicable"

    # 2) 住院 <72h 但已存在可见查房记录且非药医嘱覆盖未知 -> 保持 data_gap（无法区分稳定合规与病危不适用）
    _, reduced_with_round, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-03",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "ROUND-1",
                    "document_title": "查房记录",
                    "record_time": "2026-06-02 09:00:00",
                    "record_content": "今日查房：病情平稳。",
                }
            ],
            CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
        },
        horizon_rows=short_horizon,
    )
    assert reduced_with_round.final_state.value == "data_gap"
    assert reduced_with_round.reason_code == "source_readiness_unproven"
    assert reduced_with_round.affirmative_applicability is False

    # 3) 住院 <72h 但存在缺时间实质查房记录 -> 保持 data_gap
    _, reduced_untimed, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-03",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "ROUND-NOTIME",
                    "document_title": "查房记录",
                    "record_time": None,
                    "record_content": "今日查房：病情平稳。",
                }
            ],
            CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
        },
        horizon_rows=short_horizon,
    )
    assert reduced_untimed.final_state.value == "data_gap"

    # 4) 空登记回退 admission_record 仍正向不适用
    _, reduced_fb, _, _, receipt_fb = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-03",
        rows_by_source={
            "admission_record": [
                {
                    "document_id": "ADM-020103",
                    "admission_datetime": "2026-06-01 08:00:00",
                    "record_content": "入院记录正文",
                }
            ],
            CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
        },
        horizon_rows=short_horizon,
    )
    assert reduced_fb.final_state.value == "not_applicable"
    assert reduced_fb.affirmative_applicability is True
    assert receipt_fb is not None

    # 5) 必需来源截断 -> 保留 source_truncated
    _, reduced_trunc, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-03",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "DC-TRUNC-007",
                    "document_title": "日常病程记录",
                    "record_time": "2026-06-02 09:00:00",
                    "record_content": "日常病程正文",
                }
            ],
            CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
        },
        horizon_rows=short_horizon,
        truncated_sources=("daily_course_record",),
    )
    assert reduced_trunc.final_state.value == "data_gap"
    assert reduced_trunc.reason_code == "source_truncated"

    # 6) 存在晚于 <72h 终点的查房记录（与短住院终点冲突）-> 保持 data_gap，不得判不适用
    _, reduced_after_horizon, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-03",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "ROUND-AFTER-HORIZON",
                    "document_title": "查房记录",
                    "record_time": "2026-06-05 10:00:00",
                    "record_content": "今日查房：病情平稳。",
                }
            ],
            CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
        },
        horizon_rows=short_horizon,
    )
    assert reduced_after_horizon.final_state.value == "data_gap"
    assert reduced_after_horizon.affirmative_applicability is False

    # 7) 纯日期 <72h 终点当天存在查房记录 -> 保持 data_gap，不得判不适用
    _, reduced_on_horizon_day, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-03",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "ROUND-SAME-DAY",
                    "document_title": "查房记录",
                    "record_time": "2026-06-03 09:00:00",
                    "record_content": "今日查房：病情平稳。",
                }
            ],
            CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
        },
        horizon_rows=({"basis": "evaluation_as_of", "horizon_date": "2026-06-03"},),
    )
    assert reduced_on_horizon_day.final_state.value == "data_gap"
    assert reduced_on_horizon_day.affirmative_applicability is False

    # 6) 缺入院锚点 -> data_gap
    _, reduced_zero, _, _, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-03",
        rows_by_source={CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: []},
        horizon_rows=short_horizon,
    )
    assert reduced_zero.final_state.value == "data_gap"


# ---------------------------------------------------------------------------
# 4. LX0609-08-01-02 & LX0609-08-01-05：确认死亡记录排除普通出院核对
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rule_id", "expected_na_reason"),
    [
        ("LX0609-08-01-02", "trigger_absent_complete"),
        ("LX0609-08-01-05", "eligibility_not_met"),
    ],
)
@pytest.mark.parametrize(
    ("scenario", "expected_status", "expect_affirmative"),
    [
        ("confirmed_death", "not_applicable", True),
        ("zero_rows", "data_gap", False),
        ("ghost_death_row", "data_gap", False),
        ("void_death_status", "data_gap", False),
        ("held_death_row", "data_gap", False),
        ("duplicate_conflicting_death_id", "data_gap", False),
        ("conflicting_death_times", "data_gap", False),
        ("conflicting_alive_discharge_condition", "data_gap", False),
        ("conflicting_alive_registration_status", "data_gap", False),
        ("death_truncated", "data_gap", False),
        ("discharge_truncated", "data_gap", False),
        ("registration_table_missing", "data_gap", False),
    ],
)
async def test_080102_080105_confirmed_death_affirmative_matrix_under_cdm_auto(
    rule_id, expected_na_reason, scenario, expected_status, expect_affirmative
):
    rows: dict[str, list[dict[str, Any]]] = {}
    truncated: tuple[str, ...] = ()
    status_overrides: dict[str, str] = {}

    base_death = {
        "document_id": "DEATH-1",
        "death_datetime": "2026-06-03 10:00:00",
        "record_content": "患者临床死亡，死亡时间：2026-06-03 10:00:00。",
    }
    if scenario == "confirmed_death":
        rows["death_record"] = [base_death]
    elif scenario == "zero_rows":
        pass
    elif scenario == "ghost_death_row":
        rows["death_record"] = [{"document_id": "DEATH-GHOST", "death_datetime": None, "record_content": ""}]
    elif scenario == "void_death_status":
        rows["death_record"] = [{**base_death, "document_status": "已作废"}]
    elif scenario == "held_death_row":
        rows["death_record"] = [{**base_death, "validation_material_state": "held"}]
    elif scenario == "duplicate_conflicting_death_id":
        rows["death_record"] = [
            base_death,
            {**base_death, "record_content": "另一版本不同正文"},
        ]
    elif scenario == "conflicting_death_times":
        rows["death_record"] = [
            base_death,
            {
                "document_id": "DEATH-2",
                "death_datetime": "2026-06-04 11:00:00",
                "record_content": "死亡时间：2026-06-04 11:00:00。",
            },
        ]
    elif scenario == "conflicting_alive_discharge_condition":
        rows["death_record"] = [base_death]
        rows["discharge_record"] = [
            {
                "document_id": "DIS-ALIVE",
                "discharge_condition": "好转",
                "discharge_order": "出院带药：阿司匹林。",
                "treatment_course": "患者好转出院。",
            }
        ]
    elif scenario == "conflicting_alive_registration_status":
        rows["death_record"] = [base_death]
        rows["inpat_registration"] = [{"discharge_status": "治愈"}]
    elif scenario == "death_truncated":
        rows["death_record"] = [base_death]
        truncated = ("death_record",)
    elif scenario == "discharge_truncated":
        rows["death_record"] = [base_death]
        rows["discharge_record"] = [
            {
                "document_id": "DIS-TRUNC",
                "discharge_datetime": "2026-06-03 10:00:00",
                "record_content": "截断出院记录",
            }
        ]
        truncated = ("discharge_record",)
    elif scenario == "registration_table_missing":
        rows["death_record"] = [base_death]
        status_overrides = {"inpat_registration": "table_missing"}

    raw, reduced, canonical, envelope, receipt = await _run_rule_under_cdm_auto(
        rule_id=rule_id,
        rows_by_source=rows,
        truncated_sources=truncated,
        status_overrides=status_overrides,
    )
    assert reduced.final_state.value == expected_status
    assert reduced.affirmative_applicability is expect_affirmative
    assert raw.affirmative_applicability is expect_affirmative
    assert canonical["status"] == expected_status
    assert envelope["status"] == expected_status
    if expect_affirmative:
        assert reduced.reason_code == expected_na_reason
        assert receipt is not None
        assert receipt["affirmative_applicability"] is True
        depended = {
            item["source_key"] for item in receipt["source_checks"] if item["depended_on"]
        }
        assert depended == {"death_record"}
    if scenario in {"death_truncated", "discharge_truncated"}:
        assert reduced.reason_code == "source_truncated"
    if scenario in {
        "conflicting_alive_discharge_condition",
        "conflicting_alive_registration_status",
    }:
        assert reduced.reason_code == "association_failed"
    if scenario in {"conflicting_death_times", "duplicate_conflicting_death_id"}:
        assert reduced.reason_code == "authoritative_time_conflict"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_080102_confirmed_death_blocks_when_active_discharge_prescription_conflicts():
    _, reduced, canonical, envelope, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-08-01-02",
        rows_by_source={
            "death_record": [
                {
                    "document_id": "DEATH-RX",
                    "death_datetime": "2026-06-03 10:00:00",
                    "record_content": "患者临床死亡。",
                }
            ],
            "inpat_prescription": [
                {
                    "prescription_id": "RX-CONFLICT",
                    "order_type": "出院带药",
                    "order_status": "执行",
                }
            ],
            "inpat_prescription_item": [
                {
                    "prescription_id": "RX-CONFLICT",
                    "generic_name": "阿司匹林肠溶片",
                }
            ],
        },
    )
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "association_failed"
    assert reduced.affirmative_applicability is False
    assert canonical["status"] == "data_gap"
    assert envelope["status"] == "data_gap"


# ---------------------------------------------------------------------------
# 5. 非 A 类边界保护：B 类多事件规则与显式排除的死亡规则保持原门控不变
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_class_b_100201_single_immature_transfer_remains_data_gap_under_cdm_auto():
    # 多事件转科医嘱表 coverage=unknown：单条 <24h 转科医嘱无法排除更早未取全的成熟转科事件。
    _, reduced, canonical, envelope, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-10-02-01",
        rows_by_source={
            "inpat_nondrug_order": [
                {
                    "order_id": "TR-1",
                    "order_name": "转科至心内科",
                    "order_status": "执行",
                    "prescribed_datetime": "2026-06-05 04:00:00",
                }
            ]
        },
        horizon_rows=(
            {
                "basis": "evaluation_as_of",
                "horizon_date": "2026-06-05",
                "horizon_datetime": "2026-06-05 10:00:00",
            },
        ),
    )
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "source_readiness_unproven"
    assert reduced.affirmative_applicability is False
    assert canonical["status"] == "data_gap"
    assert envelope["status"] == "data_gap"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_excluded_g2_g5_death_rule_040209_remains_untouched_under_cdm_auto():
    # G2-G5 死亡规则本轮显式排除，不修改其执行行为。
    _, reduced, canonical, envelope, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-04-02-09",
        rows_by_source={
            "discharge_record": [
                {
                    "document_id": "DIS-ORD-1",
                    "document_title": "出院记录",
                    "discharge_datetime": "2026-06-03 10:00:00",
                    "record_time": "2026-06-03 12:00:00",
                    "record_content": "患者好转出院。",
                }
            ]
        },
    )
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "source_readiness_unproven"
    assert reduced.affirmative_applicability is False
    assert canonical["status"] == "data_gap"
    assert envelope["status"] == "data_gap"


# ---------------------------------------------------------------------------
# 6. Codex PR #184 首轮复审 4 项 P1（12 项独立反例 + 扩展变体）永久回归
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule_id",
    [
        "LX0609-06-03-05",
        "LX0609-06-03-06",
        "LX0609-02-01-02",
        "LX0609-02-01-03",
    ],
)
@pytest.mark.parametrize(
    ("case_name", "adm_extra", "dis_rows", "expected_status", "expected_affirmative"),
    [
        ("valid_admission_control", {"document_title": "入院记录"}, (), "not_applicable", True),
        ("void_admission_title", {"document_title": "入院记录（已作废）"}, (), "data_gap", False),
        ("draft_admission_status", {"document_title": "入院记录", "document_status": "草稿"}, (), "data_gap", False),
        ("cancelled_admission_status", {"document_title": "入院记录", "document_status": "已取消"}, (), "data_gap", False),
        ("held_admission_version", {"document_title": "入院记录", "validation_material_state": "held"}, (), "data_gap", False),
        (
            "void_discharge_horizon_source",
            {"document_title": "入院记录"},
            (
                {
                    "document_id": "DIS-VOID",
                    "document_title": "出院记录（已作废）",
                    "discharge_datetime": "2026-06-03 08:00:00",
                    "record_content": "患者好转出院。",
                },
            ),
            "data_gap",
            False,
        ),
    ],
)
async def test_p1_1_short_stay_rejects_void_or_invalid_anchor_and_horizon_documents(
    rule_id, case_name, adm_extra, dis_rows, expected_status, expected_affirmative
):
    """P1-1 永久回归：作废/草稿/held 的入院记录或出院终点文书不得证明短住院不适用。"""
    horizon_rows = (
        {
            "basis": "discharge_date",
            "horizon_date": "2026-06-03",
            "horizon_datetime": "2026-06-03 08:00:00",
        },
    )
    rows_by_source: dict[str, list[dict[str, Any]]] = {
        "admission_record": [
            {
                "document_id": "ADM-P1",
                "admission_datetime": "2026-06-01 08:00:00",
                "record_content": "入院记录正文",
                **adm_extra,
            }
        ]
    }
    if dis_rows:
        rows_by_source["discharge_record"] = [dict(item) for item in dis_rows]
    _, reduced, canonical, envelope, _ = await _run_rule_under_cdm_auto(
        rule_id=rule_id,
        rows_by_source=rows_by_source,
        horizon_rows=horizon_rows,
    )
    assert reduced.final_state.value == expected_status, (rule_id, case_name)
    assert reduced.affirmative_applicability is expected_affirmative, (rule_id, case_name)
    assert canonical["status"] == expected_status, (rule_id, case_name)
    assert envelope["status"] == expected_status, (rule_id, case_name)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("rule_id", ["LX0609-08-01-02", "LX0609-08-01-05"])
@pytest.mark.parametrize(
    ("case_name", "death_extra", "reg_rows", "dis_rows", "expected_status", "expected_affirmative"),
    [
        ("valid_death_control", {}, (), (), "not_applicable", True),
        ("explicit_death", {}, (), ({"document_id": "D", "discharge_condition": "死亡"},), "not_applicable", True),
        ("negated_death", {}, (), ({"document_id": "D", "discharge_condition": "未死亡"},), "data_gap", False),
        ("risk_only", {}, (), ({"document_id": "D", "discharge_condition": "已告知死亡风险，好转出院"},), "data_gap", False),
        ("registration_negation", {}, ({"patient_status": "未死亡"},), (), "data_gap", False),
        (
            "title_is_not_outcome",
            {},
            (),
            ({"document_id": "D", "document_title": "死亡风险告知", "treatment_course": "患者好转出院。"},),
            "data_gap",
            False,
        ),
        ("void_death_title", {"document_title": "死亡记录（已作废）"}, (), (), "data_gap", False),
        ("draft_death_status", {"document_status": "草稿"}, (), (), "data_gap", False),
        (
            "death_before_registration_admission",
            {},
            ({"admission_datetime": "2026-06-04 08:00:00"},),
            (),
            "data_gap",
            False,
        ),
        (
            "discharge_condition_improved_discharge_phrase",
            {},
            (),
            ({"document_id": "DD-1", "discharge_condition": "好转出院", "treatment_course": "患者治疗后好转出院。"},),
            "data_gap",
            False,
        ),
        (
            "discharge_condition_signed_self_discharge",
            {},
            (),
            ({"document_id": "DD-2", "discharge_condition": "自动出院", "treatment_course": "家属签字自动出院。"},),
            "data_gap",
            False,
        ),
        (
            "substantive_ordinary_discharge_record_without_condition",
            {},
            (),
            ({"document_id": "DD-3", "document_title": "出院记录", "treatment_course": "患者抗感染治疗后平稳出院。"},),
            "data_gap",
            False,
        ),
    ],
)
async def test_p1_2_death_exclusion_rejects_void_before_admission_and_alive_discharge_variants(
    rule_id, case_name, death_extra, reg_rows, dis_rows, expected_status, expected_affirmative
):
    """P1-2 永久回归：作废死亡记录、死亡早于入院、非死亡出院转归（不依赖枚举）均保持 data_gap。"""
    death_row = {
        "document_id": "DEATH-P1",
        "death_datetime": "2026-06-03 10:00:00",
        "record_content": "患者临床死亡。",
        **death_extra,
    }
    rows_by_source: dict[str, list[dict[str, Any]]] = {"death_record": [death_row]}
    if reg_rows:
        rows_by_source["inpat_registration"] = [dict(item) for item in reg_rows]
    if dis_rows:
        rows_by_source["discharge_record"] = [dict(item) for item in dis_rows]
    _, reduced, canonical, envelope, _ = await _run_rule_under_cdm_auto(
        rule_id=rule_id,
        rows_by_source=rows_by_source,
    )
    assert reduced.final_state.value == expected_status, (rule_id, case_name)
    assert reduced.affirmative_applicability is expected_affirmative, (rule_id, case_name)
    assert canonical["status"] == expected_status, (rule_id, case_name)
    assert envelope["status"] == expected_status, (rule_id, case_name)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p1_3_020102_blocks_prior_ambiguous_round_and_keeps_valid_attending_round_na():
    """P1-3 永久回归：早于入院时间的级别不明查房记录必须保留 data_gap；24h 正常主治查房仍可判 <72h 不适用。"""
    short_horizon = (
        {
            "basis": "discharge_date",
            "horizon_date": "2026-06-03",
            "horizon_datetime": "2026-06-03 08:00:00",
        },
    )
    # 1) Codex P1-3 原反例：级别不明查房记录时间早于入院时间 -> data_gap
    _, reduced_prior, canonical_prior, envelope_prior, _ = await _run_rule_under_cdm_auto(
        rule_id="LX0609-02-01-02",
        rows_by_source={
            "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
            "daily_course_record": [
                {
                    "document_id": "D-PRIOR",
                    "document_title": "查房记录",
                    "record_time": "2026-05-31 10:00:00",
                    "record_content": "今日查房：患者情况稳定。",
                }
            ],
        },
        horizon_rows=short_horizon,
    )
    assert reduced_prior.final_state.value == "data_gap"
    assert reduced_prior.affirmative_applicability is False
    assert canonical_prior["status"] == "data_gap"
    assert envelope_prior["status"] == "data_gap"

    # 2) 正对照：住院 48h 仅有合法 24h 主治医师查房（不满足最高级别且非异常时间）-> 仍可判 <72h 不适用
    _, reduced_attending, canonical_attending, envelope_attending, _ = (
        await _run_rule_under_cdm_auto(
            rule_id="LX0609-02-01-02",
            rows_by_source={
                "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
                "daily_course_record": [
                    {
                        "document_id": "D-ATTENDING",
                        "document_title": "主治医师首次查房记录",
                        "record_time": "2026-06-02 09:00:00",
                        "record_content": "主治医师今日查房，病情平稳。",
                    }
                ],
            },
            horizon_rows=short_horizon,
        )
    )
    assert reduced_attending.final_state.value == "not_applicable"
    assert reduced_attending.affirmative_applicability is True
    assert canonical_attending["status"] == "not_applicable"
    assert envelope_attending["status"] == "not_applicable"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_p1_4_020103_blocks_identifiable_round_without_time_and_body():
    """P1-4 永久回归：存在可识别查房记录但缺时间、缺正文时必须保留 data_gap，不得跳过。"""
    short_horizon = (
        {
            "basis": "discharge_date",
            "horizon_date": "2026-06-03",
            "horizon_datetime": "2026-06-03 08:00:00",
        },
    )
    for source_key, row in (
        ("senior_course_record", {"document_id": "S1", "document_title": "主任医师查房记录"}),
        ("daily_course_record", {"document_id": "D1", "document_title": "查房记录"}),
    ):
        _, reduced, canonical, envelope, _ = await _run_rule_under_cdm_auto(
            rule_id="LX0609-02-01-03",
            rows_by_source={
                "inpat_registration": [{"admission_datetime": "2026-06-01 08:00:00"}],
                source_key: [row],
                CURRENT_VISIT_UNSTABLE_ORDER_SOURCE_KEY: [],
            },
            horizon_rows=short_horizon,
        )
        assert reduced.final_state.value == "data_gap", (source_key, row)
        assert reduced.affirmative_applicability is False, (source_key, row)
        assert canonical["status"] == "data_gap", (source_key, row)
        assert envelope["status"] == "data_gap", (source_key, row)


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_id", ["LX0609-08-01-02", "LX0609-08-01-05"])
@pytest.mark.parametrize("change,expected", [
    ({"document_status": "Save"}, "not_applicable"),
    ({"document_status": "已撤回"}, "data_gap"),
    ({"document_status": "暂存"}, "data_gap"),
    ({"document_status": "待签名"}, "data_gap"),
    ({"document_status": "Save", "documentstatus": "已撤回"}, "data_gap"),
    ({"title": "死亡记录（已撤回）"}, "data_gap"),
    ({"record_content": "患者临床死亡。【内容截断】"}, "data_gap"),
    ({"record_content_complete": False}, "data_gap"),
])
async def test_material_death_exclusion_uses_document_admission(rule_id, change, expected):
    """同一文书的状态、标题和截断事实在出院排除与常规判断中口径一致。"""
    from app.services.material_review import material_review

    death = {"document_id": "D1", "death_datetime": "2026-06-03 10:00:00",
             "record_content": "患者临床死亡。", **change}
    with material_review():
        _, reduced, canonical, envelope, _ = await _run_rule_under_cdm_auto(
            rule_id=rule_id, rows_by_source={"death_record": [death]},
        )
    assert reduced.final_state.value == canonical["status"] == envelope["status"] == expected
    assert reduced.affirmative_applicability is (expected == "not_applicable")
