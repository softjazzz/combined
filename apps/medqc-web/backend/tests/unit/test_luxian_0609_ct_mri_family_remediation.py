"""CT/MRI 五条质控规则专项修复的永久合成回归测试。

覆盖范围：
1. B1: LX0609-06-01-02/04/05 非目标检查 not_applicable 与 06-01-01/03 对齐，且拒绝空壳行与有 CT 医嘱无 CT 报告场景。
2. B4: 06-01-02/04/05 基于已观察正式 CT/MRI 报告的正向不适用放行，且存在未配对有效目标医嘱时坚决不放行。
3. B2: 06-01-01 重复检查 report_time 回退、异日未确认医嘱不毒杀正式报告、同日冲突保护、严格当日回退及原因码对齐。
"""

from __future__ import annotations

import json

import pytest

from app.services.luxian_0609.ct_order_course_consistency import (
    CourseClause,
    CtReviewInput,
    SCHEMA_VERSION as CT_SCHEMA_VERSION,
    evaluate_ct_review,
)
from app.services.luxian_0609.decision_binding import bind_and_reduce_luxian_0609_rule_decisions
from app.services.luxian_0609.exam_lab_result_mapping import (
    ExamLabOutcome,
    build_exam_lab_rule_decision,
)
from app.services.luxian_0609.handbook_exam_lab import HandbookEvent
from app.services.luxian_0609.canonical_result_finalizer import finalize_luxian_0609_reduced_customer_result
from app.services.luxian_0609.native_exam_lab_execution import _has_unmatched_effective_exam_orders
from app.services.material_review import material_review, trigger_rows_identifiable
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)

from test_lx0609_evidence_first_060401 import _unknown_scope
from test_qc_poc_material_to_verdict import (
    ORDER,
    at,
    exercise,
    imaging_rows,
)


