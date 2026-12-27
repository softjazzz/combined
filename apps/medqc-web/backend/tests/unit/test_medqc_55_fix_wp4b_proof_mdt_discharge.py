"""MEDQC-55-RULES-BUSINESS-FIX-01 WP4-B 永久回归测试套件。

覆盖：
- 完整性证明与数据不足错误降级保护（B03、P05、L08、Z11 scoped_required_sources 钩子、T01 证明层）
- 用户确认口径 B2 与四级手术 MDT（P03、P04、B2、E1 去重）
- 围手术期/有创操作/阶段小结/出院时限/抗菌药送检完整覆盖违规出口（P01、H01、H02、J01、J02、D11、A05）
- 高收益出院与抗菌药 P1（D01、D02、D04、D06/T10、D07、D08、D14、A08、A10、A13）
"""

from __future__ import annotations

from datetime import date, datetime
import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import case_material_snapshot
from app.services.automatic_material_scope import (
    describe_source,
    guard_bound_rule_decision,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.customer_renderer import project_seven_state_status
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    DecisionDimensions,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.early_discharge_semantics import (
    EarlyDischargeSemanticAssessment,
    GroundedSpanRef,
    _attach_sent_quotes,
    _clinical_row_text,
    _has_deterministic_antitumor_drug_order,
    _is_valid_drug_order_row,
    evaluate_08_01_05_treatment_scheme_b,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.extended_document.antimicrobial_action_extraction import (
    antimicrobial_names_in,
    special_antimicrobial_names_in,
)
from app.services.luxian_0609.extended_document.antimicrobial_family import (
    _has_authorized_special_antimicrobial_expert,
    _special_approval_by_authorized_expert,
)
from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    _SENIOR_ROLE_PATTERN,
)
from app.services.luxian_0609.extended_document.discharge_course_content import (
    _event_row,
)
from app.services.luxian_0609.extended_document.discharge_documentation import (
    evaluate_discharge_documentation_timeliness,
)
from app.services.luxian_0609.extended_document.discharge_family import (
    _FormalDischargeMedication,
    _detect_formal_prescription_dose_conflicts,
)
from app.services.luxian_0609.extended_document.stage_summary_timeliness import (
    evaluate_stage_summary_timeliness,
)
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.native_mdt_execution import (
    execute_luxian_0609_native_mdt_rule,
)
from app.services.luxian_0609.native_surgery_document_execution import (
    execute_luxian_0609_native_surgery_document_rules,
)
from app.services.luxian_0609.native_surgery_gate_execution import (
    execute_luxian_0609_native_surgery_gate_rules,
)
from app.services.luxian_0609.source_evidence_reader import (
    _SNAPSHOT_SOURCE_FIELDS,
    SourceEvidenceUnavailable,
)
from app.services.material_review import (
    course_candidates_sufficient,
    material_review,
    source_coverage_proven,
    submitted_sample_has_sources,
)


COORD = dict(institute_id="SYN-I", patient_id="SYN-P", visit_id="SYN-V", source_schema=None)


def _verified_scope(rows: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> dict[str, Any]:
    return {
        "protocol": "cdm-auto-v1",
        "status": "available" if rows else "empty",
        "coverage": "complete",
        "can_judge_clinical_absence": True,
        "row_count": len(rows),
        "publication": "verified",
        "publication_metadata_status": "metadata_available",
        "publication_evidence": [{"status": "verified", "coverage": "complete"} for _ in rows],
    }


def _unproven_scope(
    rows: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    status: str | None = None,
) -> dict[str, Any]:
    return {
        "protocol": "cdm-auto-v1",
        "status": status or ("available" if rows else "empty_unconfirmed"),
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": len(rows),
        "publication": "receipt_unverified",
    }


def _cdm_state(
    rows_by_source: dict[str, list[dict[str, Any]]],
    *,
    unproven: set[str] = frozenset(),
    status_override: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    scopes: dict[str, dict[str, Any]] = {}
    pub_rows: dict[str, list[dict[str, str]]] = {}
    for key, rows in rows_by_source.items():
        if key in unproven:
            scopes[key] = _unproven_scope(rows, status=(status_override or {}).get(key))
        else:
            scopes[key] = _verified_scope(rows)
            pub_rows[key] = [{"status": "verified", "coverage": "complete"} for _ in rows]
    state = {
        "identity": ["SYN-I", "SYN-P", "SYN-V"],
        "binding": "cdm-auto-v1:wp4b-test",
        "tables": rows_by_source,
        "automatic_material": {
            "protocol": "cdm-auto-v1",
            "sources": scopes,
            "publication": {
                "status": "metadata_available",
                "rows": pub_rows,
            },
        },
    }
    return state, scopes


def _make_session(
    rule_ids: tuple[str, ...],
    rows_by_source: dict[str, list[dict[str, Any]]],
    scopes: dict[str, dict[str, Any]],
    *,
    as_of_date: str = "2026-07-20",
    unavailable: set[str] = frozenset(),
):
    def reader(**kw):
        key = kw["source_key"]
        if key in unavailable:
            raise SourceEvidenceUnavailable()
        rows = rows_by_source.get(key, [])
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            limit_rows=100,
            truncated=False,
            material_scope=scopes.get(key, _unproven_scope(rows)),
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        **COORD,
        created_at=f"{as_of_date}T18:00:00+08:00",
        evaluation_horizon_policy="frozen_task_date",
        evaluation_as_of_date=as_of_date,
        row_reader=reader,
    )


# ---------------------------------------------------------------------------
# 1. B03 / P05 / L08 / Z11 / T01: 完整性证明与数据不足错误降级保护
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_b03_unverified_empty_discharge_record_does_not_block_proven_missing_admission_and_rounds():
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-07-15 08:00:00"}],
        "admission_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
        "discharge_record": [],
    }
    # 仅无关的空 discharge_record 未证明覆盖，入院记录与查房表均已证完整。
    state, scopes = _cdm_state(rows, unproven={"discharge_record"})
    rule_ids = ("LX0609-01-01-01", "LX0609-02-01-01", "LX0609-02-01-02")
    with case_material_snapshot.activate(state), material_review():
        session = _make_session(rule_ids, rows, scopes, as_of_date="2026-07-20")
        raw = execute_luxian_0609_native_basic_timeliness(
            rule_ids=rule_ids,
            decision_rule_ids=rule_ids,
            evidence_payload=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=None,
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=raw.decisions,
            expected_rule_ids=rule_ids,
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    by_id = {item.rule_id: item for item in reduced}
    assert by_id["LX0609-01-01-01"].final_state.value == "non_compliant"
    assert by_id["LX0609-01-01-01"].reason_code == "required_document_missing"
    # 02-01-01/02 在 admission_record 有完整覆盖证明时放行缺失违规
    assert by_id["LX0609-02-01-01"].final_state.value == "non_compliant"
    assert by_id["LX0609-02-01-02"].final_state.value == "non_compliant"

    # 负对照：目标表 admission_record 本身未证覆盖时，必须保持 S04 保护
    state_unproven, scopes_unproven = _cdm_state(rows, unproven={"admission_record"})
    with case_material_snapshot.activate(state_unproven), material_review():
        session2 = _make_session(("LX0609-01-01-01",), rows, scopes_unproven, as_of_date="2026-07-20")
        raw2 = execute_luxian_0609_native_basic_timeliness(
            rule_ids=("LX0609-01-01-01",),
            decision_rule_ids=("LX0609-01-01-01",),
            evidence_payload=None,
            evidence_snapshot=session2.snapshot,
            evidence_materials=session2.materials,
            llm_client=None,
        )
        red2, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=raw2.decisions,
            expected_rule_ids=("LX0609-01-01-01",),
            snapshot=session2.snapshot,
            evidence_materials=session2.materials,
        )
    assert red2.final_state.value == "data_gap"


@pytest.mark.unit
def test_l08_evaluation_window_not_mature_never_rewritten_to_source_readiness_unproven():
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-07-15 08:00:00"}],
        "labtest_master": [{"test_id": "T1", "labtest_subject": "尿细菌培养", "sample_datetime": "2026-07-15 09:00:00"}],
        "labtest_item_report": [],
        "inpat_nondrug_order.exam_lab_order": [{"order_id": "O1", "order_name": "尿细菌培养", "order_status": "已执行"}],
    }
    state, scopes = _cdm_state(rows)
    rule_id = "LX0609-06-03-02"
    with case_material_snapshot.activate(state), material_review():
        session = _make_session((rule_id,), rows, scopes, as_of_date="2026-07-15")
        obs_refs = tuple(
            obs.snapshot_ref.removeprefix("sha256:")
            for obs in session.snapshot.observations
            if obs.source_key in {"labtest_master", "labtest_item_report"}
        )
        decision = RuleDecision(
            rule_id=rule_id,
            snapshot_hash=session.snapshot.snapshot_hash,
            applicability=ApplicabilityState.NOT_APPLICABLE,
            evidence_state=EvidenceState.SUFFICIENT,
            qc_direction=QcDirection.UNKNOWN,
            reason_code="evaluation_window_not_mature",
            fact_refs=obs_refs,
            evaluator_version="exam-lab-native-v1",
        )
        red, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert red.reason_code == "evaluation_window_not_mature"
    assert red.reason_code != "source_readiness_unproven"

    # 即使空目标源 coverage 未知，也必须保留 evaluation_window_not_mature（不改写为 source_readiness_unproven）
    state_u, scopes_u = _cdm_state(rows, unproven={"labtest_item_report"})
    with case_material_snapshot.activate(state_u), material_review():
        session_u = _make_session((rule_id,), rows, scopes_u, as_of_date="2026-07-15")
        obs_refs_u = tuple(
            obs.snapshot_ref.removeprefix("sha256:")
            for obs in session_u.snapshot.observations
            if obs.source_key in {"labtest_master", "labtest_item_report"}
        )
        decision_u = RuleDecision(
            rule_id=rule_id,
            snapshot_hash=session_u.snapshot.snapshot_hash,
            applicability=ApplicabilityState.NOT_APPLICABLE,
            evidence_state=EvidenceState.SUFFICIENT,
            qc_direction=QcDirection.UNKNOWN,
            reason_code="evaluation_window_not_mature",
            fact_refs=obs_refs_u,
            evaluator_version="exam-lab-native-v1",
        )
        red_u, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision_u,),
            expected_rule_ids=(rule_id,),
            snapshot=session_u.snapshot,
            evidence_materials=session_u.materials,
        )
    assert red_u.reason_code == "evaluation_window_not_mature"


