"""WP-D 永久回归：H04 CT/MRI 唯一事件匹配、H08 培养零事件排除与 05-01-04 采样上下界、H07-2/H09 血尿常规、H07-4 危急值处置。"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import case_material_snapshot
from app.services.automatic_material_scope import describe_source
from app.services.luxian_0609.culture_trigger_absence import (
    SCHEMA_VERSION as CULTURE_ABSENCE_SCHEMA,
    assess_culture_trigger_candidates,
    is_verified_culture_absence,
    resolve_culture_trigger_absence,
)
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.exam_unique_event_matching import (
    match_unlinked_exam_events,
    resolve_unlinked_exam_events_with_llm,
)
from app.services.luxian_0609.extended_document.antimicrobial_family import (
    execute_antimicrobial_family,
)
from app.services.luxian_0609.extended_document.critical_value_family import (
    execute_critical_value_family,
)
from app.services.luxian_0609.handbook_exam_lab import (
    build_handbook_ledger,
    evaluate_report_completeness,
    extract_exam_report_fact,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.routine_lab_presence import (
    BLOOD_ITEMS,
    ITEM_SOURCE,
    URINE_ITEMS,
    evaluate_routine_lab_presence,
    safe_routine_lab_facts,
)
from app.services.material_review import material_review


class _StubLLMClient:
    def __init__(self, responses: Sequence[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls.append(prompt)
        if not self._responses:
            raise AssertionError("unexpected extra llm call")
        payload = self._responses.pop(0)
        content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60},
            "_api_time": 0.01,
        }


def _build_session(
    rule_ids: Sequence[str],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    visit_id: str = "V-WPD",
    horizon_date: str = "2026-06-10",
    horizon_datetime: str = "2026-06-10 12:00:00",
    truncated_sources: Sequence[str] = (),
):
    def reader(**kwargs: Any) -> SnapshotSourceRows:
        key = kwargs["source_key"]
        table_key = key.split(".")[0]
        rows = rows_by_source.get(key, rows_by_source.get(table_key, ()))
        return SnapshotSourceRows.create(
            source_key=key,
            rows=rows,
            truncated=key in truncated_sources or table_key in truncated_sources,
            limit_rows=200,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=tuple(rule_ids),
        institute_id="I1",
        patient_id="P1",
        visit_id=visit_id,
        source_schema=None,
        created_at="2026-06-11T09:00:00+08:00",
        row_reader=reader,
        evaluation_horizon_snapshot={
            "institute_id": "I1",
            "patient_id": "P1",
            "visit_id": visit_id,
            "record_scene": "final",
            "evaluation_basis": "discharge_datetime",
            "resolution_status": "resolved",
            "evaluation_horizon": horizon_date,
            "admission_datetime": "2026-06-01 08:00:00",
            "discharge_datetime": horizon_datetime,
            "discharge_time_precision": "datetime",
        },
    )


# =====================================================================
# 1. H04: CT/MRI 无关联编号唯一事件匹配 (06-01-03)
# =====================================================================


def test_h04_unique_ct_match_without_order_id_succeeds() -> None:
    rows = {
        "inpat_nondrug_order.exam_lab_order": (
            {
                "institute_id": "I1",
                "patient_id": "P1",
                "visit_id": "V1",
                "order_id": "ORD-CT-1",
                "order_name": "胸部CT平扫",
                "order_status": "已执行",
                "prescribed_datetime": "2026-06-02 09:00:00",
            },
        ),
        "exam_master": (
            {
                "institute_id": "I1",
                "patient_id": "P1",
                "visit_id": "V1",
                "exam_id": "EX-CT-1",
                "exam_name": "胸部CT平扫",
                "modality": "CT",
                "exam_datetime": "2026-06-02 10:00:00",
            },
        ),
        "exam_item_report": (
            {
                "institute_id": "I1",
                "patient_id": "P1",
                "visit_id": "V1",
                "exam_id": "EX-CT-1",
                "exam_name": "胸部CT平扫",
                "modality": "CT",
                "report_datetime": "2026-06-02 11:00:00",
                "report_status": "已审核",
                "exam_impression": "双肺未见明显实质性病变。",
            },
        ),
    }
    session = _build_session(("LX0609-06-01-03",), rows, visit_id="V1")
    with material_review():
        ledger = build_handbook_ledger(
            rule_ids=("LX0609-06-01-03",),
            snapshot=session.snapshot,
            materials=session.materials,
        )
        ev = evaluate_report_completeness("LX0609-06-01-03", ledger)
    assert ev.status == "compliant"
    assert ev.display_facts["event_count"] == 1
    assert ev.display_facts["event_results"][0]["issue_kind"] == "report_present"


@pytest.mark.parametrize(
    "case_name,order_row,master_row,report_row",
    [
        (
            "modality_mismatch_ct_vs_mri",
            {"order_id": "O1", "order_name": "头颅CT平扫", "prescribed_datetime": "2026-06-02 09:00:00"},
            {"exam_id": "E1", "exam_name": "头颅MRI平扫", "modality": "MRI"},
            {"exam_id": "E1", "exam_name": "头颅MRI平扫", "modality": "MRI", "report_datetime": "2026-06-02 11:00:00", "exam_impression": "脑实质未见异常。"},
        ),
        (
            "laterality_conflict_left_vs_right",
            {"order_id": "O1", "order_name": "左膝关节MRI平扫", "prescribed_datetime": "2026-06-02 09:00:00"},
            {"exam_id": "E1", "exam_name": "右膝关节MRI平扫", "modality": "MRI"},
            {"exam_id": "E1", "exam_name": "右膝关节MRI平扫", "modality": "MRI", "report_datetime": "2026-06-02 11:00:00", "exam_impression": "半月板损伤。"},
        ),
        (
            "protocol_conflict_enhanced_vs_plain",
            {"order_id": "O1", "order_name": "胸部CT增强", "prescribed_datetime": "2026-06-02 09:00:00"},
            {"exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT"},
            {"exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT", "report_datetime": "2026-06-02 11:00:00", "exam_impression": "右肺小结节。"},
        ),
        (
            "scope_conflict_multi_vs_single_region",
            {"order_id": "O1", "order_name": "胸部+上腹部CT平扫", "prescribed_datetime": "2026-06-02 09:00:00"},
            {"exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT"},
            {"exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT", "report_datetime": "2026-06-02 11:00:00", "exam_impression": "两肺纹理增多。"},
        ),
        (
            "reversed_timeline_report_before_order",
            {"order_id": "O1", "order_name": "胸部CT平扫", "prescribed_datetime": "2026-06-02 12:00:00"},
            {"exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT"},
            {"exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT", "report_datetime": "2026-06-02 10:00:00", "exam_impression": "两肺未见异常。"},
        ),
        (
            "visit_coordinate_conflict",
            {"visit_id": "V-A", "order_id": "O1", "order_name": "胸部CT平扫", "prescribed_datetime": "2026-06-02 09:00:00"},
            {"visit_id": "V-B", "exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT"},
            {"visit_id": "V-B", "exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT", "report_datetime": "2026-06-02 11:00:00", "exam_impression": "两肺未见异常。"},
        ),
    ],
)
def test_h04_rejects_mismatched_or_conflicting_candidates(
    case_name: str,
    order_row: dict[str, Any],
    master_row: dict[str, Any],
    report_row: dict[str, Any],
) -> None:
    rows = {
        "inpat_nondrug_order.exam_lab_order": (order_row,),
        "exam_master": (master_row,),
        "exam_item_report": (report_row,),
    }
    session = _build_session(("LX0609-06-01-03",), rows)
    with material_review():
        ledger = build_handbook_ledger(
            rule_ids=("LX0609-06-01-03",),
            snapshot=session.snapshot,
            materials=session.materials,
        )
        ev = evaluate_report_completeness("LX0609-06-01-03", ledger)
    assert ev.status == "data_gap", case_name


def test_h04_never_matches_repeat_exams_by_count_or_nearest_time() -> None:
    rows = {
        "inpat_nondrug_order.exam_lab_order": (
            {"order_id": "O1", "order_name": "胸部CT平扫", "prescribed_datetime": "2026-06-02 08:00:00"},
            {"order_id": "O2", "order_name": "胸部CT平扫", "prescribed_datetime": "2026-06-05 08:00:00"},
        ),
        "exam_master": (
            {"exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT"},
            {"exam_id": "E2", "exam_name": "胸部CT平扫", "modality": "CT"},
        ),
        "exam_item_report": (
            {"exam_id": "E1", "exam_name": "胸部CT平扫", "modality": "CT", "report_datetime": "2026-06-02 10:00:00", "exam_impression": "肺炎。"},
            {"exam_id": "E2", "exam_name": "胸部CT平扫", "modality": "CT", "report_datetime": "2026-06-05 10:00:00", "exam_impression": "炎症吸收。"},
        ),
    }
    session = _build_session(("LX0609-06-01-03",), rows)
    with material_review():
        ledger = build_handbook_ledger(
            rule_ids=("LX0609-06-01-03",),
            snapshot=session.snapshot,
            materials=session.materials,
        )
        ev = evaluate_report_completeness("LX0609-06-01-03", ledger)
    assert ev.status == "data_gap"


def test_h04_carried_datetime_never_proves_ct_completed() -> None:
    fact = extract_exam_report_fact(
        "ref1",
        {"order_id": "O1", "order_name": "胸部CT平扫", "carried_datetime": "2026-06-02 09:30:00"},
        imaging=True,
        culture=False,
    )
    assert fact.performed is False


@pytest.mark.asyncio
async def test_h04_llm_semantic_site_equivalence_callback_matches_uncertain_site() -> None:
    rows = {
        "inpat_nondrug_order.exam_lab_order": (
            {"order_id": "O1", "order_name": "颞下颌关节CT平扫", "prescribed_datetime": "2026-06-02 09:00:00"},
        ),
        "exam_master": (
            {"exam_id": "E1", "exam_name": "TMJ CT平扫", "modality": "CT"},
        ),
        "exam_item_report": (
            {"exam_id": "E1", "exam_name": "TMJ CT平扫", "modality": "CT", "report_datetime": "2026-06-02 11:00:00", "exam_impression": "双侧髁突形态规则。"},
        ),
    }
    session = _build_session(("LX0609-06-01-03",), rows)
    stub = _StubLLMClient([{"results": [{"pair_id": "P1", "equivalent": True}]}])
    with material_review():
        ledger = build_handbook_ledger(
            rule_ids=("LX0609-06-01-03",),
            snapshot=session.snapshot,
            materials=session.materials,
        )
        ledger2, calls, *_ = await resolve_unlinked_exam_events_with_llm(ledger, llm_client=stub)
        ev = evaluate_report_completeness("LX0609-06-01-03", ledger2)
    assert calls == 1
    assert ev.status == "compliant"


# =====================================================================
# 2. H08: 细菌培养零事件受控排除、06-03-02 执行时间 & 05-01-04 采样上下界
# =====================================================================


def test_h08_06_03_02_culture_accepts_sample_received_test_and_carried_datetime() -> None:
    for field in ("sample_datetime", "received_datetime", "test_datetime", "carried_datetime"):
        fact = extract_exam_report_fact(
            "ref1",
            {"test_id": "T1", "labtest_subject": "血培养", field: "2026-06-02 09:00:00"},
            imaging=False,
            culture=True,
        )
        assert fact.performed is True, field
    # report_time 不得替代采样时间证明已采样（缺正文/未发布时仍为 False）
    report_only_fact = extract_exam_report_fact(
        "ref2",
        {"test_id": "T2", "labtest_subject": "血培养", "report_time": "2026-06-02 12:00:00"},
        imaging=False,
        culture=True,
    )
    assert report_only_fact.performed is False


@pytest.mark.asyncio
async def test_h08_culture_trigger_absence_paradigm_b_positive_and_boundaries() -> None:
    discharge_text = "出院记录：患者因急性胆囊炎入院，住院期间予禁食水、补液及对症治疗，未行细菌培养检查，病情平稳后出院。"
    rows = {
        "inpat_nondrug_order": (
            {"order_id": "O1", "order_name": "常规心电监护", "order_type": "护理", "order_status": "已执行"},
        ),
        "inpat_nondrug_order.exam_lab_order": (),
        "labtest_master": (),
        "labtest_item_report": (),
        "discharge_record": (
            {
                "document_id": "DIS-1",
                "document_title": "出院记录",
                "record_content": discharge_text,
            },
        ),
        "daily_course_record": (),
        "senior_course_record": (),
        "first_course_record": (),
        "consultation_record": (),
    }
    session = _build_session(
        ("LX0609-06-03-02", "LX0609-06-03-03", "LX0609-06-03-04"),
        rows,
        visit_id="V-CULT-ABSENT",
    )
    stub = _StubLLMClient(
        [
            {
                "schema_version": CULTURE_ABSENCE_SCHEMA,
                "status": "confirmed_no_culture",
                "doc_id": "N1",
                "evidence_quote": "住院期间予禁食水、补液及对症治疗，未行细菌培养检查",
            }
        ]
    )
    with material_review():
        res = await resolve_culture_trigger_absence(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=stub,
            rule_id="LX0609-06-03-02",
        )
        assert res.confirmed_absent is True
        assert res.llm_call_count == 1
        assert is_verified_culture_absence(snapshot=session.snapshot, materials=session.materials) is True

        # 同快照第二次请求复用缓存（0 次新增调用）
        res2 = await resolve_culture_trigger_absence(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=stub,
            rule_id="LX0609-06-03-03",
        )
        assert res2.confirmed_absent is True
        assert res2.from_cache is True
        assert res2.llm_call_count == 0

        # 红线：绝对禁止对 05-01-04 放行零培养排除！
        res_05_01_04 = await resolve_culture_trigger_absence(
            snapshot=session.snapshot,
            materials=session.materials,
            llm_client=stub,
            rule_id="LX0609-05-01-04",
        )
        assert res_05_01_04.confirmed_absent is False
        assert res_05_01_04.hard_blocked is True

        # 端到端通过 native_exam_lab_execution 校验 06-03-02/03/04 均判 not_applicable
        exec_res = await execute_luxian_0609_native_exam_lab_rules(
            rule_ids=("LX0609-06-03-02", "LX0609-06-03-03", "LX0609-06-03-04"),
            decision_rule_ids=("LX0609-06-03-02", "LX0609-06-03-03", "LX0609-06-03-04"),
            wrapper_rules=(),
            evidence_payload={},
            llm_client=stub,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
        by_rule = {d.rule_id: d for d in exec_res.decisions}
        for rid in ("LX0609-06-03-02", "LX0609-06-03-03", "LX0609-06-03-04"):
            assert by_rule[rid].applicability.value == "not_applicable"
            assert by_rule[rid].reason_code == "trigger_absent_complete"


@pytest.mark.asyncio
async def test_h08_culture_absence_rejects_empty_narrative_and_counter_evidence() -> None:
    # 仅有首程而无住院中后期病程/出院记录 → 严禁空表直判不适用
    first_only_rows = {
        "labtest_master": (),
        "labtest_item_report": (),
        "first_course_record": (
            {"document_id": "FC1", "record_content": "首次病程：患者入院拟予对症治疗。"},
        ),
        "discharge_record": (),
        "daily_course_record": (),
        "senior_course_record": (),
    }
    sess_empty = _build_session(("LX0609-06-03-02",), first_only_rows, visit_id="V-FIRST-ONLY")
    cand = assess_culture_trigger_candidates(snapshot=sess_empty.snapshot, materials=sess_empty.materials)
    assert cand.hard_blocked is True
    assert cand.block_reason == "mid_late_narrative_missing"

    # 叙事发现培养反证 → 早停且 fail-closed
    counter_rows = {
        **first_only_rows,
        "daily_course_record": (
            {"document_id": "DC1", "record_content": "今日发热39℃，已留取血培养两套送微生物室。"},
        ),
    }
    sess_counter = _build_session(("LX0609-06-03-02",), counter_rows, visit_id="V-COUNTER")
    stub_counter = _StubLLMClient(
        [
            {
                "schema_version": CULTURE_ABSENCE_SCHEMA,
                "status": "culture_performed_or_sent",
                "doc_id": "N1",
                "evidence_quote": "已留取血培养两套送微生物室",
            }
        ]
    )
    res = await resolve_culture_trigger_absence(
        snapshot=sess_counter.snapshot,
        materials=sess_counter.materials,
        llm_client=stub_counter,
        rule_id="LX0609-06-03-02",
    )
    assert res.confirmed_absent is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name,lab_master,lab_item,expected_state,expected_reason",
    [
        (
            "received_before_first_order_proves_compliant",
            (
                {
                    "test_id": "T1",
                    "labtest_subject": "微生物实验室",
                    "specimen": "血",
                    "request_datetime": "2026-06-02 08:00:00",
                    "sample_datetime": None,
                    "received_datetime": "2026-06-02 08:30:00",
                    "report_datetime": "2026-06-05 10:00:00",
                },
            ),
            ({"test_id": "T1", "item_name": "血培养", "result": "阴性"},),
            "compliant",
            "requirement_satisfied",
        ),
        (
            "sample_before_first_order_even_with_backfilled_request_proves_compliant",
            (
                {
                    "test_id": "T2",
                    "labtest_subject": "微生物实验室",
                    "specimen": "痰",
                    "request_datetime": "2026-06-03 14:00:00",
                    "sample_datetime": "2026-06-02 08:30:00",
                    "received_datetime": "2026-06-02 09:00:00",
                },
            ),
            ({"test_id": "T2", "item_name": "痰培养", "result": "无致病菌"},),
            "compliant",
            "requirement_satisfied",
        ),
        (
            "request_after_first_order_without_sample_never_judges_non_compliant",
            (
                {
                    "test_id": "T3",
                    "labtest_subject": "微生物实验室",
                    "specimen": "痰",
                    "request_datetime": "2026-06-03 14:00:00",
                    "sample_datetime": None,
                    "received_datetime": "2026-06-03 14:20:00",
                    "report_datetime": "2026-06-05 10:00:00",
                },
            ),
            ({"test_id": "T3", "item_name": "痰培养", "result": "正常菌群"},),
            "data_gap",
            "authoritative_time_missing",
        ),
        (
            "request_after_received_clock_inversion_fails_closed",
            (
                {
                    "test_id": "T4",
                    "labtest_subject": "微生物实验室",
                    "specimen": "血",
                    "request_datetime": "2026-06-02 08:50:00",
                    "sample_datetime": None,
                    "received_datetime": "2026-06-02 08:30:00",
                    "report_datetime": "2026-06-05 10:00:00",
                },
            ),
            ({"test_id": "T4", "item_name": "血培养", "result": "阴性"},),
            "data_gap",
            "authoritative_time_missing",
        ),
        (
            "zero_culture_never_makes_05_01_04_not_applicable",
            (),
            (),
            "data_gap",
            "source_empty",
        ),
    ],
)
async def test_h08_05_01_04_sample_and_received_bounds(
    case_name: str,
    lab_master: tuple[dict[str, Any], ...],
    lab_item: tuple[dict[str, Any], ...],
    expected_state: str,
    expected_reason: str,
) -> None:
    rows = {
        "inpat_drug_order": (
            {
                "order_id": "D1",
                "generic_name": "注射用哌拉西林钠他唑巴坦钠",
                "order_status": "已执行",
                "planned_start_datetime": "2026-06-03 09:00:00",
            },
            {
                "order_id": "D2",
                "generic_name": "注射用美罗培南",
                "order_status": "已执行",
                "planned_start_datetime": "2026-06-04 09:00:00",
            },
        ),
        "labtest_master": lab_master,
        "labtest_item_report": lab_item,
        "inpat_nondrug_order": (),
    }
    session = _build_session(("LX0609-05-01-04",), rows, visit_id=f"V-054-{case_name}")
    with material_review():
        out = await execute_antimicrobial_family(
            rule_ids=("LX0609-05-01-04",),
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    decision = out.decisions[0]
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=(decision,),
        expected_rule_ids=("LX0609-05-01-04",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state.value == expected_state, case_name
    assert reduced.reason_code == expected_reason, case_name


# =====================================================================
# 3. H07-2 & H09: 血尿常规 3 处确定性 Bug 修复 & 本院住院转抄
# =====================================================================


def _routine_base_sources(panel: str = "blood") -> dict[str, Any]:
    start = datetime(2026, 6, 1, 8, 0, 0)
    end = start + timedelta(hours=72)
    items_map = BLOOD_ITEMS if panel == "blood" else URINE_ITEMS
    report_dt = start + timedelta(hours=10)
    return {
        "inpat_registration": (("reg", {"admission_datetime": start.isoformat(sep=" ")}),),
        "evaluation_context.horizon": (
            ("h", {"basis": "discharge_date", "horizon_datetime": end.isoformat(sep=" "), "horizon_date": end.date().isoformat()}),
        ),
        "labtest_master": (
            ("m1", {"test_id": "T1", "labtest_subject": "血常规" if panel == "blood" else "尿常规", "report_datetime": report_dt.isoformat(sep=" ")}),
        ),
        ITEM_SOURCE: tuple(
            (
                f"i-{code}",
                {
                    "test_id": "T1",
                    "item_code": code,
                    "item_name": name,
                    "result": "5.0" if panel == "blood" else "阴性",
                    "report_time": report_dt.isoformat(sep=" "),
                },
            )
            for code, name in items_map.items()
        ),
        "admission_record": (),
        "first_course_record": (),
        "daily_course_record": (),
        "senior_course_record": (),
    }


def test_h07_2_non_routine_master_without_details_does_not_pollute_unresolved() -> None:
    data = _routine_base_sources("blood")
    # 仅保留非血常规主表（生化全套、尿常规）且无明细，不含血常规主表 → 应正常判 non_compliant 而非被污染成 data_gap
    data["labtest_master"] = (
        ("m-bio", {"test_id": "T-BIO", "labtest_subject": "生化全套", "report_datetime": "2026-06-02 10:00:00"}),
        ("m-urine", {"test_id": "T-UR", "labtest_subject": "尿常规", "report_datetime": "2026-06-02 10:00:00"}),
    )
    data[ITEM_SOURCE] = ()
    out = evaluate_routine_lab_presence(rule_id="LX0609-06-03-05", sources=data)
    assert out.status == "non_compliant"

    # 但若主表为泛称“检验”或“血常规”且缺明细，仍必须 fail-closed 保留 data_gap
    data["labtest_master"] = (
        ("m-blood", {"test_id": "T-BLD", "labtest_subject": "血常规", "report_datetime": "2026-06-02 10:00:00"}),
    )
    out_gap = evaluate_routine_lab_presence(rule_id="LX0609-06-03-05", sources=data)
    assert out_gap.status == "data_gap"


def test_h07_2_same_event_report_time_second_diff_and_canonical_aliases() -> None:
    data = _routine_base_sources("blood")
    # 主表 18:00:00，明细 18:00:18（同 test_id 差 18 秒）且使用规范别名“白细胞”“血红蛋白浓度”“红细胞压积”
    master_dt = datetime(2026, 6, 1, 18, 0, 0)
    item_dt = datetime(2026, 6, 1, 18, 0, 18)
    data["labtest_master"] = (
        ("m1", {"test_id": "T1", "labtest_subject": "血常规", "report_datetime": master_dt.isoformat(sep=" ")}),
    )
    alias_overrides = {"AA001": "白细胞", "AA013": "血红蛋白浓度", "AA014": "红细胞压积"}
    data[ITEM_SOURCE] = tuple(
        (
            f"i-{code}",
            {
                "test_id": "T1",
                "item_code": code,
                "item_name": alias_overrides.get(code, name),
                "result": "6.2",
                "report_time": item_dt.isoformat(sep=" "),
            },
        )
        for code, name in BLOOD_ITEMS.items()
    )
    out = evaluate_routine_lab_presence(rule_id="LX0609-06-03-05", sources=data)
    assert out.status == "compliant"

    # 超过 60 秒秒差或跨 test_id 仍严格拒绝
    far_dt = datetime(2026, 6, 1, 18, 5, 0)
    data[ITEM_SOURCE] = tuple(
        (ref, {**row, "report_time": far_dt.isoformat(sep=" ")})
        for ref, row in data[ITEM_SOURCE]
    )
    out_far = evaluate_routine_lab_presence(rule_id="LX0609-06-03-05", sources=data)
    assert out_far.status == "data_gap"


def test_h09_verifiable_inpatient_transcription_and_vague_rejection() -> None:
    data = _routine_base_sources("blood")
    data["labtest_master"] = ()
    data[ITEM_SOURCE] = ()
    good_text = "2026-06-02 本院复查血常规：WBC 8.6×10^9/L，Hb 126g/L，PLT 215×10^9/L。"
    data["daily_course_record"] = (
        (
            "dc1",
            {
                "document_id": "DC-1",
                "record_time": "2026-06-02 16:00:00",
                "record_content": good_text,
            },
        ),
    )
    out = evaluate_routine_lab_presence(
        rule_id="LX0609-06-03-05",
        sources=data,
        transcription_payload={
            "status": "found",
            "transcription_kind": "inpatient",
            "doc_id": "D1",
            "report_date": "2026-06-02",
            "evidence_quote": good_text,
            "matched_item_count": 3,
        },
    )
    assert out.status == "compliant"
    assert out.facts["evidence_kind"] == "inpatient_transcription"
    assert safe_routine_lab_facts("LX0609-06-03-05", out.facts) is not None

    # 笼统描述“血常规正常”严禁放行
    vague_text = "2026-06-02 本院复查血常规正常，完善相关检查。"
    data["daily_course_record"] = (
        ("dc2", {"document_id": "DC-2", "record_time": "2026-06-02 16:00:00", "record_content": vague_text}),
    )
    out_vague = evaluate_routine_lab_presence(
        rule_id="LX0609-06-03-05",
        sources=data,
        transcription_payload={
            "status": "found",
            "transcription_kind": "inpatient",
            "doc_id": "D1",
            "report_date": "2026-06-02",
            "evidence_quote": vague_text,
            "matched_item_count": 1,
        },
    )
    assert out_vague.status == "data_gap"

    # 外院来源或超 48h 时限（第 5 天）严禁放行
    external_text = "2026-06-02 外院查血常规：WBC 8.6，Hb 126g/L。"
    data["daily_course_record"] = (
        ("dc3", {"document_id": "DC-3", "record_time": "2026-06-02 16:00:00", "record_content": external_text}),
    )
    out_ext = evaluate_routine_lab_presence(
        rule_id="LX0609-06-03-05",
        sources=data,
        transcription_payload={
            "status": "found",
            "transcription_kind": "inpatient",
            "doc_id": "D1",
            "report_date": "2026-06-02",
            "evidence_quote": external_text,
            "matched_item_count": 2,
        },
    )
    assert out_ext.status == "data_gap"

    late_text = "2026-06-06 本院复查血常规：WBC 8.6，Hb 126g/L。"
    data["evaluation_context.horizon"] = (
        ("h", {"basis": "discharge_date", "horizon_datetime": "2026-06-08 08:00:00", "horizon_date": "2026-06-08"}),
    )
    data["daily_course_record"] = (
        ("dc4", {"document_id": "DC-4", "record_time": "2026-06-06 16:00:00", "record_content": late_text}),
    )
    out_late = evaluate_routine_lab_presence(
        rule_id="LX0609-06-03-05",
        sources=data,
        transcription_payload={
            "status": "found",
            "transcription_kind": "inpatient",
            "doc_id": "D1",
            "report_date": "2026-06-06",
            "evidence_quote": late_text,
            "matched_item_count": 2,
        },
    )
    assert out_late.status == "data_gap"


# =====================================================================
# 4. H07-4: 危急值处置 (06-04-01/02) physician_sign_datetime 与正文实际处置时刻
# =====================================================================


@pytest.mark.asyncio
async def test_h07_4_crisis_physician_sign_datetime_auxiliary_evidence() -> None:
    # 专表缺 record_time / submit_datetime，仅携带 physician_sign_datetime（3h 内）→ 两项均合规
    rows_timely = {
        "labtest_master": ({"test_id": "T1", "report_datetime": "2026-06-02 10:00:00"},),
        "labtest_item_report": (
            {
                "document_id": "L1",
                "test_id": "T1",
                "item_name": "钾离子",
                "result": "2.6",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-02 10:00:00",
            },
        ),
        "crisis_value_record": (
            {
                "document_id": "CV1",
                "test_id": "T1",
                "physician_sign": "张医师",
                "physician_sign_datetime": "2026-06-02 13:00:00",
                "record_content": "血钾2.6mmol/L，已予氯化钾静滴补钾处理并复查电解质。",
            },
        ),
    }
    sess = _build_session(("LX0609-06-04-01", "LX0609-06-04-02"), rows_timely, visit_id="V-CV-SIGN-OK")
    with material_review():
        out = await execute_critical_value_family(
            rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
            horizon_rows=({"basis": "discharge_date", "horizon_datetime": "2026-06-10 12:00:00"},),
            horizon_error="",
        )
    by_rule = {d.rule_id: d for d in out.decisions}
    assert by_rule["LX0609-06-04-01"].qc_direction.value == "satisfied"
    assert by_rule["LX0609-06-04-02"].qc_direction.value == "satisfied"

    # physician_sign_datetime 晚于 6h（18:00）且正文无具体处置时刻 → 06-04-02 合规、06-04-01 保持 data_gap（绝不猜超时！）
    rows_late_sign = {
        **rows_timely,
        "crisis_value_record": (
            {
                "document_id": "CV2",
                "test_id": "T1",
                "physician_sign": "张医师",
                "physician_sign_datetime": "2026-06-02 18:00:00",
                "record_content": "血钾2.6mmol/L，已予氯化钾静滴补钾处理并复查电解质。",
            },
        ),
    }
    sess_late = _build_session(("LX0609-06-04-01", "LX0609-06-04-02"), rows_late_sign, visit_id="V-CV-SIGN-LATE")
    with material_review():
        out_late = await execute_critical_value_family(
            rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            evidence_snapshot=sess_late.snapshot,
            evidence_materials=sess_late.materials,
            horizon_rows=({"basis": "discharge_date", "horizon_datetime": "2026-06-10 12:00:00"},),
            horizon_error="",
        )
    by_rule_late = {d.rule_id: d for d in out_late.decisions}
    assert by_rule_late["LX0609-06-04-02"].qc_direction.value == "satisfied"
    assert by_rule_late["LX0609-06-04-01"].evidence_state.value == "data_gap"


@pytest.mark.asyncio
async def test_h07_4_course_body_actual_disposition_time_vs_written_time() -> None:
    # 病程书写时间为报告后 8 小时（18:00），但正文明确记载 11:30（1.5h）已实施补钾 → 06-04-01 与 06-04-02 均合规
    rows = {
        "labtest_master": ({"test_id": "T1", "report_datetime": "2026-06-02 10:00:00"},),
        "labtest_item_report": (
            {
                "document_id": "L1",
                "test_id": "T1",
                "item_name": "血钾",
                "result": "2.6",
                "abnormal_indicator": "PL",
                "report_time": "2026-06-02 10:00:00",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "DC1",
                "record_datetime": "2026-06-02 18:00:00",
                "record_content": "日常病程：11:30 接报血钾2.6mmol/L危急值后立即予以氯化钾静滴补钾处理，复查电解质。",
            },
        ),
    }
    sess = _build_session(("LX0609-06-04-01", "LX0609-06-04-02"), rows, visit_id="V-CV-BODY-TIMELY")
    stub = _StubLLMClient(
        [
            {
                "results": [
                    {
                        "event_id": "E1",
                        "status": "matched",
                        "doc_id": "D1",
                        "evidence_quote": "11:30 接报血钾2.6mmol/L危急值后立即予以氯化钾静滴补钾处理",
                    }
                ]
            }
        ]
    )
    with material_review():
        out = await execute_critical_value_family(
            rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            evidence_snapshot=sess.snapshot,
            evidence_materials=sess.materials,
            horizon_rows=({"basis": "discharge_date", "horizon_datetime": "2026-06-10 12:00:00"},),
            horizon_error="",
            llm_client=stub,
        )
    by_rule = {d.rule_id: d for d in out.decisions}
    assert by_rule["LX0609-06-04-01"].qc_direction.value == "satisfied"
    assert by_rule["LX0609-06-04-02"].qc_direction.value == "satisfied"

    # 若正文明确声明“首次危急值有效处置时间：17:30”（超 6h）→ 06-04-01 判超时违规、06-04-02 合规
    rows_overdue = {
        **rows,
        "daily_course_record": (
            {
                "document_id": "DC2",
                "record_datetime": "2026-06-02 18:00:00",
                "record_content": "危急值处理记录：血钾2.6mmol/L，首次危急值有效处置时间：17:30，予以氯化钾静滴补钾处理。",
            },
        ),
    }
    sess_od = _build_session(("LX0609-06-04-01", "LX0609-06-04-02"), rows_overdue, visit_id="V-CV-BODY-OVERDUE")
    stub_od = _StubLLMClient(
        [
            {
                "results": [
                    {
                        "event_id": "E1",
                        "status": "matched",
                        "doc_id": "D1",
                        "evidence_quote": "血钾2.6mmol/L，首次危急值有效处置时间：17:30，予以氯化钾静滴补钾处理",
                    }
                ]
            }
        ]
    )
    with material_review():
        out_od = await execute_critical_value_family(
            rule_ids=("LX0609-06-04-01", "LX0609-06-04-02"),
            evidence_snapshot=sess_od.snapshot,
            evidence_materials=sess_od.materials,
            horizon_rows=({"basis": "discharge_date", "horizon_datetime": "2026-06-10 12:00:00"},),
            horizon_error="",
            llm_client=stub_od,
        )
    by_rule_od = {d.rule_id: d for d in out_od.decisions}
    assert by_rule_od["LX0609-06-04-01"].qc_direction.value == "defect"
    assert by_rule_od["LX0609-06-04-01"].reason_code == "threshold_exceeded"
    assert by_rule_od["LX0609-06-04-02"].qc_direction.value == "satisfied"