def _non_target_exam_rows() -> dict[str, list[dict]]:
    return {
        "inpat_registration": [{"admission_datetime": at(0)}],
        "inpat_registration.discharge_horizon": [{"discharge_datetime": at(12, 6)}],
        ORDER: [{"order_id": "US-1", "order_name": "腹部彩色多普勒超声", "order_status": "执行"}],
        "exam_master": [{
            "exam_id": "EX-US-1",
            "order_id": "US-1",
            "performed_dept": "超声科",
            "report_time": at(10),
        }],
        "exam_item_report": [{
            "document_id": "REP-US-1",
            "exam_id": "EX-US-1",
            "description": "肝胆胰脾超声未见明显异常。",
            "impression": "腹部超声未见明显异常。",
            "report_time": at(10),
        }],
        "first_course_record": [{
            "document_id": "FC-1",
            "record_time": at(4),
            "record_content": "患者一般情况稳定，已行腹部超声检查。",
        }],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_id", ["LX0609-06-01-02", "LX0609-06-01-04", "LX0609-06-01-05"])
async def test_b1_non_target_exams_return_not_applicable_under_material_review(rule_id):
    """仅有可识别的非 CT/MRI 检查（如超声）时，06-01-02/04/05 与 06-01-01/03 统一判不适用并签发合法回执。"""
    rows = _non_target_exam_rows()
    with material_review():
        result = (await exercise((rule_id,), rows, protocol=True))[rule_id]
    assert (result["status"], result["reason_code"]) == ("not_applicable", "trigger_absent_complete")
    receipt = result.get("applicability_receipt")
    assert receipt is not None
    assert receipt["rule_id"] == rule_id
    assert receipt["status"] == "not_applicable"


@pytest.mark.parametrize("rule_id", ["LX0609-06-01-02", "LX0609-06-01-04", "LX0609-06-01-05"])
def test_b1_unnamed_blank_exam_rows_fail_identifiability_and_stay_data_gap(rule_id):
    """空壳/未命名的检查行不得通过非目标触发可识别校验，防误判 not_applicable。"""
    rows = _non_target_exam_rows()
    rows[ORDER] = [{"order_id": "X1", "order_name": "-", "order_status": "执行"}]
    rows["exam_master"] = [{"exam_id": "EX-X1", "order_id": "X1", "performed_dept": ""}]
    rows["exam_item_report"] = [{"document_id": "R-X1", "exam_id": "EX-X1", "description": "", "impression": ""}]

    def read(**params):
        k = params["source_key"]
        docs = rows.get(k, [])
        scope = _unknown_scope(status="available" if docs else "empty_unconfirmed", row_count=len(docs))
        return SnapshotSourceRows.create(
            source_key=k, rows=tuple(docs), truncated=False, limit_rows=200, material_scope=scope,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=(rule_id,), institute_id="I", patient_id="P", visit_id="V",
        source_schema="cdm", created_at="2026-06-05T12:00:00+08:00", row_reader=read,
    )
    assert not trigger_rows_identifiable(rule_id, session.materials, session.snapshot.observations)


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_id", ["LX0609-06-01-04", "LX0609-06-01-05"])
async def test_b1_ct_order_with_only_ultrasound_reports_stays_target_report_missing(rule_id):
    """S11 负对照：存在有效 CT 医嘱但只有彩超报告时，06-01-04/05 必须保持 target_report_missing 且不触发发布合同错误
    （U1 口径下 06-01-02 已独立锚定 prescribed_datetime，不再依赖 CT 报告/exam_master）。"""
    rows = _non_target_exam_rows()
    rows[ORDER].append({
        "order_id": "CT-MISS-1",
        "order_name": "胸部螺旋CT平扫",
        "order_status": "执行",
        "prescribed_datetime": at(12, 2),
        "carried_datetime": at(13, 2),
    })
    with material_review():
        result = (await exercise((rule_id,), rows, protocol=True))[rule_id]
    assert (result["status"], result["reason_code"]) == ("data_gap", "target_report_missing")


@pytest.mark.asyncio
async def test_b4_06_01_02_admission_window_exempt_is_affirmative_not_applicable():
    """唯一 CT 报告在入院 24 小时内豁免（含另 1 条已取消医嘱），返回 not_applicable/eligibility_not_met。"""
    rows = imaging_rows()
    rows["inpat_registration"] = [{"admission_datetime": at(1, 1)}]
    rows[ORDER][0].update(prescribed_datetime=at(3, 1), carried_datetime=at(4, 1))
    rows["exam_master"][0].update(exam_time=at(4, 1), report_time=at(5, 1))
    rows["exam_item_report"][0].update(report_time=at(5, 1))
    rows[ORDER].append({
        "order_id": "O-CANCEL",
        "order_name": "颅脑螺旋CT平扫",
        "order_status": "已取消",
        "prescribed_datetime": at(10, 4),
    })
    with material_review():
        result = (await exercise(("LX0609-06-01-02",), rows, protocol=True))["LX0609-06-01-02"]
    assert (result["status"], result["reason_code"]) == ("not_applicable", "eligibility_not_met")
    receipt = result.get("applicability_receipt")
    assert receipt is not None and receipt.get("affirmative_applicability") is True


@pytest.mark.asyncio
async def test_b4_06_01_02_mixed_exempt_report_and_unmatched_ct_order_stays_data_gap():
    """安全锁：已有入院 24h 内豁免 CT 报告，但同时有另 1 条缺报告的有效 CT 医嘱时，绝不放行 not_applicable。"""
    rows = imaging_rows()
    rows["inpat_registration"] = [{"admission_datetime": at(1, 1)}]
    rows[ORDER][0].update(prescribed_datetime=at(3, 1), carried_datetime=at(4, 1))
    rows["exam_master"][0].update(exam_time=at(4, 1), report_time=at(5, 1))
    rows["exam_item_report"][0].update(report_time=at(5, 1))
    rows[ORDER].append({
        "order_id": "O-UNMATCHED",
        "order_name": "颅脑螺旋CT平扫",
        "order_status": "新开",
        "prescribed_datetime": at(10, 4),
    })
    assert _has_unmatched_effective_exam_orders(rows) is True
    with material_review():
        result = (await exercise(("LX0609-06-01-02",), rows, protocol=True))["LX0609-06-01-02"]
    assert result["status"] == "data_gap"


@pytest.mark.parametrize("outcome_reason,expected_reason", [
    ("exam_lab_text_fact_absent", "trigger_absent_complete"),
    ("evaluation_window_not_mature", "evaluation_window_not_mature"),
])
def test_b4_06_01_05_affirmative_not_applicable_survives_unknown_scope_and_passes_receipt(
    outcome_reason, expected_reason,
):
    """基于已观察正式 CT 报告且无未配对 CT 医嘱的 06-01-05 正向不适用，可通过来源护栏与回执校验。"""
    rows = imaging_rows()
    rows["inpat_registration"] = [{"admission_datetime": at(0, 1)}]
    assert _has_unmatched_effective_exam_orders(rows) is False

    def read(**params):
        k = params["source_key"]
        docs = rows.get(k, [])
        scope = _unknown_scope(status="available" if docs else "empty_unconfirmed", row_count=len(docs))
        return SnapshotSourceRows.create(
            source_key=k, rows=tuple(docs), truncated=False, limit_rows=200, material_scope=scope,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-06-01-05",), institute_id="I", patient_id="P", visit_id="V",
        source_schema="cdm", created_at="2026-06-05T12:00:00+08:00", row_reader=read,
    )
    report_ref = session.materials.document_rows("exam_item_report", snapshot=session.snapshot)[0][0]
    decision = build_exam_lab_rule_decision(
        outcome=ExamLabOutcome(
            "LX0609-06-01-05", "not_applicable", outcome_reason, (report_ref,),
            affirmative_applicability=True,
        ),
        snapshot=session.snapshot,
        allowed_source_keys={"exam_item_report", "exam_master", ORDER, "daily_course_record"},
        evaluator_version="exam-lab-typed-v1",
    )
    with material_review():
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=(decision,),
            expected_rule_ids=("LX0609-06-01-05",),
            snapshot=session.snapshot,
            evidence_materials=session.materials,
        )[0]
        published = finalize_luxian_0609_reduced_customer_result(
            decision=reduced,
            raw_customer_display_facts=None,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
        )
    assert (published["status"], published["reason_code"]) == ("not_applicable", expected_reason)
    receipt = published.get("applicability_receipt")
    assert receipt is not None and receipt.get("affirmative_applicability") is True