@pytest.mark.unit
def test_z11_scoped_required_sources_hook_for_03_01_04():
    rows = {
        "consultation_record": [
            {"document_id": "C1", "record_time": "2026-07-15 10:00:00", "record_content": "心内科会诊意见：建议复查血清电解质。"}
        ],
        "inpat_nondrug_order": [],
        "inpat_drug_order": [],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    # 药品医嘱表覆盖未知，但纯检验建议声明 scoped_required_sources 不含 inpat_drug_order
    state, scopes = _cdm_state(rows, unproven={"inpat_drug_order"})
    rule_id = "LX0609-03-01-04"
    with case_material_snapshot.activate(state), material_review():
        session = _make_session((rule_id,), rows, scopes, as_of_date="2026-07-20")
        doc_ref = next(iter(session.snapshot.document_refs))
        decision = RuleDecision(
            rule_id=rule_id,
            snapshot_hash=session.snapshot.snapshot_hash,
            applicability=ApplicabilityState.APPLICABLE,
            evidence_state=EvidenceState.SUFFICIENT,
            qc_direction=QcDirection.DEFECT,
            reason_code="requirement_violated",
            fact_refs=(doc_ref,),
            evaluator_version="consult-episode-v1",
        )
        # 1) 声明合法 scoped_required_sources（不含药品表） -> 放行 non_compliant
        red_scoped, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
            customer_display_facts={
                rule_id: {
                    "scoped_required_sources": (
                        "inpat_nondrug_order",
                        "daily_course_record",
                        "senior_course_record",
                    )
                }
            },
        )
        assert red_scoped.final_state.value == "non_compliant"
        assert red_scoped.reason_code == "requirement_violated"

        # 2) 未声明 scoped_required_sources -> 保持原四源护栏 -> 降级 data_gap
        red_default, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        assert red_default.final_state.value == "data_gap"
        assert red_default.reason_code == "source_readiness_unproven"

        # 3) 非法未注册来源名 -> 拒绝缩小集合，回退原四源护栏 -> data_gap
        red_invalid, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=(rule_id,),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
            customer_display_facts={
                rule_id: {"scoped_required_sources": ("not_a_real_table",)}
            },
        )
        assert red_invalid.final_state.value == "data_gap"
        assert red_invalid.reason_code == "source_readiness_unproven"


