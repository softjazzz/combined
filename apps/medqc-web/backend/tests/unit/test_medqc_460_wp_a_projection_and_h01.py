"""WP-A 永久回归：正式字段白名单投影补齐与 H01 四类材料充分性分层保护。"""

from __future__ import annotations

from app.services.automatic_material_scope import guard_decision
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.source_evidence_reader import (
    _NATIVE_SOURCE_FIELDS,
    _SNAPSHOT_SOURCE_FIELDS,
)
from app.services.material_review import (
    material_review,
    rule_material_sufficiency_archetype,
    single_document_content_defect_evaluable,
)


class _FakeMaterials:
    def __init__(self, sources: dict[str, tuple[tuple[dict, ...], dict]]) -> None:
        self._sources = sources

    def has_source(self, key: str) -> bool:
        return key in self._sources

    def rows(self, key: str) -> tuple[dict, ...]:
        return self._sources[key][0]

    def scope(self, key: str) -> dict | None:
        item = self._sources.get(key)
        return item[1] if item is not None else None

    def permits_absence(self, key: str) -> bool:
        return key in self._sources


def test_wp_a_projection_allowlist_contains_all_audited_cdm_fields() -> None:
    expected = {
        "senior_course_record": (
            "attending_physician_sign",
            "senior_physician_sign",
            "seniorphy_sign_datetime",
            "recorder_sign",
        ),
        "diagnosis": (
            "main_diag_flag",
            "pathology_id",
            "discharge_condition",
            "admission_condition",
        ),
        "inpat_nondrug_order": ("application_id", "prescribed_doctor"),
        "inpat_drug_order": ("prescribed_doctor",),
        "first_course_record": (
            "diagnosis_discussion",
            "physician_sign",
            "physician_sign_datetime",
        ),
        "crisis_value_record": ("physician_sign", "physician_sign_datetime"),
        "transfer_in_record": ("physician_sign_datetime", "treatment_course", "current_situation"),
        "transfer_out_record": ("physician_sign_datetime", "treatment_course", "current_situation"),
        "labtest_master": ("received_datetime", "test_datetime", "reporter", "verifier"),
        "labtest_item_report": ("item_abbreviation", "unit", "reference_range", "submit_datetime"),
        "discharge_record": (
            "resident_physician_sign",
            "attending_physician_sign",
            "chief_physician_sign",
        ),
        "pathology_exam_report": ("ihc_result", "material_type", "remark"),
    }
    for source_key, cols in expected.items():
        native = set(_NATIVE_SOURCE_FIELDS[source_key])
        snap = set(_SNAPSHOT_SOURCE_FIELDS[source_key])
        for col in cols:
            assert col in native, f"{source_key}.{col} missing from _NATIVE_SOURCE_FIELDS"
            assert col in snap, f"{source_key}.{col} missing from _SNAPSHOT_SOURCE_FIELDS"


def test_wp_a_h01_archetype_classification() -> None:
    assert rule_material_sufficiency_archetype("LX0609-08-01-04") == "single_document_content"
    assert rule_material_sufficiency_archetype("LX0609-08-01-02") == "single_document_content"
    assert rule_material_sufficiency_archetype("LX0609-03-01-05") == "multi_document_any_of"
    assert rule_material_sufficiency_archetype("LX0609-06-01-03") == "full_event_set"
    assert rule_material_sufficiency_archetype("LX0609-08-02-02") == "full_time_window"


def _materials_for_discharge(
    rows: tuple[dict, ...],
    *,
    scope_status: str = "available",
    coverage: str = "unknown",
) -> _FakeMaterials:
    return _FakeMaterials(
        {
            "discharge_record": (
                rows,
                {
                    "status": scope_status,
                    "coverage": coverage,
                    "can_judge_clinical_absence": False,
                    "publication": "receipt_unverified",
                },
            ),
            "daily_course_record": (
                (),
                {
                    "status": "empty",
                    "coverage": "unknown",
                    "can_judge_clinical_absence": False,
                    "publication": "receipt_unverified",
                },
            ),
        }
    )