def _ct_event(
    key: str,
    order_id: str,
    order_name: str,
    *,
    report_time: str | None = None,
    prescribed_datetime: str | None = None,
    formal: bool = True,
) -> HandbookEvent:
    order_row = {"order_id": order_id, "order_name": order_name}
    if prescribed_datetime:
        order_row["prescribed_datetime"] = prescribed_datetime
    rows = ((f"m:{key}", {"exam_id": key}),) if formal else ()
    reports = ((f"r:{key}", {"report_time": report_time}),) if (formal and report_time) else ()
    return HandbookEvent(
        "exam", key, order_name, rows, ((f"o:{order_id}", order_row),), reports,
        formal, formal, False, formal,
    )


def test_b2_repeated_ct_uses_report_time_and_matches_emr_date_result_without_exam_time():
    """多次同部位复查缺少 exam_time 时回退 report_time，确定性核对日期与检查表述。"""
    e1 = _ct_event("E1", "O1", "胸部螺旋CT平扫(含膈上肋骨)", report_time="2026-09-01 10:00:00")
    e2 = _ct_event("E2", "O2", "胸部螺旋CT平扫(含膈上肋骨)", report_time="2026-09-05 14:30:00")
    c1 = CourseClause("C1", "d1", "辅助检查：2026-09-01 胸部螺旋CT平扫(含膈上肋骨) 双肺下叶少许渗出。",
                      1, "daily_course_record", "2026-09-01 16:00:00", "record_content", 0, 38)
    c2 = CourseClause("C2", "d2", "2026-09-05 胸部螺旋CT平扫(含膈上肋骨) 双肺渗出较前吸收。",
                      2, "daily_course_record", "2026-09-06 09:00:00", "record_content", 0, 32)
    review = CtReviewInput((e1, e2), (1, 2), (c1, c2), {}, True)
    payload = {
        "schema_version": CT_SCHEMA_VERSION,
        "events": [
            {"event_position": 1, "order_position": 1, "record_state": "consistent_description", "clause_ids": ["C1"]},
            {"event_position": 2, "order_position": 1, "record_state": "consistent_description", "clause_ids": ["C2"]},
        ],
        "unmatched_current_clause_ids": [],
    }
    res = evaluate_ct_review(review, payload)
    assert res.status == "compliant"
    assert [o["issue_kind"] for o in res.display_facts["order_results"]] == [
        "order_course_consistent", "order_course_consistent",
    ]


