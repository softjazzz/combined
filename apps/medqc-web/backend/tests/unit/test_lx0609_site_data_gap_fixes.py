"""针对客户现场资料待核实分析产出的两项最小修复回归测试（LX0609-08-01-05 与 LX0609-10-04-01）。

全部使用合成文书与固定替身模型，不查生产库、不调用外部模型。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_context
from app.services.luxian_0609.applicability_receipt import build_applicability_receipt
from app.services.luxian_0609.cache_document_source_adapter import (
    document_diagnoses,
    matches_document_diagnoses,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
    luxian_0609_customer_result_contract_holds,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_material import (
    Luxian0609EvidenceMaterialStore,
    build_material_document_refs,
    build_material_snapshot_ref,
)
from app.services.luxian_0609.evidence_snapshot import (
    EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
    Luxian0609EvidenceSnapshot,
    SourceCompleteness,
    SourceObservation,
)
from app.services.luxian_0609.extended_document import discharge_course_stages as stages
from app.services.luxian_0609.extended_document.discharge_course_content import (
    RULE_ID as DISCHARGE_COURSE_RULE,
    SCHEMA as DISCHARGE_COURSE_SCHEMA,
    SOURCES as DISCHARGE_COURSE_SOURCES,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.native_tumor_pathology_execution import (
    execute_luxian_0609_native_tumor_pathology_rules,
)
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows
from app.services.luxian_0609.source_manifest import QueryStatus
from app.services.luxian_0609.source_registry import (
    SOURCE_REGISTRY_VERSION,
    resolve_luxian_0609_physical_source_entry,
)


class _DischargeCourseStubClient:
    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs) -> dict[str, Any]:
        stage = prompt.splitlines()[0][-1]
        if stage == "A":
            content = {
                "schema_version": f"{DISCHARGE_COURSE_SCHEMA}-A",
                "discharges": [
                    {
                        "document_index": 1,
                        "fields": {
                            field: {
                                "state": "present",
                                "span_id": idx,
                                "conflict_span_id": None,
                                "conflict_kind": "none",
                                "basis": f"合成证据已明确记载{field}",
                            }
                            for idx, field in enumerate(stages.FIELDS, 1)
                        },
                    }
                ],
            }
        else:
            content = {
                "schema_version": f"{DISCHARGE_COURSE_SCHEMA}-C",
                "events": [],
            }
        return {
            "content": json.dumps(content, ensure_ascii=False),
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }


def _scope_entry(
    *,
    status: str,
    can_judge_clinical_absence: bool,
    row_count: int = 0,
) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": "complete" if can_judge_clinical_absence else "unknown",
        "can_judge_clinical_absence": can_judge_clinical_absence,
        "row_count": row_count,
        "publication": "receipt_verified" if can_judge_clinical_absence else "receipt_unverified",
    }


def _build_session(
    *,
    source_keys: Sequence[str],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    scopes_by_source: Mapping[str, Mapping[str, Any]],
    truncated_sources: frozenset[str] = frozenset(),
    unavailable_sources: frozenset[str] = frozenset(),
) -> tuple[Luxian0609EvidenceSnapshot, Luxian0609EvidenceMaterialStore]:
    observations: list[SourceObservation] = []
    materials: dict[str, SnapshotSourceRows] = {}
    all_refs: list[str] = []
    for source_key in source_keys:
        query_version = resolve_luxian_0609_physical_source_entry(source_key).query_version
        if source_key in unavailable_sources:
            observations.append(
                SourceObservation.create(
                    source_key=source_key,
                    query_state=QueryStatus.UNAVAILABLE,
                    completeness=SourceCompleteness.UNPROVEN,
                    record_count=None,
                    query_version=query_version,
                    snapshot_ref=build_material_snapshot_ref(
                        source_key=source_key,
                        query_version=query_version,
                        query_state=QueryStatus.UNAVAILABLE,
                        completeness=SourceCompleteness.UNPROVEN,
                        document_refs=(),
                    ),
                    reason_code="SOURCE_UNAVAILABLE",
                )
            )
            continue
        source_rows = tuple(dict(row) for row in rows_by_source.get(source_key, ()))
        is_truncated = source_key in truncated_sources
        if is_truncated and not source_rows:
            source_rows = ({"document_id": f"trunc-{source_key}"},)
        scope = scopes_by_source.get(source_key)
        material = SnapshotSourceRows.create(
            source_key=source_key,
            rows=source_rows,
            truncated=is_truncated,
            limit_rows=200,
            material_scope=dict(scope) if scope is not None else None,
        )
        materials[source_key] = material
        refs = build_material_document_refs(source_key, material.rows)
        all_refs.extend(refs)
        query_state = QueryStatus.AVAILABLE if material.rows else QueryStatus.EMPTY
        completeness = SourceCompleteness.TRUNCATED if is_truncated else SourceCompleteness.COMPLETE
        observations.append(
            SourceObservation.create(
                source_key=source_key,
                query_state=query_state,
                completeness=completeness,
                record_count=len(material.rows),
                query_version=query_version,
                snapshot_ref=build_material_snapshot_ref(
                    source_key=source_key,
                    query_version=query_version,
                    query_state=query_state,
                    completeness=completeness,
                    document_refs=refs,
                    material_scope=material.material_scope,
                ),
            )
        )
    snapshot = Luxian0609EvidenceSnapshot.create(
        institute_id="SYNTH-INST",
        patient_id="SYNTH-PAT",
        visit_id="SYNTH-VISIT",
        snapshot_schema_version=EVIDENCE_SNAPSHOT_SCHEMA_VERSION,
        source_registry_version=SOURCE_REGISTRY_VERSION,
        observations=observations,
        facts=(),
        document_refs=tuple(all_refs),
        created_at="2026-10-10T12:00:00+08:00",
    )
    store = Luxian0609EvidenceMaterialStore.create(snapshot=snapshot, sources=materials)
    return snapshot, store


def _auto_context(scopes_by_source: Mapping[str, Mapping[str, Any]]):
    return snapshot_context.activate(
        {
            "automatic_material": {
                "protocol": auto_scope.PROTOCOL,
                "sources": {key: dict(value) for key, value in scopes_by_source.items()},
            }
        }
    )


# ---------------------------------------------------------------------------
# Fix 1: LX0609-08-01-05 derived discharge_record_diagnosis false block
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("diag_scope_status", ["empty_unconfirmed", "table_missing"])
async def test_08_01_05_derived_discharge_diagnosis_is_not_blocked_by_child_scope(diag_scope_status):
    discharge_row = {
        "document_id": "D-001",
        "document_title": "出院记录",
        "treatment_course": "入院后予头孢曲松抗感染治疗。发热消退，咳嗽较前减轻。出院时体温正常、能自主活动。",
        "record_content": "入院情况：发热咳嗽。诊疗经过：头孢曲松抗感染，好转。出院诊断：1. 社区获得性肺炎。",
    }
    derived_diag_rows = document_diagnoses(
        "discharge_record_diagnosis", (discharge_row,)
    )
    assert derived_diag_rows, "合成出院记录应能派生出院诊断行"

    sources = DISCHARGE_COURSE_SOURCES
    scopes = {
        key: _scope_entry(
            status="available" if key == "discharge_record" else "empty_unconfirmed",
            can_judge_clinical_absence=False,
            row_count=1 if key == "discharge_record" else 0,
        )
        for key in sources
    }
    scopes["discharge_record_diagnosis"] = _scope_entry(
        status=diag_scope_status,
        can_judge_clinical_absence=False,
        row_count=0,
    )
    snapshot, materials = _build_session(
        source_keys=sources,
        rows_by_source={
            "discharge_record": (discharge_row,),
            "discharge_record_diagnosis": derived_diag_rows,
        },
        scopes_by_source=scopes,
    )
    with _auto_context(scopes):
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(DISCHARGE_COURSE_RULE,),
            decision_rule_ids=(DISCHARGE_COURSE_RULE,),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=_DischargeCourseStubClient(),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(DISCHARGE_COURSE_RULE,),
            snapshot=snapshot,
            evidence_materials=materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(DISCHARGE_COURSE_RULE),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )

    assert (reduced.final_state.value, reduced.reason_code) == ("compliant", "requirement_satisfied")
    assert final["status"] == "compliant"
    assert luxian_0609_customer_result_contract_holds(final)


@pytest.mark.asyncio
async def test_08_01_05_non_matching_diagnosis_rows_still_fail_closed_under_empty_unconfirmed():
    discharge_row = {
        "document_id": "D-002",
        "document_title": "出院记录",
        "treatment_course": "入院后予头孢曲松抗感染治疗。发热消退，咳嗽较前减轻。出院时体温正常、能自主活动。",
        "record_content": "入院情况：发热咳嗽。诊疗经过：头孢曲松抗感染，好转。出院诊断：1. 社区获得性肺炎。",
    }
    unrelated_diag_rows = (
        {
            "document_id": "D-OTHER",
            "diagnosis_no": "1",
            "diagnosis_name": "急性阑尾炎",
            "diagnosis_type": "出院诊断",
        },
    )
    sources = DISCHARGE_COURSE_SOURCES
    scopes = {
        key: _scope_entry(
            status="available" if key == "discharge_record" else "empty_unconfirmed",
            can_judge_clinical_absence=False,
            row_count=1 if key == "discharge_record" else 0,
        )
        for key in sources
    }
    snapshot, materials = _build_session(
        source_keys=sources,
        rows_by_source={
            "discharge_record": (discharge_row,),
            "discharge_record_diagnosis": unrelated_diag_rows,
        },
        scopes_by_source=scopes,
    )
    with _auto_context(scopes):
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(DISCHARGE_COURSE_RULE,),
            decision_rule_ids=(DISCHARGE_COURSE_RULE,),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=_DischargeCourseStubClient(),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(DISCHARGE_COURSE_RULE,),
            snapshot=snapshot,
            evidence_materials=materials,
        )[0]

    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", "source_readiness_unproven")


@pytest.mark.parametrize(
    "record_content",
    [
        "诊疗经过：规范治疗好转。\n出院诊断：1. 高血压病3级；2. 2型糖尿病。",
        "诊疗经过：规范治疗好转。\n出院诊断：1. 脑梗死；2. 高血压病；3. 2型糖尿病。",
        "诊疗经过：规范治疗好转。\n出院诊断：高血压病3级；2型糖尿病",
    ],
)
def test_matches_document_diagnoses_accepts_canonical_reordered_multi_diagnoses(record_content):
    from app.services.luxian_0609.evidence_material import _build_material_document_rows

    doc = {"document_id": "D-ORDER-1", "record_content": record_content}
    derived = document_diagnoses("discharge_record_diagnosis", (doc,))
    assert len(derived) >= 2
    reordered = tuple(row for _, row in _build_material_document_rows("discharge_record_diagnosis", derived))
    assert [row["diagnosis_name"] for row in reordered] != [row["diagnosis_name"] for row in derived]
    assert matches_document_diagnoses("discharge_record_diagnosis", doc, reordered) is True


def test_matches_document_diagnoses_rejects_swapped_numbers_multiplicity_generic_and_multi_sections():
    doc = {
        "document_id": "D-STRICT-1",
        "record_content": "诊疗经过：好转。\n出院诊断：1. 高血压病3级；2. 2型糖尿病。",
    }
    derived = document_diagnoses("discharge_record_diagnosis", (doc,))
    # 1) 交换编号不得放行
    swapped = (
        {**derived[0], "diagnosis_no": "2"},
        {**derived[1], "diagnosis_no": "1"},
    )
    assert matches_document_diagnoses("discharge_record_diagnosis", doc, swapped) is False
    # 2) 少行/多行不得放行
    assert matches_document_diagnoses("discharge_record_diagnosis", doc, derived[:1]) is False
    assert matches_document_diagnoses("discharge_record_diagnosis", doc, (*derived, derived[0])) is False
    # 3) 多重集重数不同不得放行（[A, A, B] vs [A, B, B]）
    dup_doc = {
        "document_id": "D-DUP-1",
        "record_content": "诊疗经过：好转。\n出院诊断：高血压；高血压；糖尿病",
    }
    dup_derived = document_diagnoses("discharge_record_diagnosis", (dup_doc,))
    assert len(dup_derived) == 3
    wrong_mult = (dup_derived[0], dup_derived[2], dup_derived[2])
    assert matches_document_diagnoses("discharge_record_diagnosis", dup_doc, wrong_mult) is False
    # 4) 通用 diagnosis 表来源不得放行
    generic_rows = tuple({**row, "source_table": "diagnosis"} for row in derived)
    assert matches_document_diagnoses("discharge_record_diagnosis", doc, generic_rows) is False
    # 5) 父文书存在多个诊断栏目不得放行
    multi_sec_doc = {
        "document_id": "D-MULTI-SEC",
        "record_content": "出院诊断：1. 高血压病3级。\n死亡诊断：1. 呼吸衰竭。",
    }
    multi_sec_rows = document_diagnoses("discharge_record_diagnosis", (multi_sec_doc,))
    assert matches_document_diagnoses("discharge_record_diagnosis", multi_sec_doc, multi_sec_rows) is False
    # 6) 值类型不同（如 "1" 改为 Decimal("1") 或 int(1)），即使行序相同或调换顺序也必须拒绝
    decimal_same_order = ({**derived[0], "diagnosis_no": Decimal("1")}, derived[1])
    decimal_reordered = (derived[1], {**derived[0], "diagnosis_no": Decimal("1")})
    int_same_order = ({**derived[0], "diagnosis_no": 1}, derived[1])
    assert matches_document_diagnoses("discharge_record_diagnosis", doc, decimal_same_order) is False
    assert matches_document_diagnoses("discharge_record_diagnosis", doc, decimal_reordered) is False
    assert matches_document_diagnoses("discharge_record_diagnosis", doc, int_same_order) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("diag_scope_status", ["table_missing", "empty_unconfirmed"])
@pytest.mark.parametrize(
    "record_content",
    [
        "入院情况：头晕。诊疗经过：规范降压降糖治疗后好转。出院诊断：1. 高血压病3级；2. 2型糖尿病。",
        "入院情况：头晕。诊疗经过：规范治疗好转。出院诊断：1. 脑梗死；2. 高血压病3级；3. 2型糖尿病。",
        "入院情况：头晕。诊疗经过：规范治疗好转。出院诊断：高血压病3级；2型糖尿病",
    ],
)
async def test_08_01_05_multi_diagnosis_reordered_by_material_store_is_not_blocked(
    diag_scope_status,
    record_content,
):
    discharge_row = {
        "document_id": "D-MULTI-01",
        "document_title": "出院记录",
        "treatment_course": "入院后予降压、降糖及对症治疗。症状缓解，血压血糖控制平稳，好转出院。",
        "record_content": record_content,
    }
    derived_diag_rows = document_diagnoses("discharge_record_diagnosis", (discharge_row,))
    assert len(derived_diag_rows) >= 2

    sources = DISCHARGE_COURSE_SOURCES
    scopes = {
        key: _scope_entry(
            status="available" if key == "discharge_record" else "empty_unconfirmed",
            can_judge_clinical_absence=False,
            row_count=1 if key == "discharge_record" else 0,
        )
        for key in sources
    }
    scopes["discharge_record_diagnosis"] = _scope_entry(
        status=diag_scope_status,
        can_judge_clinical_absence=False,
        row_count=0,
    )
    snapshot, materials = _build_session(
        source_keys=sources,
        rows_by_source={
            "discharge_record": (discharge_row,),
            "discharge_record_diagnosis": derived_diag_rows,
        },
        scopes_by_source=scopes,
    )
    # 确认材料仓 document_rows 确实发生了顺序重排
    stored_names = [
        row["diagnosis_name"]
        for _, row in materials.document_rows("discharge_record_diagnosis", snapshot=snapshot)
    ]
    assert stored_names != [row["diagnosis_name"] for row in derived_diag_rows]

    with _auto_context(scopes):
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(DISCHARGE_COURSE_RULE,),
            decision_rule_ids=(DISCHARGE_COURSE_RULE,),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=_DischargeCourseStubClient(),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(DISCHARGE_COURSE_RULE,),
            snapshot=snapshot,
            evidence_materials=materials,
        )[0]
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get(DISCHARGE_COURSE_RULE),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )

    assert (reduced.final_state.value, reduced.reason_code) == ("compliant", "requirement_satisfied")
    assert final["status"] == "compliant"
    assert luxian_0609_customer_result_contract_holds(final)


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper_kind", ["swapped_no", "missing_row", "generic_source", "multi_section", "decimal_no"])
async def test_08_01_05_multi_diagnosis_negative_controls_remain_data_gap(tamper_kind):
    if tamper_kind == "multi_section":
        record_content = "入院情况：头晕。诊疗经过：好转。出院诊断：1. 高血压病3级。\n死亡诊断：1. 呼吸衰竭。"
    else:
        record_content = "入院情况：头晕。诊疗经过：好转。出院诊断：1. 高血压病3级；2. 2型糖尿病。"
    discharge_row = {
        "document_id": "D-NEG-01",
        "document_title": "出院记录",
        "treatment_course": "入院后予规范治疗，病情稳定，好转出院。",
        "record_content": record_content,
    }
    derived = document_diagnoses("discharge_record_diagnosis", (discharge_row,))
    if tamper_kind == "swapped_no":
        child_rows = ({**derived[0], "diagnosis_no": "2"}, {**derived[1], "diagnosis_no": "1"})
    elif tamper_kind == "missing_row":
        child_rows = derived[:1]
    elif tamper_kind == "generic_source":
        child_rows = tuple({**row, "source_table": "diagnosis"} for row in derived)
    elif tamper_kind == "decimal_no":
        child_rows = ({**derived[0], "diagnosis_no": Decimal("1")}, derived[1])
    else:
        child_rows = derived

    sources = DISCHARGE_COURSE_SOURCES
    scopes = {
        key: _scope_entry(
            status="available" if key == "discharge_record" else "empty_unconfirmed",
            can_judge_clinical_absence=False,
            row_count=1 if key == "discharge_record" else 0,
        )
        for key in sources
    }
    scopes["discharge_record_diagnosis"] = _scope_entry(
        status="table_missing",
        can_judge_clinical_absence=False,
        row_count=0,
    )
    snapshot, materials = _build_session(
        source_keys=sources,
        rows_by_source={
            "discharge_record": (discharge_row,),
            "discharge_record_diagnosis": child_rows,
        },
        scopes_by_source=scopes,
    )
    with _auto_context(scopes):
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=(DISCHARGE_COURSE_RULE,),
            decision_rule_ids=(DISCHARGE_COURSE_RULE,),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=_DischargeCourseStubClient(),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=(DISCHARGE_COURSE_RULE,),
            snapshot=snapshot,
            evidence_materials=materials,
        )[0]

    assert (reduced.final_state.value, reduced.reason_code) == ("data_gap", "source_readiness_unproven")


@pytest.mark.asyncio
async def test_01_02_02_multi_diagnosis_first_course_inherits_parent_ref_despite_canonical_order():
    """共用 matches_document_diagnoses 的 01-02-02 在多诊断乱序时同样不再被诊断子表误拦。"""
    from app.services.luxian_0609.course_quality.rule_077 import evaluate_rule_077

    first_course_row = {
        "document_id": "FC-MULTI-01",
        "document_title": "首次病程记录",
        "record_time": "2026-09-01 10:00:00",
        "record_content": (
            "病例特点：头晕3天。\n"
            "初步诊断：1. 高血压病3级；2. 2型糖尿病。\n"
            "鉴别诊断：需与继发性高血压及颈椎病所致头晕相鉴别，结合血压监测结果进一步明确。"
        ),
    }
    derived = document_diagnoses("first_course_record_diagnosis", (first_course_row,))
    assert len(derived) == 2

    scopes = {
        "first_course_record": _scope_entry(status="available", can_judge_clinical_absence=False, row_count=1),
        "first_course_record_diagnosis": _scope_entry(status="table_missing", can_judge_clinical_absence=False, row_count=0),
    }
    snapshot, materials = _build_session(
        source_keys=("first_course_record", "first_course_record_diagnosis"),
        rows_by_source={
            "first_course_record": (first_course_row,),
            "first_course_record_diagnosis": derived,
        },
        scopes_by_source=scopes,
    )

    class _Rule077StubClient:
        async def generate(self, *_args, **_kwargs):
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "relation_state": "related",
                                    "evidence_id": "",
                                    "medical_analysis": "",
                                    "rationale_code": "same_clinical_problem",
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            }

    with _auto_context(scopes):
        execution = await evaluate_rule_077(
            snapshot=snapshot,
            materials=materials,
            llm_client=_Rule077StubClient(),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(execution.decision,),
            expected_rule_ids=("LX0609-01-02-02",),
            snapshot=snapshot,
            evidence_materials=materials,
        )[0]

    (parent_ref, _), = materials.document_rows("first_course_record", snapshot=snapshot)
    assert execution.decision.fact_refs == (parent_ref,)
    assert (reduced.final_state.value, reduced.reason_code) == ("compliant", "requirement_satisfied")


@pytest.mark.parametrize("mode,expect_bound", [("reordered_same_rows", True), ("decimal_diagnosis_no", False)])
def test_01_01_02_admission_diagnosis_parent_binding_handles_order_and_rejects_type_drift(
    mode,
    expect_bound,
):
    """第三处调用方 01-01-02（_lx018_frozen_diagnosis_parent）：调换顺序放行，Decimal 类型漂移拒绝。"""
    from app.services.luxian_0609.native_course_quality_execution import _lx018_frozen_diagnosis_parent

    admission_row = {
        "document_id": "ADM-MULTI-01",
        "document_title": "入院记录",
        "chief_complaint": "头晕3天",
        "record_content": "主诉：头晕3天。\n入院诊断：1. 高血压病3级；2. 2型糖尿病。",
    }
    derived = document_diagnoses("admission_record_diagnosis", (admission_row,))
    assert len(derived) == 2
    if mode == "reordered_same_rows":
        child_rows = (derived[1], derived[0])
    else:
        child_rows = ({**derived[0], "diagnosis_no": Decimal("1")}, derived[1])

    scopes = {
        "admission_record": _scope_entry(status="available", can_judge_clinical_absence=False, row_count=1),
        "admission_record_diagnosis": _scope_entry(status="table_missing", can_judge_clinical_absence=False, row_count=0),
        "diagnosis": _scope_entry(status="empty_unconfirmed", can_judge_clinical_absence=False, row_count=0),
    }
    snapshot, materials = _build_session(
        source_keys=("admission_record", "admission_record_diagnosis", "diagnosis"),
        rows_by_source={
            "admission_record": (admission_row,),
            "admission_record_diagnosis": child_rows,
            "diagnosis": (),
        },
        scopes_by_source=scopes,
    )
    (parent_ref, _), = materials.document_rows("admission_record", snapshot=snapshot)
    bound_ref = _lx018_frozen_diagnosis_parent(snapshot, materials)
    assert bound_ref == (parent_ref if expect_bound else "")


# ---------------------------------------------------------------------------
# Fix 2: LX0609-10-04-01 affirmative not_applicable for <= 30-day stays
# ---------------------------------------------------------------------------


_STAGE_SUMMARY_SOURCES = (
    "summary_record",
    "handoff_record",
    "handover_record",
    "transfer_in_record",
    "transfer_out_record",
    "inpat_registration",
    "admission_record",
    "evaluation_context.horizon",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("anchor_source", ["inpat_registration", "admission_record"])
async def test_10_04_01_short_stay_is_affirmative_not_applicable_despite_empty_unconfirmed_doc_tables(
    anchor_source,
):
    start = datetime(2026, 9, 1, 8, 0, 0)
    end = start + timedelta(days=12)
    rows_by_source: dict[str, Sequence[Mapping[str, Any]]] = {
        "evaluation_context.horizon": (
            {
                "horizon_datetime": end.isoformat(sep=" "),
                "horizon_date": end.date().isoformat(),
                "basis": "discharge_date",
            },
        ),
    }
    if anchor_source == "inpat_registration":
        rows_by_source["inpat_registration"] = (
            {"admission_datetime": start.isoformat(sep=" "), "discharge_datetime": end.isoformat(sep=" ")},
        )
    else:
        rows_by_source["admission_record"] = (
            {
                "document_id": "ADM-01",
                "document_title": "入院记录",
                "admission_datetime": start.isoformat(sep=" "),
                "record_content": "合成入院记录正文。",
            },
        )
    scopes = {
        key: _scope_entry(
            status="available" if rows_by_source.get(key) else "empty_unconfirmed",
            can_judge_clinical_absence=False,
            row_count=len(rows_by_source.get(key, ())),
        )
        for key in _STAGE_SUMMARY_SOURCES
        if key != "evaluation_context.horizon"
    }
    snapshot, materials = _build_session(
        source_keys=_STAGE_SUMMARY_SOURCES,
        rows_by_source=rows_by_source,
        scopes_by_source=scopes,
    )
    with _auto_context(scopes):
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-10-04-01",),
            decision_rule_ids=("LX0609-10-04-01",),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=None,
        )
        raw_decision = execution.decisions[0]
        assert raw_decision.affirmative_applicability is True
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-10-04-01",),
            snapshot=snapshot,
            evidence_materials=materials,
        )[0]
        receipt = build_applicability_receipt(
            decision=reduced,
            snapshot=snapshot,
            materials=materials,
        )
        final = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=dict(execution.customer_display_facts).get("LX0609-10-04-01"),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
        )

    assert (reduced.final_state.value, reduced.reason_code) == (
        "not_applicable",
        "trigger_absent_complete",
    )
    assert receipt["affirmative_applicability"] is True
    assert {item["source_key"] for item in receipt["source_checks"] if item["depended_on"]} == {
        anchor_source,
        "evaluation_context.horizon",
    }
    assert final["status"] == "not_applicable"
    assert luxian_0609_customer_result_contract_holds(final)


@pytest.mark.asyncio
async def test_10_04_01_over_30_day_stay_with_empty_unconfirmed_docs_still_fails_closed():
    start = datetime(2026, 9, 1, 8, 0, 0)
    end = start + timedelta(days=31)
    rows_by_source = {
        "inpat_registration": (
            {"admission_datetime": start.isoformat(sep=" "), "discharge_datetime": end.isoformat(sep=" ")},
        ),
        "evaluation_context.horizon": (
            {
                "horizon_datetime": end.isoformat(sep=" "),
                "horizon_date": end.date().isoformat(),
                "basis": "discharge_date",
            },
        ),
    }
    scopes = {
        key: _scope_entry(
            status="available" if rows_by_source.get(key) else "empty_unconfirmed",
            can_judge_clinical_absence=False,
            row_count=len(rows_by_source.get(key, ())),
        )
        for key in _STAGE_SUMMARY_SOURCES
        if key != "evaluation_context.horizon"
    }
    snapshot, materials = _build_session(
        source_keys=_STAGE_SUMMARY_SOURCES,
        rows_by_source=rows_by_source,
        scopes_by_source=scopes,
    )
    with _auto_context(scopes):
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-10-04-01",),
            decision_rule_ids=("LX0609-10-04-01",),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=None,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-10-04-01",),
            snapshot=snapshot,
            evidence_materials=materials,
        )[0]

    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_readiness_unproven",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unavailable", "truncated"])
async def test_10_04_01_short_stay_still_fails_closed_when_summary_source_is_unavailable_or_truncated(
    mode,
):
    start = datetime(2026, 9, 1, 8, 0, 0)
    end = start + timedelta(days=10)
    rows_by_source = {
        "inpat_registration": (
            {"admission_datetime": start.isoformat(sep=" "), "discharge_datetime": end.isoformat(sep=" ")},
        ),
        "evaluation_context.horizon": (
            {
                "horizon_datetime": end.isoformat(sep=" "),
                "horizon_date": end.date().isoformat(),
                "basis": "discharge_date",
            },
        ),
    }
    scopes = {
        key: _scope_entry(
            status="available" if rows_by_source.get(key) else "empty_unconfirmed",
            can_judge_clinical_absence=False,
            row_count=len(rows_by_source.get(key, ())),
        )
        for key in _STAGE_SUMMARY_SOURCES
        if key != "evaluation_context.horizon"
    }
    snapshot, materials = _build_session(
        source_keys=_STAGE_SUMMARY_SOURCES,
        rows_by_source=rows_by_source,
        scopes_by_source=scopes,
        unavailable_sources=frozenset({"summary_record"}) if mode == "unavailable" else frozenset(),
        truncated_sources=frozenset({"summary_record"}) if mode == "truncated" else frozenset(),
    )
    with _auto_context(scopes):
        execution = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-10-04-01",),
            decision_rule_ids=("LX0609-10-04-01",),
            evidence_snapshot=snapshot,
            evidence_materials=materials,
            llm_client=None,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-10-04-01",),
            snapshot=snapshot,
            evidence_materials=materials,
        )[0]

    assert reduced.final_state.value == "data_gap"


# ---------------------------------------------------------------------------
# Non-regression of necessary fail-closed protections
# ---------------------------------------------------------------------------


def _synthetic_reader(rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]]):
    def _read(*, source_key: str, **_kwargs) -> SnapshotSourceRows:
        rows = tuple(dict(row) for row in rows_by_source.get(source_key, ()))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=200,
        )

    return _read


class _PathologyNotDocumentedStubClient:
    def supports_strict_json_schema(self) -> bool:
        return False

    async def generate(self, _prompt: str, **_kwargs) -> dict[str, Any]:
        from app.services.luxian_0609.pathology_documentation_extraction import SCHEMA_VERSION

        payload = json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "events": [
                    {
                        "event": "P1",
                        "state": "not_documented",
                        "document": None,
                        "quote": None,
                    }
                ],
            },
            ensure_ascii=False,
        )
        return {
            "choices": [{"message": {"content": payload}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }


def test_necessary_protection_01_02_01_overdue_remains_gated_when_coverage_unknown():
    rows_by_source = {
        "admission_record": (
            {
                "document_id": "ADM-01",
                "admission_datetime": "2026-09-01 08:00:00",
                "record_time": "2026-09-01 10:00:00",
                "record_content": "主诉：咳嗽3天。",
            },
        ),
        "first_course_record": (
            {
                "document_id": "FC-01",
                "document_title": "首次病程记录",
                "record_time": "2026-09-01 20:00:00",
                "record_content": "病例特点：患者因咳嗽3天入院。初步诊断：急性支气管炎。诊疗计划：抗感染治疗。",
            },
        ),
    }
    scopes = {
        key: _scope_entry(
            status="available" if rows_by_source.get(key) else "empty_unconfirmed",
            can_judge_clinical_absence=False,
            row_count=len(rows_by_source.get(key, ())),
        )
        for key in (
            "inpat_registration",
            "admission_record",
            "first_course_record",
            "daily_course_record",
            "senior_course_record",
        )
    }
    with _auto_context(scopes):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-01-02-01",),
            institute_id="SYNTH-INST",
            patient_id="SYNTH-PAT",
            visit_id="SYNTH-VISIT",
            source_schema=None,
            created_at="2026-09-03T08:00:00+08:00",
            evaluation_as_of_date="2026-09-03",
            row_reader=_synthetic_reader(rows_by_source),
        )
        execution = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-01-02-01",),
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=("LX0609-01-02-01",),
        )
        assert execution.decisions[0].reason_code == "threshold_exceeded"
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-01-02-01",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]

    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_readiness_unproven",
    )
    assert reduced.guard_origin_reason_code == "threshold_exceeded"


@pytest.mark.asyncio
async def test_necessary_protection_06_02_02_violation_remains_gated_when_coverage_unknown():
    rows_by_source = {
        "pathology_exam_master": (
            {
                "pathology_exam_id": "PATH-1",
                "specimen_name": "阑尾组织",
                "apply_datetime": "2026-09-02 10:00:00",
            },
        ),
        "pathology_exam_report": (
            {
                "document_id": "PR-1",
                "pathology_exam_id": "PATH-1",
                "specimen_name": "阑尾组织",
                "diagnosis": "急性化脓性阑尾炎",
                "report_datetime": "2026-09-04 14:00:00",
            },
        ),
        "surgery_record": (
            {
                "document_id": "SURG-1",
                "surgery_name": "腹腔镜阑尾切除术",
                "surgery_begin_time": "2026-09-02 09:00:00",
                "surgery_process": "常规麻醉后行腹腔镜阑尾切除术，止血关腹，术毕安返病房。",
                "record_time": "2026-09-02 12:00:00",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC-1",
                "record_time": "2026-09-03 09:00:00",
                "record_content": "术后第一天，生命体征平稳。",
            },
        ),
    }
    scopes = {
        "pathology_exam_master": _scope_entry(status="available", can_judge_clinical_absence=True, row_count=1),
        "pathology_exam_report": _scope_entry(status="available", can_judge_clinical_absence=True, row_count=1),
        "surgery_record": _scope_entry(status="available", can_judge_clinical_absence=False, row_count=1),
        "daily_course_record": _scope_entry(status="available", can_judge_clinical_absence=True, row_count=1),
    }
    with _auto_context(scopes):
        session = build_luxian_0609_evidence_read_session(
            selected_rule_ids=("LX0609-06-02-02",),
            institute_id="SYNTH-INST",
            patient_id="SYNTH-PAT",
            visit_id="SYNTH-VISIT",
            source_schema=None,
            created_at="2026-09-06T08:00:00+08:00",
            row_reader=_synthetic_reader(rows_by_source),
        )
        execution = await execute_luxian_0609_native_tumor_pathology_rules(
            rule_ids=("LX0609-06-02-02",),
            decision_rule_ids=("LX0609-06-02-02",),
            institute_id="SYNTH-INST",
            patient_id="SYNTH-PAT",
            visit_id="SYNTH-VISIT",
            source_schema=None,
            wrapper_rules=[],
            evidence_payload=None,
            llm_client=_PathologyNotDocumentedStubClient(),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        assert execution.decisions[0].reason_code == "requirement_violated"
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=execution.decisions,
            expected_rule_ids=("LX0609-06-02-02",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]

    assert (reduced.final_state.value, reduced.reason_code) == (
        "data_gap",
        "source_readiness_unproven",
    )
    assert reduced.guard_origin_reason_code == "requirement_violated"