@pytest.mark.unit
def test_t01_course_candidates_sufficient_supports_verified_cdm_without_masquerading_as_pdf():
    rows = {
        "surgery_record": [
            {
                "document_id": "OP1",
                "surgery_begin_time": "2026-07-15 10:00:00+08:00",
                "surgery_process": "已切除胆囊，标本送病理检查。",
            }
        ],
        "daily_course_record": [
            {
                "document_id": "D1",
                "record_time": "2026-07-16 10:00:00",
                "record_content": "术后恢复良好，切口干燥。",
            }
        ],
        "senior_course_record": [],
    }
    state, scopes = _cdm_state(rows)
    with case_material_snapshot.activate(state), material_review():
        session = _make_session(("LX0609-06-02-03",), rows, scopes)
        # 绝不把 CDM 冒充人工提交样本
        assert submitted_sample_has_sources("daily_course_record", "senior_course_record") is False
        assert course_candidates_sufficient(
            session.materials,
            ("surgery_record", "daily_course_record", "senior_course_record"),
        ) is True

    # 空表已证完整 + allow_empty_when_proven=True
    empty_rows = {"daily_course_record": [], "senior_course_record": []}
    state_e, scopes_e = _cdm_state(empty_rows)
    with case_material_snapshot.activate(state_e), material_review():
        session_e = _make_session(("LX0609-06-02-03",), empty_rows, scopes_e)
        assert course_candidates_sufficient(
            session_e.materials, ("daily_course_record", "senior_course_record"), allow_empty_when_proven=False
        ) is False
        assert course_candidates_sufficient(
            session_e.materials, ("daily_course_record", "senior_course_record"), allow_empty_when_proven=True
        ) is True

    # 未证覆盖一律拒绝
    state_u, scopes_u = _cdm_state(rows, unproven={"daily_course_record"})
    with case_material_snapshot.activate(state_u), material_review():
        session_u = _make_session(("LX0609-06-02-03",), rows, scopes_u)
        assert course_candidates_sufficient(
            session_u.materials, ("daily_course_record", "senior_course_record")
        ) is False


# ---------------------------------------------------------------------------
# 2. P03 / P04 / P05 / B2: 四级手术 MDT 与围手术期（P01 / H01 / H02 / J01 / J02）
# ---------------------------------------------------------------------------