def test_wp_a_h01_single_doc_08_01_04_defect_passes_without_unrelated_table_coverage() -> None:
    materials = _materials_for_discharge(
        (
            {
                "document_id": "DIS-001",
                "document_title": "出院记录",
                "document_status": "Save",
                "discharge_order": "出院带药：阿司匹林100mg每日一次口服，注意休息，不适随诊。",
                "treatment_course": "患者因右肺腺癌住院行支持治疗，病情平稳后予办理出院。",
                "record_content": (
                    "出院诊断：右肺恶性肿瘤（腺癌）。诊疗经过：患者入院后完善检查，"
                    "明确诊断右肺腺癌，住院期间予对症支持治疗，病情平稳，今日准予出院。"
                    "出院医嘱：注意休息，避免受凉，不适随诊。"
                ),
            },
        )
    )
    assert single_document_content_defect_evaluable("LX0609-08-01-04", materials) is True

    decision = RuleDecision(
        rule_id="LX0609-08-01-04",
        applicability=ApplicabilityState.APPLICABLE,
        evidence_state=EvidenceState.SUFFICIENT,
        qc_direction=QcDirection.DEFECT,
        reason_code="requirement_violated",
        fact_refs=("b" * 64,),
        snapshot_hash="a" * 64,
        evaluator_version="v1",
    )
    with material_review():
        guarded = guard_decision(
            decision,
            ("discharge_record", "daily_course_record"),
            materials=materials,
        )
    assert guarded.qc_direction is QcDirection.DEFECT
    assert guarded.reason_code == "requirement_violated"


def test_wp_a_h01_single_doc_rejects_empty_template_or_unhealthy_scope() -> None:
    empty_shell = _materials_for_discharge(
        (
            {
                "document_id": "DIS-002",
                "document_title": "出院记录",
                "record_content": "出院记录",
            },
        )
    )
    assert single_document_content_defect_evaluable("LX0609-08-01-04", empty_shell) is False

    unhealthy = _materials_for_discharge(
        (
            {
                "document_id": "DIS-003",
                "document_title": "出院记录",
                "record_content": "出院诊断：右肺恶性肿瘤。诊疗经过：住院对症治疗后病情好转出院。出院医嘱：注意休息。",
            },
        ),
        scope_status="truncated",
    )
    assert single_document_content_defect_evaluable("LX0609-08-01-04", unhealthy) is False


def test_wp_a_h01_full_window_rule_never_bypasses_coverage_guard() -> None:
    materials = _materials_for_discharge(
        (
            {
                "document_id": "DIS-001",
                "document_title": "出院记录",
                "record_content": "出院诊断：肺炎。诊疗经过：抗感染治疗好转出院。",
            },
        )
    )
    assert single_document_content_defect_evaluable("LX0609-08-02-02", materials) is False
    assert single_document_content_defect_evaluable("LX0609-08-02-01", materials) is False
    decision = RuleDecision(
        rule_id="LX0609-08-02-01",
        applicability=ApplicabilityState.APPLICABLE,
        evidence_state=EvidenceState.SUFFICIENT,
        qc_direction=QcDirection.DEFECT,
        reason_code="requirement_violated",
        fact_refs=("c" * 64,),
        snapshot_hash="a" * 64,
        evaluator_version="v1",
    )
    with material_review():
        guarded = guard_decision(
            decision,
            ("daily_course_record", "senior_course_record"),
            materials=materials,
        )
    assert guarded.evidence_state is EvidenceState.DATA_GAP
    assert guarded.reason_code == "source_readiness_unproven"


def test_clinical_source_contract_columns_within_sync_reader_policy() -> None:
    """跨端永久门禁：业务端读取列不得超出同步端 reader_policy.json 的列级只读授权。"""
    import json
    from pathlib import Path

    from app.services import clinical_source_contract as csc
    from app.services.luxian_0609.clinical_material_policy import clinical_source_keys

    for table in ("transfer_in_record", "transfer_out_record"):
        assert "remark" not in set(_NATIVE_SOURCE_FIELDS.get(table, ()))
        assert "remark" not in set(_SNAPSHOT_SOURCE_FIELDS.get(table, ()))

    policy_path = (
        Path(__file__).resolve().parents[4]
        / "medqc-data-integration"
        / "tools"
        / "reader_policy.json"
    )
    assert policy_path.is_file(), f"同步端列授权策略文件缺失: {policy_path}"
    policy = json.loads(policy_path.read_text(encoding="utf-8"))["sources"]

    drifts: dict[str, list[str]] = {}
    for table in sorted(clinical_source_keys(csc.TABLES)):
        spec = policy.get(table)
        if spec is None or spec.get("full"):
            continue
        allowed = set(spec.get("projection") or ()) | set(spec.get("required") or ())
        candidate_pg_cols = {
            col
            for col in (
                allowed
                | set(_NATIVE_SOURCE_FIELDS.get(table, ()))
                | set(_SNAPSHOT_SOURCE_FIELDS.get(table, ()))
            )
            if col == col.lower()
        }
        _, selected = csc.read_columns(
            table, candidate_pg_cols, primary_documents_only=True
        )
        extra = sorted(selected - allowed)
        if extra:
            drifts[table] = extra

    assert not drifts, (
        "业务端取材白名单包含超出 medqc-data-integration/tools/reader_policy.json "
        f"列级只读授权的字段，将导致生产 medqc_cdm_ro 返回 select_denied: {drifts}"
    )