def test_b2_unconfirmed_order_on_different_day_does_not_poison_formal_report_but_same_day_does():
    """异日未确认医嘱不毒杀正式报告；同日未确认医嘱仍触发歧义保护。"""
    e1 = _ct_event("E1", "O1", "胸部螺旋CT平扫", report_time="2026-09-01 10:00:00")
    e_diff = _ct_event("order:O2", "O2", "胸部螺旋CT平扫", prescribed_datetime="2026-09-10 08:00:00", formal=False)
    e_same = _ct_event("order:O3", "O3", "胸部螺旋CT平扫", prescribed_datetime="2026-09-01 08:00:00", formal=False)
    c1 = CourseClause("C1", "d1", "2026-09-01 胸部螺旋CT平扫 双肺少许渗出。",
                      1, "daily_course_record", "2026-09-02 09:00:00", "record_content", 0, 24)
    payload = {
        "schema_version": CT_SCHEMA_VERSION,
        "events": [
            {"event_position": 1, "order_position": 1, "record_state": "consistent_description", "clause_ids": ["C1"]},
        ],
        "unmatched_current_clause_ids": [],
    }
    diff_review = CtReviewInput((e1, e_diff), (1,), (c1,), {}, True)
    diff_res = evaluate_ct_review(diff_review, payload)
    assert diff_res.display_facts["order_results"][0]["issue_kind"] == "order_course_consistent"

    same_review = CtReviewInput((e1, e_same), (1,), (c1,), {}, True)
    same_res = evaluate_ct_review(same_review, payload)
    assert same_res.display_facts["order_results"][0]["issue_kind"] == "association_unresolved"


def test_b2_same_day_course_fallback_requires_gap_greater_than_one_day():
    """无显式日期的当日病程仅在前后 1 天内无其他同类复查时放行；相邻两天复查仍拦截。"""
    e1 = _ct_event("E1", "O1", "颅脑螺旋CT平扫", report_time="2026-09-01 10:00:00")
    e_far = _ct_event("E2", "O2", "颅脑螺旋CT平扫", report_time="2026-09-06 10:00:00")
    e_near = _ct_event("E3", "O3", "颅脑螺旋CT平扫", report_time="2026-09-02 10:00:00")
    c_undated = CourseClause("C1", "d1", "复查头颅CT示未见新发出血。",
                             1, "daily_course_record", "2026-09-01 15:00:00", "record_content", 0, 14)
    c_far = CourseClause("C2", "d2", "2026-09-06 颅脑螺旋CT平扫 未见异常。",
                         2, "daily_course_record", "2026-09-06 15:00:00", "record_content", 0, 21)
    payload = {
        "schema_version": CT_SCHEMA_VERSION,
        "events": [
            {"event_position": 1, "order_position": 1, "record_state": "consistent_description", "clause_ids": ["C1"]},
            {"event_position": 2, "order_position": 1, "record_state": "consistent_description", "clause_ids": ["C2"]},
        ],
        "unmatched_current_clause_ids": [],
    }
    far_res = evaluate_ct_review(CtReviewInput((e1, e_far), (1, 2), (c_undated, c_far), {}, True), payload)
    assert far_res.status == "compliant"

    c_near = CourseClause("C2", "d2", "2026-09-02 颅脑螺旋CT平扫 未见异常。",
                          2, "daily_course_record", "2026-09-02 15:00:00", "record_content", 0, 21)
    near_res = evaluate_ct_review(CtReviewInput((e1, e_near), (1, 2), (c_undated, c_near), {}, True), payload)
    assert near_res.display_facts["order_results"][0]["issue_kind"] == "association_unresolved"