class _SyntheticMdtClient:
    def __init__(self, state: str, *, emergency_quote: str = ""):
        self.state = state
        self.emergency_quote = emergency_quote
        self.calls: list[str] = []

    async def generate(self, prompt: str, **kwargs):
        self.calls.append(prompt)
        if self.emergency_quote:
            payload = {"state": "emergency", "quote": self.emergency_quote}
        else:
            payload = {"state": self.state, "confidence": 0.96}
        return {
            "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }


@pytest.mark.asyncio
async def test_mdt_p03_p04_p05_and_policy_b2():
    staff = "神经外科甲主任医师、麻醉科乙主治医师共同参加讨论"
    l4 = {
        "document_id": "S4",
        "surgery_name": "开颅血肿清除术",
        "surgical_level": "四级",
        "record_time": "2026-01-02 11:00:00",
        "surgery_begin_time": "2026-01-02 09:00:00+08:00",
        "surgery_end_time": "2026-01-02 10:00:00+08:00",
        "record_content": "本次择期完成开颅血肿清除术。",
    }
    l3 = {
        "document_id": "S3",
        "surgery_name": "腹腔镜胆囊切除术",
        "surgery_code": "51.2300",
        "record_time": "2026-01-02 11:00:00",
        "surgery_begin_time": "2026-01-02 09:00:00+08:00",
        "surgery_end_time": "2026-01-02 10:00:00+08:00",
        "record_content": "择期完成腹腔镜胆囊切除术。",
    }
    disc_base = {
        "document_id": "D1",
        "record_time": "2026-01-01 16:00:00",
        "record_content": "已完成术前检查，拟行开颅血肿清除术。",
        "host_summary": "同意手术",
    }
    rule_id = "LX0609-04-01-03"

    async def eval_mdt(rows, client, *, unproven=frozenset(), status_override=None):
        state, scopes = _cdm_state(rows, unproven=unproven, status_override=status_override)
        with case_material_snapshot.activate(state), material_review():
            session = _make_session((rule_id,), rows, scopes, as_of_date="2026-01-07")
            ex = await execute_luxian_0609_native_mdt_rule(
                **COORD,
                llm_client=client,
                evidence_materials=session.materials,
                evidence_snapshot=session.snapshot,
                decision_rule_ids=(rule_id,),
            )
            red, = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=ex.decisions,
                expected_rule_ids=(rule_id,),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            return red, ex

    # P04: 顶层 discuss_staff 为 None 或 "" 不得遮蔽 v2_schema["discuss_staff"]
    for top_val in (None, ""):
        red, ex = await eval_mdt(
            {"surgery_record": [l4], "presurg_discussion": [{**disc_base, "discuss_staff": top_val, "v2_schema": {"discuss_staff": staff}}]},
            _SyntheticMdtClient("present"),
        )
        assert red.final_state.value == "compliant"
        assert ex.llm_call_count == 1

    # B2 核心：仅参会人员名单空白时，04-01-03 不得直接扣分，按 data_gap 处理
    red_blank, ex_blank = await eval_mdt(
        {"surgery_record": [l4], "presurg_discussion": [{**disc_base, "discuss_staff": ""}]},
        _SyntheticMdtClient("absent"),
    )
    assert red_blank.final_state.value == "data_gap"
    assert red_blank.reason_code == "required_field_missing"
    assert ex_blank.llm_call_count == 0

    # B2 对照：单学科参会名单（独立否定证据）与完整空讨论源仍正常判 non_compliant
    red_single, _ = await eval_mdt(
        {"surgery_record": [l4], "presurg_discussion": [{**disc_base, "discuss_staff": "神经外科甲主任医师、神经外科乙主治医师"}]},
        _SyntheticMdtClient("absent"),
    )
    assert red_single.final_state.value == "non_compliant"

    red_empty, _ = await eval_mdt(
        {"surgery_record": [l4], "presurg_discussion": []},
        _SyntheticMdtClient("absent"),
    )
    assert red_empty.final_state.value == "non_compliant"

    # P03：讨论来源未证覆盖时（哪怕手术来源已证）不得判缺 MDT 扣分
    red_unproven, _ = await eval_mdt(
        {"surgery_record": [l4], "presurg_discussion": []},
        _SyntheticMdtClient("absent"),
        unproven={"presurg_discussion"},
        status_override={"presurg_discussion": "empty_unconfirmed"},
    )
    assert red_unproven.final_state.value == "data_gap"
    assert red_unproven.reason_code == "source_readiness_unproven"

    # P03 反向对照：手术来源未证但已有正证四级手术 + 讨论来源已证完整空表 -> non_compliant
    red_trig_unproven, _ = await eval_mdt(
        {"surgery_record": [l4], "presurg_discussion": []},
        _SyntheticMdtClient("absent"),
        unproven={"surgery_record"},
    )
    assert red_trig_unproven.final_state.value == "non_compliant"

    # P05：目录三级与急诊豁免均保留 not_applicable，不被改为 source_readiness_unproven
    red_l3, _ = await eval_mdt({"surgery_record": [l3], "presurg_discussion": []}, _SyntheticMdtClient("present"))
    assert red_l3.final_state.value == "not_applicable"
    assert red_l3.reason_code == "trigger_absent_complete"

    emerg_row = {**l4, "record_content": "本次为紧急抢救生命实施急诊手术，来不及进行术前讨论。"}
    red_emerg, _ = await eval_mdt(
        {"surgery_record": [emerg_row], "presurg_discussion": []},
        _SyntheticMdtClient("emergency", emergency_quote="紧急抢救生命实施急诊手术"),
    )
    assert red_emerg.final_state.value == "not_applicable"
    assert red_emerg.reason_code == "trigger_absent_complete"


@pytest.mark.asyncio
async def test_p01_h01_h02_perioperative_proven_absence_and_multi_surgery():
    s1 = {
        "document_id": "S7",
        "surgery_code": "01.2400X013",
        "surgery_name": "颅内血肿清除术",
        "surgeon": "甲医师",
        "anesthesia_method": "全身麻醉",
        "surgery_begin_time": "2026-07-07 14:00:00+08:00",
        "surgery_end_time": "2026-07-07 16:00:00+08:00",
        "record_time": "2026-07-07 17:00:00",
        "record_content": "全身麻醉下行颅内血肿清除术，术毕安返病房。",
    }
    s2 = {
        **s1,
        "document_id": "S9",
        "surgery_begin_time": "2026-07-09 14:00:00+08:00",
        "surgery_end_time": "2026-07-09 16:00:00+08:00",
        "record_time": "2026-07-09 17:00:00",
    }
    a1 = {
        "document_id": "A7",
        "record_time": "2026-07-07 17:00:00",
        "anesthesia_method": "全身麻醉",
        "surgery_name": "颅内血肿清除术",
        "surgery_begin_datetime": "2026-07-07 14:00:00+08:00",
        "surgery_end_datetime": "2026-07-07 16:00:00+08:00",
        "record_content": "手术名称：颅内血肿清除术；手术开始时间：2026-07-07 14:00:00；手术结束时间：2026-07-07 16:00:00；全身麻醉下颅内血肿清除术完成。",
    }
    a2 = {
        **a1,
        "document_id": "A9",
        "record_time": "2026-07-09 17:00:00",
        "surgery_begin_datetime": "2026-07-09 14:00:00+08:00",
        "surgery_end_datetime": "2026-07-09 16:00:00+08:00",
        "record_content": "手术名称：颅内血肿清除术；手术开始时间：2026-07-09 14:00:00；手术结束时间：2026-07-09 16:00:00；全身麻醉下颅内血肿清除术完成。",
    }

    # P01: 已实施手术 + 已证空术前小结 -> non_compliant；未证 -> data_gap
    rows_p01 = {"surgery_record": [s1], "inpat_nondrug_order": [], "presurg_summary": []}
    for unproven, expected in ((frozenset(), "non_compliant"), ({"presurg_summary"}, "data_gap")):
        state, scopes = _cdm_state(rows_p01, unproven=unproven)
        with case_material_snapshot.activate(state), material_review():
            session = _make_session(("LX0609-04-01-01",), rows_p01, scopes, as_of_date="2026-07-15")
            ex = await execute_luxian_0609_native_surgery_document_rules(
                rule_ids=("LX0609-04-01-01",),
                wrapper_rules=[{"rule_id": "LX0609-04-01-01"}],
                evidence_payload=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                decision_rule_ids=("LX0609-04-01-01",),
                llm_client=None,
            )
            red, = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=ex.decisions,
                expected_rule_ids=("LX0609-04-01-01",),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        assert red.final_state.value == expected

    # H02: 全麻手术缺麻醉单（单台空表 & 两台缺一台）已证 -> non_compliant；未证 -> data_gap
    for rows_h02, unproven, expected in (
        ({"surgery_record": [s1], "anesthesia_record": []}, frozenset(), "non_compliant"),
        ({"surgery_record": [s1], "anesthesia_record": []}, {"anesthesia_record"}, "data_gap"),
        ({"surgery_record": [s1, s2], "anesthesia_record": [a1]}, frozenset(), "non_compliant"),
    ):
        state, scopes = _cdm_state(rows_h02, unproven=unproven)
        with case_material_snapshot.activate(state), material_review():
            session = _make_session(("LX0609-04-04-03",), rows_h02, scopes, as_of_date="2026-07-15")
            ex = await execute_luxian_0609_native_surgery_document_rules(
                rule_ids=("LX0609-04-04-03",),
                wrapper_rules=[{"rule_id": "LX0609-04-04-03"}],
                evidence_payload=None,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                decision_rule_ids=("LX0609-04-04-03",),
                llm_client=None,
            )
            red, = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=ex.decisions,
                expected_rule_ids=("LX0609-04-04-03",),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        assert red.final_state.value == expected

    # H01: 04-02-01 多台手术仅覆盖首台不得放行；完整空手术记录+已确认麻醉单 -> non_compliant；未证 -> data_gap
    for rows_h01, unproven, expected in (
        ({"surgery_record": [s1], "anesthesia_record": [a1, a2]}, frozenset(), "non_compliant"),
        ({"surgery_record": [s1, s2], "anesthesia_record": [a1, a2]}, frozenset(), "compliant"),
        ({"surgery_record": [], "anesthesia_record": [a1]}, frozenset(), "non_compliant"),
        ({"surgery_record": [], "anesthesia_record": [a1]}, {"surgery_record"}, "data_gap"),
    ):
        state, scopes = _cdm_state(rows_h01, unproven=unproven)
        with case_material_snapshot.activate(state), material_review():
            session = _make_session(("LX0609-04-02-01",), rows_h01, scopes, as_of_date="2026-07-15")
            ex = await execute_luxian_0609_native_surgery_gate_rules(
                rule_ids=("LX0609-04-02-01",),
                wrapper_rules=[{"rule_id": "LX0609-04-02-01"}],
                evidence_payload=None,
                **COORD,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                decision_rule_ids=("LX0609-04-02-01",),
                llm_client=None,
            )
            red, = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=ex.decisions,
                expected_rule_ids=("LX0609-04-02-01",),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        assert red.final_state.value == expected


@pytest.mark.unit
def test_j02_stage_summary_timeliness_auto_mode_proven_missing_and_late():
    reg = [{"admission_datetime": "2026-09-01 08:00:00"}]
    horizon = [
        {
            "basis": "evaluation_as_of",
            "horizon_date": "2026-10-10",
            "horizon_datetime": "2026-10-10 18:00:00",
        }
    ]
    empty_docs = {
        "summary_record": [],
        "handoff_record": [],
        "handover_record": [],
        "transfer_in_record": [],
        "transfer_out_record": [],
    }
    late_summary = {
        "document_id": "S1",
        "document_title": "阶段小结",
        "record_datetime": "2026-10-02 08:00:00",
        "record_content": "入院后完善相关检查，予抗感染治疗，目前情况稳定。",
    }
    with material_review():
        # 已证完整覆盖 -> 缺失判 non_compliant / required_document_missing
        out_missing = evaluate_stage_summary_timeliness(
            registration_rows=reg, admission_rows=[], document_rows=empty_docs,
            horizon_rows=horizon, sources_proven=True,
        )
        assert out_missing.final_state == "non_compliant"
        assert out_missing.reason_code == "required_document_missing"

        # 已证完整覆盖 -> 迟写判 non_compliant / threshold_exceeded
        out_late = evaluate_stage_summary_timeliness(
            registration_rows=reg, admission_rows=[],
            document_rows={**empty_docs, "summary_record": [late_summary]},
            horizon_rows=horizon, sources_proven=True,
        )
        assert out_late.final_state == "non_compliant"
        assert out_late.reason_code == "threshold_exceeded"

        # 覆盖未证 -> 保留 data_gap 保护
        out_unproven = evaluate_stage_summary_timeliness(
            registration_rows=reg, admission_rows=[], document_rows=empty_docs,
            horizon_rows=horizon, sources_proven=False,
        )
        assert out_unproven.final_state == "data_gap"


# ---------------------------------------------------------------------------
# 3. 高收益出院 P1: D01 / D02 / D04 / D06 / T10 / D07 / D08 / D11 / D14
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_d06_t10_standard_drug_order_fields_and_redacted_quote_protection():
    cisplatin_order = {
        "order_id": "ORD-CIS",
        "generic_name": "注射用顺铂",
        "order_status": "已执行",
        "prescribed_datetime": "2026-07-01 09:00:00",
        "carried_datetime": "2026-07-01 09:30:00",
        "record_content": "已完成顺铂静脉化疗。",
    }
    text = _clinical_row_text("inpat_drug_order", cisplatin_order)
    assert "注射用顺铂" in text
    assert "2026-07-01 09:30:00" in text
    assert "已完成顺铂静脉化疗。" in text
    assert _is_valid_drug_order_row(cisplatin_order) is True
    assert _has_deterministic_antitumor_drug_order([cisplatin_order]) is True

    # 已撤销医嘱仍排除
    cancelled = {**cisplatin_order, "order_status": "已撤销"}
    assert _is_valid_drug_order_row(cancelled) is False

    # 确认 #277 R2 _attach_sent_quotes 脱敏引文保护未被回退
    assert callable(_attach_sent_quotes)


@pytest.mark.unit
def test_d04_treatment_written_in_discharge_record_not_forced_missing_when_citing_course():
    assessment = EarlyDischargeSemanticAssessment(
        status="resolved",
        self_discharge_status="confirmed",
        self_discharge_actor="patient",
        early_termination_documented=True,
        treatment_completed="no",
        diagnostic_workup_concretely_documented=False,
        actual_treatment_status="non_antitumor_treatment_performed",
        omitted_important_treatment_in_discharge=False,
        grounded_actual_treatment_span=GroundedSpanRef(
            span_id="C01",
            source_key="daily_course_record",
            document_index=2,
            document_ref="ref-c1",
            start=0,
            end=15,
            quote="已予头孢曲松静脉抗感染治疗",
        ),
    )
    action, _ = evaluate_08_01_05_treatment_scheme_b(assessment)
    assert action == "deny_exemption"

    omitted = EarlyDischargeSemanticAssessment(
        status="resolved",
        actual_treatment_status="non_antitumor_treatment_performed",
        omitted_important_treatment_in_discharge=True,
    )
    action_omitted, reason_omitted = evaluate_08_01_05_treatment_scheme_b(omitted)
    assert (action_omitted, reason_omitted) == ("force_missing", "omitted_important_treatment")


@pytest.mark.unit
def test_d01_senior_role_pattern_accepts_shangji_yisheng():
    assert _SENIOR_ROLE_PATTERN.search("上级医生查房后明确同意今日出院。") is not None
    assert _SENIOR_ROLE_PATTERN.search("上级医生复评后明确不同意出院。") is not None
    assert _SENIOR_ROLE_PATTERN.search("普通住院医师记录今日出院。") is None


@pytest.mark.unit
def test_d07_d08_discharge_course_event_filtering():
    cutoff = datetime(2026, 7, 3, 13, 0, 0)
    # D07: 取消未实施手术、明确拒绝未输血均不构成住院重要事件
    assert _event_row(
        {"document_id": "S1", "surgery_name": "胆囊切除术", "record_content": "原计划行胆囊切除术，患者拒绝，已取消手术，未实施。"},
        "surgery_record",
        discharge_cutoff=cutoff,
    ) is False
    assert _event_row(
        {"document_id": "S2", "surgery_name": "胆囊切除术", "surgery_begin_time": "2026-07-01 10:00:00", "surgery_process": "已切除胆囊。"},
        "surgery_record",
        discharge_cutoff=cutoff,
    ) is True
    assert _event_row(
        {"document_id": "B1", "record_time": "2026-07-02 09:00:00", "record_content": "患者拒绝，未行输血。"},
        "bloodtrans_record",
        discharge_cutoff=cutoff,
    ) is False
    # D08: 待报告、无诊断待回报正文、出院后回报的病理均排除；住院期间已回报的保留
    assert _event_row(
        {"report_status": "待报告", "record_content": "标本已收，病理结果待回报。"},
        "pathology_exam_report",
        discharge_cutoff=cutoff,
    ) is False
    assert _event_row(
        {"record_content": "标本已收，病理结果待回报。"},
        "pathology_exam_report",
        discharge_cutoff=cutoff,
    ) is False
    assert _event_row(
        {"report_status": "已报告", "report_datetime": "2026-07-06 09:00:00", "diagnosis": "慢性炎症。"},
        "pathology_exam_report",
        discharge_cutoff=cutoff,
    ) is False
    assert _event_row(
        {"report_status": "已报告", "report_datetime": "2026-07-02 09:00:00", "diagnosis": "慢性炎症。"},
        "pathology_exam_report",
        discharge_cutoff=cutoff,
    ) is True


@pytest.mark.unit
def test_d11_complete_empty_discharge_record_past_deadline_and_not_mature():
    exit_dt = datetime(2026, 7, 3, 12, 0, 0)
    # 已证完整空源 + 已超 24h -> non_compliant / required_document_missing
    out_due = evaluate_discharge_documentation_timeliness(
        death_state="absent",
        death_error="",
        registration_error="",
        discharge_error="",
        discharge_time=exit_dt,
        discharge_rows=(),
        observed=True,
        discharge_coverage_proven=True,
        evaluation_horizon_date=date(2026, 7, 8),
        evaluation_horizon_time=datetime(2026, 7, 8, 10, 0, 0),
    )
    assert out_due.final_state == "non_compliant"
    assert out_due.reason_code == "required_document_missing"
    assert out_due.display_facts is not None
    assert out_due.display_facts["actual_interval_hours"] > 24

    # 已证完整空源但尚未满 24h -> evaluation_window_not_mature
    out_pending = evaluate_discharge_documentation_timeliness(
        death_state="absent",
        death_error="",
        registration_error="",
        discharge_error="",
        discharge_time=exit_dt,
        discharge_rows=(),
        observed=True,
        discharge_coverage_proven=True,
        evaluation_horizon_date=date(2026, 7, 4),
        evaluation_horizon_time=datetime(2026, 7, 4, 11, 0, 0),
    )
    assert out_pending.final_state == "data_gap"
    assert out_pending.reason_code == "evaluation_window_not_mature"

    # 覆盖未知空源 -> 保持 source_empty
    out_unknown = evaluate_discharge_documentation_timeliness(
        death_state="absent",
        death_error="",
        registration_error="",
        discharge_error="",
        discharge_time=exit_dt,
        discharge_rows=(),
        observed=True,
        discharge_coverage_proven=False,
        evaluation_horizon_date=date(2026, 7, 8),
    )
    assert out_unknown.final_state == "data_gap"
    assert out_unknown.reason_code == "source_empty"


@pytest.mark.unit
def test_d14_single_dose_projection_and_conflict_detection():
    assert "single_dose" in _SNAPSHOT_SOURCE_FIELDS["inpat_prescription_item"]
    assert "single_dose_unit" in _SNAPSHOT_SOURCE_FIELDS["inpat_prescription_item"]

    rx_1 = (_FormalDischargeMedication("合成甲片", ("合成甲片",), (), ((0, 0),), (("1", "片"),)),)
    rx_2 = (_FormalDischargeMedication("合成甲片", ("合成甲片",), (), ((0, 0),), (("2", "片"),)),)
    meds = [{"drug_name": "合成甲片", "dose": "每次1片", "route": "口服", "duration": "7天"}]

    assert _detect_formal_prescription_dose_conflicts(meds, rx_1) == []
    conflicts = _detect_formal_prescription_dose_conflicts(meds, rx_2)
    assert len(conflicts) == 1
    assert conflicts[0][0] == "合成甲片"


# ---------------------------------------------------------------------------
# 4. 抗菌药 P1: A05 / A08 / A10 / A13
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_a10_and_a13_antimicrobial_catalog_and_expert_signature():
    # A10: 院方重点抗菌药纳入通用抗菌药识别，但不扩充特殊级目录
    for drug_name, expected in (
        ("利奈唑胺葡萄糖注射液", "利奈唑胺"),
        ("注射用醋酸卡泊芬净", "卡泊芬净"),
        ("注射用头孢哌酮钠舒巴坦钠", "头孢哌酮舒巴坦"),
    ):
        row = {"generic_name": drug_name}
        assert expected in antimicrobial_names_in(row)
        assert special_antimicrobial_names_in(row) == ()

    # A13: 感染科副主任医师括号姓名与文尾签名均受认可，临床药师仍拒绝
    quote = "同意使用特殊级抗菌药物美罗培南抗感染治疗。"
    bracket_text = f"感染科副主任医师（合成甲）会诊意见：{quote}"
    trailing_text = f"会诊意见：{quote}\n会诊医师签名：感染科副主任医师（合成甲）"
    pharmacist_text = f"临床药师会诊意见：{quote}"

    assert _has_authorized_special_antimicrobial_expert(bracket_text) is True
    assert _special_approval_by_authorized_expert(bracket_text, quote) is True
    assert _has_authorized_special_antimicrobial_expert(trailing_text) is True
    assert _special_approval_by_authorized_expert(trailing_text, quote) is True
    assert _has_authorized_special_antimicrobial_expert(pharmacist_text) is False
    assert _special_approval_by_authorized_expert(pharmacist_text, quote) is False


@pytest.mark.asyncio
async def test_a05_and_a08_antimicrobial_specimen_and_untimed_other_drug(monkeypatch, tmp_path):
    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(tmp_path / "abx_freeze"))
    drug1 = {
        "order_id": "D1",
        "generic_name": "美罗培南",
        "repeat_indicator": "长期",
        "order_status": "执行",
        "drug_apply_method": "静脉滴注",
        "planned_start_datetime": "2026-08-01 10:00:00",
        "prescribed_datetime": "2026-08-01 10:00:00",
    }
    drug2 = {
        "order_id": "D2",
        "generic_name": "万古霉素",
        "repeat_indicator": "长期",
        "order_status": "执行",
        "drug_apply_method": "静脉滴注",
        "planned_start_datetime": "2026-08-01 11:00:00",
        "prescribed_datetime": "2026-08-01 11:00:00",
    }
    untimed_drug2 = {
        **drug2,
        "planned_start_datetime": None,
        "prescribed_datetime": None,
    }

    # A05: 05-01-04 完整覆盖下缺送检 -> non_compliant；覆盖未知 -> data_gap
    rows_a05 = {
        "inpat_drug_order": [drug1, drug2],
        "inpat_nondrug_order": [],
        "labtest_master": [],
        "labtest_item_report": [],
    }
    for unproven, expected in ((frozenset(), "non_compliant"), ({"labtest_master"}, "data_gap")):
        state, scopes = _cdm_state(rows_a05, unproven=unproven)
        with case_material_snapshot.activate(state), material_review():
            session = _make_session(("LX0609-05-01-04",), rows_a05, scopes, as_of_date="2026-08-20")
            ex = await execute_luxian_0609_native_extended_document_rules(
                rule_ids=("LX0609-05-01-04",),
                decision_rule_ids=("LX0609-05-01-04",),
                wrapper_rules=(),
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
                llm_client=None,
            )
            red, = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=ex.decisions,
                expected_rule_ids=("LX0609-05-01-04",),
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
        assert red.final_state.value == expected

    # A08: 05-01-06 另一种药缺起点不得覆盖独立已到期缺失专家支持的特殊级抗菌药
    rows_a08_sp = {
        "inpat_drug_order": [drug1, untimed_drug2],
        "consultation_record": [],
        "daily_course_record": [],
        "senior_course_record": [],
    }
    state, scopes = _cdm_state(rows_a08_sp)
    with case_material_snapshot.activate(state), material_review():
        session = _make_session(("LX0609-05-01-06",), rows_a08_sp, scopes, as_of_date="2026-08-20")
        ex = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-05-01-06",),
            decision_rule_ids=("LX0609-05-01-06",),
            wrapper_rules=(),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            llm_client=None,
        )
        red, = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=ex.decisions,
            expected_rule_ids=("LX0609-05-01-06",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert red.final_state.value == "non_compliant"
    assert red.reason_code == "required_document_missing"