def test_b2_llm_site_semantics_not_blocked_by_literal_regex_and_hard_boundaries_hold():
    """语义交给 LLM、程序只守硬边界：临床部位等价表述不再被字面正则误拦，跨模态/无模态仍由程序拦截。"""
    from app.services.luxian_0609.ct_order_course_consistency import build_ct_fact_prompt

    cases = [
        ("盆腔螺旋CT平扫", "2026-09-01 下腹部螺旋CT平扫(含双肾、盆腔) 未见异常。", "compliant"),
        ("颅内动脉CT造影成像", "2026-09-01 头颈部CTA示双侧颈动脉轻度狭窄。", "compliant"),
        ("上腹部螺旋CT平扫", "2026-09-01 腹部CT示肝囊肿。", "compliant"),
        ("颅内动脉CT造影成像", "2026-09-01 头颈部MRA未见明显异常。", "data_gap"),
        ("胸部螺旋CT平扫", "2026-09-01 胸部彩超未见胸腔积液。", "data_gap"),
        ("胸部螺旋CT平扫", "2026-09-01 患者咳嗽较前缓解。", "data_gap"),
    ]
    for order_name, text, expected in cases:
        ev = _ct_event("E1", "O1", order_name, report_time="2026-09-01 10:00:00")
        cl = CourseClause("C1", "d1", text, 1, "daily_course_record", "2026-09-01 15:00:00", "record_content", 0, len(text))
        review = CtReviewInput((ev,), (1,), (cl,), {}, True)
        res = evaluate_ct_review(
            review,
            {"schema_version": CT_SCHEMA_VERSION, "events": [
                {"event_position": 1, "order_position": 1, "record_state": "consistent_description", "clause_ids": ["C1"]},
            ], "unmatched_current_clause_ids": []},
        )
        assert res.status == expected, (order_name, text, res.status)
    prompt = build_ct_fact_prompt(CtReviewInput(
        (_ct_event("E1", "O1", "胸部螺旋CT平扫", report_time="2026-09-01 10:00:00"),),
        (1,),
        (CourseClause("C1", "d1", "胸部CT未见异常。", 1, "daily_course_record", "2026-09-01 15:00:00", "record_content", 0, 8),),
        {},
        True,
    ))
    assert "报告审核" in prompt and "不同部位" in prompt

    e_pelvis = _ct_event("E1", "O1", "盆腔螺旋CT平扫", report_time="2026-09-01 10:00:00")
    c_paren = CourseClause("C1", "d1", "2026-09-01 下腹部螺旋CT平扫(含双肾、盆腔) 未见异常。",
                           1, "daily_course_record", "2026-09-01 15:00:00", "record_content", 0, 29)
    with material_review():
        absent_res = evaluate_ct_review(
            CtReviewInput((e_pelvis,), (1,), (c_paren,), {}, True),
            {"schema_version": CT_SCHEMA_VERSION, "events": [
                {"event_position": 1, "order_position": 1, "record_state": "absent", "clause_ids": []},
            ], "unmatched_current_clause_ids": []},
        )
    # #01 B（MEDQC-611 确认口径）：complete=True 且确认无相应病程记录时，06-01-01 判 not_applicable（eligibility_not_met）交 06-01-04 评价。
    assert (absent_res.status, absent_res.reason_code) == ("not_applicable", "eligibility_not_met")
    assert absent_res.display_facts["event_results"][0]["issue_kind"] == "course_record_missing"
