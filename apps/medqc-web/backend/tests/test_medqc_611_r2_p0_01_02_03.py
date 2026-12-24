"""MEDQC-611-BUSINESS-FIX-01-R2 Track A（P0-01 / P0-02 / P0-03）永久回归测试套件。

严格全离线、全合成数据、零真实 LLM 调用、零真实患者信息，完整覆盖：
- P0-01（12类）：LX0609-06-01-04 专项核验权威防线与未完成 UNVERIFIED_STATE 保护
- P0-02（12类）：06-01-04/05 & 06-03-03/04 方案 B 24h 提交时间对称判定与修订覆盖护栏
- P0-03（11类 + 同源调用点）：LX0609-05-01-03 与 window_course_records_minimally_sufficient /
  automatic_material_scope.py 覆盖充分性保护
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
from typing import Any, Mapping, Sequence

import pytest

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as material
from app.services.luxian_0609 import exam_result_record_check as check
from app.services.luxian_0609 import native_exam_lab_execution as exam_lab
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.exam_lab_course_time import (
    assess_fact_responses,
    has_submit_revision_risk,
    scan_unplaced_time_state,
)
from app.services.luxian_0609.exam_lab_fact_extraction import (
    ExamLabEventFact,
    build_exam_lab_text_projection,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.material_review import (
    material_review,
    positive_evidence_sufficient,
    single_document_deficiency_evaluable,
    window_course_records_minimally_sufficient,
)


class _StubLlmClient:
    def __init__(self, responses: Sequence[Any]) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        if not self._responses:
            raise AssertionError(f"unexpected extra LLM call #{self.calls}")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 60, "completion_tokens": 25, "total_tokens": 85},
            "_api_time": 0.01,
        }


def _verified_scope(status: str, count: int) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": "complete",
        "can_judge_clinical_absence": True,
        "row_count": count,
        "publication": "verified",
    }


def _unproven_scope(status: str, count: int, **extra: Any) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": count,
        "publication": "receipt_unverified",
        **extra,
    }


@contextmanager
def _cdm_auto_context(
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    scopes: Mapping[str, Mapping[str, Any]],
    *,
    publication_status: str = "metadata_available",
):
    state = {
        "protocol": material.PROTOCOL,
        "identity": ["INST_R2", "PAT_R2", "VIS_R2"],
        "binding": "cdm-auto-v1:r2-test",
        "schema": "cdm",
        "tables": {k: list(v) for k, v in rows_by_source.items()},
        "automatic_material": {
            "protocol": auto_scope.PROTOCOL,
            "sources": dict(scopes),
            "publication": {"status": publication_status, "rows": {}},
        },
    }
    with material.activate(state), material_review():
        yield


def _session(
    rule_ids: tuple[str, ...],
    rows_by_source: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    scopes: Mapping[str, Mapping[str, Any]] | None = None,
    evaluation_as_of_date: str | None = "2026-09-30",
    evaluation_horizon_snapshot: Mapping[str, Any] | None = None,
):
    scope_map = scopes or {}

    def _read(*, source_key: str, **_kw: Any) -> SnapshotSourceRows:
        rows = tuple(rows_by_source.get(source_key, ()))
        base = source_key.split(".")[0]
        scope = scope_map.get(source_key, scope_map.get(base))
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows,
            truncated=False,
            limit_rows=200,
            material_scope=scope,
        )

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id="INST_R2",
        patient_id="PAT_R2",
        visit_id="VIS_R2",
        source_schema="cdm",
        created_at="2026-09-30T12:00:00+08:00",
        evaluation_as_of_date=evaluation_as_of_date,
        evaluation_horizon_snapshot=evaluation_horizon_snapshot,
        row_reader=_read,
    )
    return session.snapshot, session.materials


# =============================================================================
# 一、P0-01（12类）：LX0609-06-01-04 专项核验防线与未完成 UNVERIFIED_STATE 保护
# =============================================================================


def _p01_rows(
    courses: Sequence[Mapping[str, Any]],
    *,
    exams: Sequence[Mapping[str, Any]] | None = None,
    reports: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, tuple[Mapping[str, Any], ...]]:
    default_exams = (
        {
            "exam_id": "EX-CHEST-1",
            "exam_name": "胸部CT平扫",
            "exam_type": "CT",
            "report_time": "2026-08-10 10:00:00",
            "exam_conclusion": "右肺下叶见8mm实性结节影，边界尚清。",
        },
    )
    rows: dict[str, tuple[Mapping[str, Any], ...]] = {
        "exam_master": tuple(exams if exams is not None else default_exams),
        "daily_course_record": tuple(courses),
        "evaluation_context.horizon": (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-08-20",
                "horizon_datetime": "2026-08-20 12:00:00",
            },
        ),
    }
    if reports is not None:
        rows["exam_item_report"] = tuple(reports)
    return rows


def _p01_doc(
    ref: str,
    kind: str,
    quote: str = "",
    span: str = "",
    *,
    event_position: int = 1,
) -> dict[str, Any]:
    return {
        "event_position": event_position,
        "course_doc_ref": ref,
        "quote_type": kind,
        "quote": quote,
        "report_span": span,
    }


def _p01_answer(*docs: Mapping[str, Any]) -> dict[str, Any]:
    return {"schema_version": check.SCHEMA_VERSION, "docs": list(docs)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "course_text", "specialty_kind", "quote", "span", "expect_conflict"),
    [
        (
            "chest_ct_vs_other_brain_mri",
            "另一次头颅MRI提示左侧额叶腔隙性梗死灶。",
            "other_exam",
            "",
            "",
            False,
        ),
        (
            "current_ct_vs_other_date_same_site_ct",
            "既往2026-01-05外院胸部CT示双肺纤维条索影，无结节。",
            "other_exam",
            "",
            "",
            False,
        ),
        (
            "mention_only_reported",
            "患者今日胸部CT检查已回报，继续观察。",
            "mention_only",
            "",
            "",
            False,
        ),
        (
            "mention_only_see_report",
            "胸部CT结果详见报告，嘱密切随访。",
            "mention_only",
            "",
            "",
            False,
        ),
        (
            "laterality_conflict",
            "本次胸部CT提示左肺下叶见8mm实性结节影。",
            "result_conflicting",
            "本次胸部CT提示左肺下叶见8mm实性结节影。",
            "右肺下叶见8mm实性结节影",
            True,
        ),
        (
            "site_conflict",
            "本次胸部CT提示右肺上叶见8mm实性结节影。",
            "result_conflicting",
            "本次胸部CT提示右肺上叶见8mm实性结节影。",
            "右肺下叶见8mm实性结节影",
            True,
        ),
        (
            "polarity_conflict",
            "本次胸部CT未见右肺下叶结节影，肺部正常。",
            "result_conflicting",
            "本次胸部CT未见右肺下叶结节影",
            "右肺下叶见8mm实性结节影",
            True,
        ),
        (
            "main_false_present_specialty_none",
            "患者生命体征平稳，夜间睡眠可，今日复查血常规。",
            "none",
            "",
            "",
            False,
        ),
    ],
)
async def test_p01_main_present_cannot_override_specialty_negative_or_conflict(
    scenario: str,
    course_text: str,
    specialty_kind: str,
    quote: str,
    span: str,
    expect_conflict: bool,
):
    """P0-01 必测反例 1/2/3/4/6/7/8/9：主模型错误 present 绝不能覆盖专项明确反证。"""
    rows = _p01_rows(
        [
            {
                "document_id": f"DOC-{scenario}",
                "record_time": "2026-08-10 14:00:00",
                "record_content": course_text,
            }
        ]
    )
    proj = build_exam_lab_text_projection(rows_by_source=rows)
    [doc_ref] = list(proj.course_times)
    outcome = await check.check_exam_result_record(
        proj,
        _StubLlmClient([_p01_answer(_p01_doc(doc_ref, specialty_kind, quote, span))]),
    )
    assert outcome.state == "ready"
    assert outcome.recorded_refs == {1: ()}
    if expect_conflict:
        assert outcome.conflict_refs == {1: (doc_ref,)}
    else:
        assert not outcome.conflict_refs

    main_wrong_fact = ExamLabEventFact(
        check.RULE_ID,
        "applicable",
        "present",
        "not_relevant",
        (doc_ref,),
        ("E01-01", doc_ref),
        1,
    )
    [applied] = check.apply_result_record((main_wrong_fact,), outcome)
    assert applied.semantic_state == "absent"
    assert applied.course_doc_refs == ()

    verdict = exam_lab._text_fact_outcome(
        rule_id=check.RULE_ID, facts=(applied,), projection=proj
    )
    assert verdict.status == "non_compliant"

    if expect_conflict:
        display = exam_lab._display_facts_for_text_outcome(
            rule_id=check.RULE_ID, facts=(applied,), projection=proj, outcome=verdict
        )
        enriched = exam_lab._with_result_conflicts(
            display, conflicts=outcome.conflict_refs, projection=proj
        )
        assert enriched is not None
        assert enriched["result_conflict_record_times"] == ["2026-08-10 14:00:00"]


@pytest.mark.asyncio
async def test_p01_true_medical_summary_and_synonym_body_site_remain_compliant():
    """P0-01 必测反例 5：真正医学概括与部位同义表达由 LLM 判断仍判 compliant，不恢复字面/长度硬限。"""
    # 5a) 医学概括（未逐字照抄报告）
    rows_summary = _p01_rows(
        [
            {
                "document_id": "DOC-SUM",
                "record_time": "2026-08-10 15:00:00",
                "record_content": "胸部CT提示右肺下叶结节占位，拟随访。",
            }
        ]
    )
    proj_sum = build_exam_lab_text_projection(rows_by_source=rows_summary)
    [ref_sum] = list(proj_sum.course_times)
    out_sum = await check.check_exam_result_record(
        proj_sum,
        _StubLlmClient(
            [
                _p01_answer(
                    _p01_doc(
                        ref_sum,
                        "result_recorded",
                        "胸部CT提示右肺下叶结节占位",
                        "右肺下叶见8mm实性结节影",
                    )
                )
            ]
        ),
    )
    assert out_sum.state == "ready" and out_sum.recorded_refs == {1: (ref_sum,)}
    fact_sum = ExamLabEventFact(
        check.RULE_ID, "applicable", "absent", "not_relevant", (), ("E01-01",), 1
    )
    [applied_sum] = check.apply_result_record((fact_sum,), out_sum)
    assert applied_sum.semantic_state == "present" and applied_sum.course_doc_refs == (ref_sum,)
    assert (
        exam_lab._text_fact_outcome(
            rule_id=check.RULE_ID, facts=(applied_sum,), projection=proj_sum
        ).status
        == "compliant"
    )

    # 5b) 部位同义表达（报告“颅脑CT” vs 病程“头颅CT”）
    rows_syn = _p01_rows(
        [
            {
                "document_id": "DOC-BRAIN",
                "record_time": "2026-08-10 15:00:00",
                "record_content": "头颅CT示右侧基底节脑梗死。",
            }
        ],
        exams=(
            {
                "exam_id": "EX-BRAIN-1",
                "exam_name": "颅脑CT平扫",
                "exam_type": "CT",
                "report_time": "2026-08-10 10:00:00",
                "exam_conclusion": "右侧基底节区低密度梗死灶。",
            },
        ),
    )
    proj_syn = build_exam_lab_text_projection(rows_by_source=rows_syn)
    [ref_syn] = list(proj_syn.course_times)
    out_syn = await check.check_exam_result_record(
        proj_syn,
        _StubLlmClient(
            [
                _p01_answer(
                    _p01_doc(
                        ref_syn,
                        "result_recorded",
                        "头颅CT示右侧基底节脑梗死",
                        "右侧基底节区低密度梗死灶",
                    )
                )
            ]
        ),
    )
    assert out_syn.state == "ready" and out_syn.recorded_refs == {1: (ref_syn,)}
    [applied_syn] = check.apply_result_record((fact_sum,), out_syn)
    assert (
        exam_lab._text_fact_outcome(
            rule_id=check.RULE_ID, facts=(applied_syn,), projection=proj_syn
        ).status
        == "compliant"
    )


@pytest.mark.asyncio
async def test_p01_specialty_incomplete_or_failed_never_passes_main_present_as_compliant():
    """P0-01 必测反例 10：专项未完成/失败时绝不放行主模型 present 为 compliant，按场景区分 data_gap / technical_error。"""
    rows = _p01_rows(
        [
            {
                "document_id": "DOC-INC",
                "record_time": "2026-08-10 14:00:00",
                "record_content": "胸部CT已回报，详见报告。",
            }
        ]
    )
    proj = build_exam_lab_text_projection(rows_by_source=rows)
    [doc_ref] = list(proj.course_times)
    main_fact = ExamLabEventFact(
        check.RULE_ID,
        "applicable",
        "present",
        "not_relevant",
        (doc_ref,),
        ("E01-01", doc_ref),
        1,
    )

    # 10a) 专项整体失败 -> UNVERIFIED_STATE -> data_gap
    [failed_fact] = check.apply_result_record(
        (main_fact,), check.ResultRecordOutcome("failed", {})
    )
    assert failed_fact.semantic_state == check.UNVERIFIED_STATE
    verdict_fail = exam_lab._text_fact_outcome(
        rule_id=check.RULE_ID, facts=(failed_fact,), projection=proj
    )
    assert verdict_fail.status == "data_gap"
    assert verdict_fail.reason_code == "association_failed"

    # 10b) 单事件未核完且无窗内已核实正向证据 -> UNVERIFIED_STATE -> data_gap
    [inc_fact] = check.apply_result_record(
        (main_fact,),
        check.ResultRecordOutcome(
            "ready", {}, incomplete_event_positions=frozenset({1})
        ),
    )
    assert inc_fact.semantic_state == check.UNVERIFIED_STATE
    assert (
        exam_lab._text_fact_outcome(
            rule_id=check.RULE_ID, facts=(inc_fact,), projection=proj
        ).status
        == "data_gap"
    )

    # 10c) 单事件未核完，但已独立核实存在窗内有效正向证据 -> 仅采用已核实正向证据判 compliant
    [partial_ok] = check.apply_result_record(
        (main_fact,),
        check.ResultRecordOutcome(
            "ready", {1: (doc_ref,)}, incomplete_event_positions=frozenset({1})
        ),
        partial_in_window_positions=frozenset({1}),
    )
    assert partial_ok.semantic_state == "present" and partial_ok.course_doc_refs == (doc_ref,)

    # 10d) 专项预算/技术失败 -> technical_error（绝不判 compliant）
    snap, mat = _session((check.RULE_ID,), rows)

    async def _budget_fail_specialty(*_args: Any, **_kwargs: Any):
        return check.ResultRecordOutcome(
            "budget_failed",
            {},
            incomplete_event_positions=frozenset({1}),
            budget_failure_reason="llm_context_budget_exhausted",
        )

    main_client = _StubLlmClient(
        [
            {
                "schema_version": "lx0609-exam-lab-text-facts-v3",
                "facts": [
                    {
                        "rule_id": check.RULE_ID,
                        "applicability": "applicable",
                        "semantic_state": "present",
                        "positive_state": "not_relevant",
                        "course_doc_positions": [1],
                    }
                ],
            }
        ]
    )
    orig_check = exam_lab.check_exam_result_record
    exam_lab.check_exam_result_record = _budget_fail_specialty  # type: ignore[assignment]
    try:
        exec_res = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=(check.RULE_ID,),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=main_client,
            evidence_snapshot=snap,
            evidence_materials=mat,
            decision_rule_ids=(check.RULE_ID,),
        )
    finally:
        exam_lab.check_exam_result_record = orig_check  # type: ignore[assignment]
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_res.decisions,
        expected_rule_ids=(check.RULE_ID,),
        snapshot=snap,
        evidence_materials=mat,
    )[0]
    assert reduced.final_state.value == "technical_error"


@pytest.mark.asyncio
async def test_p01_multi_course_keeps_valid_positive_and_preserves_conflict_ref():
    """P0-01 必测反例 11：多份病程中存在另一份有效正确结果 -> 保留正向证据判 compliant，同时不丢矛盾提示。"""
    rows = _p01_rows(
        [
            {
                "document_id": "DOC-CONFLICT",
                "record_time": "2026-08-10 12:00:00",
                "record_content": "本次胸部CT未见右肺下叶结节影。",
            },
            {
                "document_id": "DOC-GOOD",
                "record_time": "2026-08-10 16:00:00",
                "record_content": "上级查房核对胸部CT提示右肺下叶8mm实性结节影，建议定期复查。",
            },
        ]
    )
    proj = build_exam_lab_text_projection(rows_by_source=rows)
    ref_bad, ref_good = sorted(proj.course_times)
    outcome = await check.check_exam_result_record(
        proj,
        _StubLlmClient(
            [
                _p01_answer(
                    _p01_doc(
                        ref_bad,
                        "result_conflicting",
                        "本次胸部CT未见右肺下叶结节影",
                        "右肺下叶见8mm实性结节影",
                    ),
                    _p01_doc(
                        ref_good,
                        "result_recorded",
                        "上级查房核对胸部CT提示右肺下叶8mm实性结节影",
                        "右肺下叶见8mm实性结节影",
                    ),
                )
            ]
        ),
    )
    assert outcome.state == "ready"
    assert outcome.recorded_refs == {1: (ref_good,)}
    assert outcome.conflict_refs == {1: (ref_bad,)}
    main_fact = ExamLabEventFact(
        check.RULE_ID, "applicable", "present", "not_relevant", (ref_bad,), ("E01-01", ref_bad), 1
    )
    [applied] = check.apply_result_record((main_fact,), outcome)
    assert applied.semantic_state == "present" and applied.course_doc_refs == (ref_good,)
    verdict = exam_lab._text_fact_outcome(
        rule_id=check.RULE_ID, facts=(applied,), projection=proj
    )
    assert verdict.status == "compliant"


@pytest.mark.asyncio
async def test_p01_same_exam_multiple_results_and_revised_report_version():
    """P0-01 必测反例 12：同一次检查多份结果/修订版本按同事件归并，正向一致判 compliant，与修订结论矛盾判 non_compliant。"""
    exams = (
        {
            "exam_id": "EX-REV-1",
            "exam_name": "胸部CT增强",
            "exam_type": "CT",
            "report_time": "2026-08-10 10:00:00",
        },
    )
    reports = (
        {
            "exam_id": "EX-REV-1",
            "exam_name": "胸部CT增强",
            "exam_type": "CT",
            "report_time": "2026-08-10 10:00:00",
            "report_status": "已审核",
            "description": "右肺下叶见8mm实性结节影。",
        },
        {
            "exam_id": "EX-REV-1",
            "exam_name": "胸部CT增强",
            "exam_type": "CT",
            "report_time": "2026-08-10 10:00:00",
            "report_status": "已修订审核",
            "impression": "右肺下叶结节伴纵隔淋巴结肿大，考虑恶性可能。",
        },
    )
    # 12a) 病程如实记录修订结论 -> compliant
    rows_ok = _p01_rows(
        [
            {
                "document_id": "DOC-REV-OK",
                "record_time": "2026-08-10 14:00:00",
                "record_content": "复核胸部CT增强修订报告提示右肺下叶结节伴纵隔淋巴结肿大，考虑恶性可能。",
            }
        ],
        exams=exams,
        reports=reports,
    )
    proj_ok = build_exam_lab_text_projection(rows_by_source=rows_ok)
    assert len(proj_ok.imaging_events) == 1
    [ref_ok] = list(proj_ok.course_times)
    out_ok = await check.check_exam_result_record(
        proj_ok,
        _StubLlmClient(
            [
                _p01_answer(
                    _p01_doc(
                        ref_ok,
                        "result_recorded",
                        "复核胸部CT增强修订报告提示右肺下叶结节伴纵隔淋巴结肿大",
                        "右肺下叶结节伴纵隔淋巴结肿大",
                    )
                )
            ]
        ),
    )
    assert out_ok.recorded_refs == {1: (ref_ok,)}
    fact_init = ExamLabEventFact(
        check.RULE_ID, "applicable", "present", "not_relevant", (ref_ok,), ("E01-01", ref_ok), 1
    )
    [applied_ok] = check.apply_result_record((fact_init,), out_ok)
    assert (
        exam_lab._text_fact_outcome(
            rule_id=check.RULE_ID, facts=(applied_ok,), projection=proj_ok
        ).status
        == "compliant"
    )

    # 12b) 病程与修订结论实质矛盾 -> non_compliant + conflict_refs
    rows_bad = _p01_rows(
        [
            {
                "document_id": "DOC-REV-BAD",
                "record_time": "2026-08-10 14:00:00",
                "record_content": "本次胸部CT增强未见纵隔淋巴结肿大，考虑良性。",
            }
        ],
        exams=exams,
        reports=reports,
    )
    proj_bad = build_exam_lab_text_projection(rows_by_source=rows_bad)
    [ref_bad] = list(proj_bad.course_times)
    out_bad = await check.check_exam_result_record(
        proj_bad,
        _StubLlmClient(
            [
                _p01_answer(
                    _p01_doc(
                        ref_bad,
                        "result_conflicting",
                        "本次胸部CT增强未见纵隔淋巴结肿大",
                        "右肺下叶结节伴纵隔淋巴结肿大",
                    )
                )
            ]
        ),
    )
    assert out_bad.recorded_refs == {1: ()} and out_bad.conflict_refs == {1: (ref_bad,)}
    [applied_bad] = check.apply_result_record((fact_init,), out_bad)
    assert (
        exam_lab._text_fact_outcome(
            rule_id=check.RULE_ID, facts=(applied_bad,), projection=proj_bad
        ).status
        == "non_compliant"
    )


# =============================================================================
# 二、P0-02（12类）：06-01-04/05 & 06-03-03/04 方案 B 对称 24h 提交时间判定
# =============================================================================

P02_REPORT = datetime(2026, 8, 10, 10, 0, 0)
P02_EXAM_RESULT = "右肺下叶见8mm实性结节影，边界毛糙，考虑占位性病变。"
P02_EXAM_COURSE = "2026-08-10 胸部CT平扫提示右肺下叶见8mm实性结节影，边界毛糙，考虑占位性病变，拟行纤支镜及胸外科会诊。"
P02_CULTURE_RESULT = "血培养阳性，检出肺炎克雷伯菌，对美罗培南敏感。"
P02_CULTURE_COURSE = "血培养阳性，检出肺炎克雷伯菌，对美罗培南敏感，予调整抗感染方案为美罗培南静滴。"


def _p02_projection(
    rule_id: str,
    courses: Sequence[Mapping[str, Any]],
    *,
    report_time: datetime = P02_REPORT,
    horizon_dt: str = "2026-08-20 12:00:00",
    horizon_basis: str = "discharge_date",
    discharge_records: Sequence[Mapping[str, Any]] = (),
    extra_events: Sequence[Mapping[str, Any]] = (),
):
    is_exam = rule_id in {"LX0609-06-01-04", "LX0609-06-01-05"}
    rows: dict[str, tuple[Mapping[str, Any], ...]] = {
        "daily_course_record": tuple(courses),
        "evaluation_context.horizon": (
            {
                "basis": horizon_basis,
                "horizon_date": horizon_dt[:10],
                "horizon_datetime": horizon_dt,
            },
        ),
    }
    if discharge_records:
        rows["discharge_record"] = tuple(discharge_records)
    if is_exam:
        base_exam = {
            "exam_id": "EX-P02-1",
            "exam_name": "胸部CT平扫",
            "exam_type": "CT",
            "report_time": report_time.strftime("%Y-%m-%d %H:%M:%S"),
            "impression": P02_EXAM_RESULT,
        }
        rows["exam_master"] = (base_exam, *extra_events)
        rows["exam_item_report"] = (base_exam, *extra_events)
    else:
        base_lab = {
            "test_id": "LAB-P02-1",
            "labtest_subject": "血培养",
            "specimen": "血",
            "item_name": "血培养及药敏",
            "report_datetime": report_time.strftime("%Y-%m-%d %H:%M:%S"),
            "report_time": report_time.strftime("%Y-%m-%d %H:%M:%S"),
            "result": P02_CULTURE_RESULT,
        }
        rows["labtest_master"] = (base_lab, *extra_events)
        rows["labtest_item_report"] = (base_lab, *extra_events)
    return build_exam_lab_text_projection(rows_by_source=rows)


def _p02_fact(
    rule_id: str,
    refs: tuple[str, ...],
    *,
    state: str = "present",
    event_position: int = 1,
) -> ExamLabEventFact:
    positive = (
        "positive"
        if rule_id in {"LX0609-06-01-05", "LX0609-06-03-04"}
        else "not_relevant"
    )
    return ExamLabEventFact(
        rule_id, "applicable", state, positive, refs, refs, event_position
    )


@pytest.mark.parametrize(
    "rule_id",
    ("LX0609-06-01-04", "LX0609-06-01-05", "LX0609-06-03-03", "LX0609-06-03-04"),
)
@pytest.mark.parametrize(
    ("delta", "expected_status"),
    [
        (timedelta(hours=23, minutes=59, seconds=59), "compliant"),
        (timedelta(hours=24, minutes=0, seconds=0), "compliant"),
        (timedelta(hours=24, minutes=0, seconds=1), "non_compliant"),
        (timedelta(hours=48), "non_compliant"),
    ],
)
def test_p02_submit_datetime_symmetric_boundaries_across_all_four_rules(
    rule_id: str, delta: timedelta, expected_status: str
):
    """P0-02 必测反例 1/2/3/4/9：23:59:59、24:00:00、24:00:01、48h后补写（仅有 submit_datetime）在 4 条规则全部对称生效。"""
    text = P02_EXAM_COURSE if rule_id.startswith("LX0609-06-01") else P02_CULTURE_COURSE
    submit_str = (P02_REPORT + delta).strftime("%Y-%m-%d %H:%M:%S")
    proj = _p02_projection(
        rule_id,
        [{"document_id": "C-SUB", "submit_datetime": submit_str, "record_content": text}],
    )
    [ref] = list(proj.course_times)
    outcome = exam_lab._text_fact_outcome(
        rule_id=rule_id, facts=(_p02_fact(rule_id, (ref,)),), projection=proj
    )
    assert outcome.status == expected_status


@pytest.mark.parametrize(
    ("extra_fields",),
    [
        ({"is_revised": True},),
        ({"revision_status": "revised"},),
        ({"version_no": 2},),
        ({"recalled_datetime": "2026-08-10 15:00:00"},),
        ({"document_status": "修订后重提"},),
        ({"first_submit_datetime": "2026-08-10 14:00:00"},),
        (
            {
                "create_datetime": "2026-08-10 14:00:00",
                "last_modified_datetime": "2026-08-12 10:00:00",
            },
        ),
    ],
)
def test_p02_revision_overwrite_protection_stays_data_gap(extra_fields: dict[str, Any]):
    """P0-02 必测反例 5：后期修订覆盖首次有效提交风险一律保守保持 data_gap。"""
    submit_str = "2026-08-12 10:00:00"  # 48h 后
    row = {
        "document_id": "C-REV",
        "submit_datetime": submit_str,
        "record_content": P02_EXAM_COURSE,
        **extra_fields,
    }
    assert has_submit_revision_risk(row, submit_dt=datetime(2026, 8, 12, 10, 0, 0)) is True

    proj = _p02_projection("LX0609-06-01-04", [row])
    [ref] = list(proj.course_times)
    outcome = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (ref,)),),
        projection=proj,
    )
    assert (outcome.status, outcome.reason_code) == ("data_gap", "course_record_time_unproven")

    # 即使被前置筛选排除而主模型判 absent，也由 scan_unplaced_time_state 拦截回 data_gap
    outcome_abs = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (), state="absent"),),
        projection=proj,
    )
    assert (outcome_abs.status, outcome_abs.reason_code) == (
        "data_gap",
        "course_record_time_unproven",
    )


def test_p02_unplaced_48h_late_submit_only_after_earlier_unrelated_late_doc():
    """P0-02 前置候选筛选核查：30h 无关病程占了 first_late、48h 补写仅在 course_candidates 中 -> 仍判 non_compliant（无修订风险）。"""
    proj = _p02_projection(
        "LX0609-06-01-04",
        [
            {
                "document_id": "C-30H-OTHER",
                "record_time": "2026-08-11 16:00:00",
                "record_content": "患者一般情况稳定，复查血常规。",
            },
            {
                "document_id": "C-48H-LATE-SUB",
                "submit_datetime": "2026-08-12 10:00:00",
                "record_content": P02_EXAM_COURSE,
            },
        ],
    )
    assert scan_unplaced_time_state(projection=proj, event=proj.imaging_event) is None
    outcome = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (), state="absent"),),
        projection=proj,
    )
    assert outcome.status == "non_compliant"


def test_p02_earlier_valid_record_wins_over_late_submit():
    """P0-02 必测反例 6：存在更早有效记录（即使后续有 48h 补写）-> compliant。"""
    proj = _p02_projection(
        "LX0609-06-01-04",
        [
            {
                "document_id": "C-EARLY",
                "submit_datetime": "2026-08-10 16:00:00",
                "record_content": P02_EXAM_COURSE,
            },
            {
                "document_id": "C-LATE",
                "submit_datetime": "2026-08-12 12:00:00",
                "record_content": P02_EXAM_COURSE,
            },
        ],
    )
    ref_early, ref_late = sorted(proj.course_times)
    outcome = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (ref_early, ref_late)),),
        projection=proj,
    )
    assert outcome.status == "compliant"


def test_p02_pre_report_conflict_and_internal_time_conflicts_and_missing_all_times():
    """P0-02 必测反例 7/10/11：报告前记录冲突、单文书时间自相冲突、缺失全部时间（含仅 last_modified_datetime）-> data_gap。"""
    # 7) 报告前 record_time + 报告后 submit_datetime 且正文含结果 -> 时间冲突 data_gap
    proj_pre = _p02_projection(
        "LX0609-06-01-04",
        [
            {
                "document_id": "C-PRE-CONF",
                "record_time": "2026-08-10 09:50:00",
                "submit_datetime": "2026-08-10 14:00:00",
                "record_content": P02_EXAM_COURSE,
            }
        ],
    )
    [ref_pre] = list(proj_pre.course_times)
    out_pre = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (ref_pre,)),),
        projection=proj_pre,
    )
    assert (out_pre.status, out_pre.reason_code) == ("data_gap", "multiple_event_or_time_conflict")

    # 10) 缺失全部时间（仅有 last_modified_datetime 严禁替代）-> data_gap
    proj_missing = _p02_projection(
        "LX0609-06-01-04",
        [
            {
                "document_id": "C-NO-TIME",
                "last_modified_datetime": "2026-08-12 10:00:00",
                "record_content": P02_EXAM_COURSE,
            }
        ],
    )
    assert proj_missing.course_time_incomplete is True
    out_miss = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (), state="absent"),),
        projection=proj_missing,
    )
    assert out_miss.status == "data_gap"

    # 11a) 单文书 submit_time 与 submit_datetime 冲突 -> multiple_event_or_time_conflict
    proj_int_conf = _p02_projection(
        "LX0609-06-01-04",
        [
            {
                "document_id": "C-INT-CONF",
                "submit_time": "2026-08-10 14:00:00",
                "submit_datetime": "2026-08-12 14:00:00",
                "record_content": P02_EXAM_COURSE,
            }
        ],
    )
    [ref_int] = list(proj_int_conf.course_times)
    assert ref_int in proj_int_conf.course_time_conflict_refs
    out_int = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (ref_int,)),),
        projection=proj_int_conf,
    )
    assert (out_int.status, out_int.reason_code) == ("data_gap", "multiple_event_or_time_conflict")

    # 11b) 无 record_time 且 submit_datetime 早于报告却逐字复述报告结果 -> 冲突 data_gap
    proj_sub_before = _p02_projection(
        "LX0609-06-01-04",
        [
            {
                "document_id": "C-SUB-BEFORE",
                "submit_datetime": "2026-08-10 09:00:00",
                "record_content": P02_EXAM_COURSE,
            }
        ],
    )
    assert (
        scan_unplaced_time_state(projection=proj_sub_before, event=proj_sub_before.imaging_event)
        == "record_time_conflict"
    )
    out_sb = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (), state="absent"),),
        projection=proj_sub_before,
    )
    assert (out_sb.status, out_sb.reason_code) == ("data_gap", "multiple_event_or_time_conflict")


def test_p02_discharge_boundaries_and_different_exam_events():
    """P0-02 必测反例 8/12：出院后报告 NA、<24h 出院记录补证 compliant、不同检查事件独立判定。"""
    # 8a) 出院后才出具报告 -> not_applicable / post_discharge_report
    proj_post_dis = _p02_projection(
        "LX0609-06-01-04",
        [],
        report_time=datetime(2026, 8, 12, 10, 0, 0),
        horizon_dt="2026-08-10 16:00:00",
    )
    out_post = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (), state="absent"),),
        projection=proj_post_dis,
    )
    assert (out_post.status, out_post.reason_code) == ("not_applicable", "post_discharge_report")

    # 8b) 报告出具后 <24h 出院，出院记录记载结果 -> compliant
    proj_short_dis = _p02_projection(
        "LX0609-06-01-04",
        [],
        report_time=datetime(2026, 8, 10, 10, 0, 0),
        horizon_dt="2026-08-10 18:00:00",
        discharge_records=[
            {
                "document_id": "DIS-1",
                "record_time": "2026-08-10 17:00:00",
                "record_content": P02_EXAM_COURSE,
            }
        ],
    )
    [dis_ref] = list(proj_short_dis.discharge_record_refs)
    out_short = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(_p02_fact("LX0609-06-01-04", (dis_ref,)),),
        projection=proj_short_dis,
    )
    assert out_short.status == "compliant"

    # 12) 同病例 2 次不同检查事件：事件 1 在 24h 内提交，事件 2 在 48h 后提交 -> 事件 2 超时判 non_compliant
    second_exam = {
        "exam_id": "EX-P02-2",
        "exam_name": "上腹部CT平扫",
        "exam_type": "CT",
        "report_time": "2026-08-11 10:00:00",
        "impression": "肝右叶见低密度囊肿影，直径15mm。",
    }
    proj_two = _p02_projection(
        "LX0609-06-01-04",
        [
            {
                "document_id": "C-E1",
                "submit_datetime": "2026-08-10 18:00:00",
                "record_content": P02_EXAM_COURSE,
            },
            {
                "document_id": "C-E2-LATE",
                "submit_datetime": "2026-08-13 12:00:00",
                "record_content": "上腹部CT提示肝右叶见低密度囊肿影，直径15mm，定期随访。",
            },
        ],
        extra_events=(second_exam,),
    )
    ref_e1, ref_e2 = sorted(proj_two.course_times)
    out_two = exam_lab._text_fact_outcome(
        rule_id="LX0609-06-01-04",
        facts=(
            _p02_fact("LX0609-06-01-04", (ref_e1,), event_position=1),
            _p02_fact("LX0609-06-01-04", (ref_e2,), event_position=2),
        ),
        projection=proj_two,
    )
    assert out_two.status == "non_compliant"


@pytest.mark.asyncio
async def test_p02_end_to_end_cdm_verified_submit_only_late_is_non_compliant():
    """P0-02 端到端链路验证：CDM 覆盖已证明 + 仅有合法 submit_datetime（24h00m01s）-> 完整执行器不误降 data_gap，输出 non_compliant。"""
    rows = {
        "exam_master": (
            {
                "exam_id": "EX-E2E-1",
                "exam_name": "胸部CT平扫",
                "exam_type": "CT",
                "report_time": "2026-08-10 10:00:00",
                "exam_conclusion": P02_EXAM_RESULT,
            },
        ),
        "exam_item_report": (
            {
                "exam_id": "EX-E2E-1",
                "exam_name": "胸部CT平扫",
                "exam_type": "CT",
                "report_time": "2026-08-10 10:00:00",
                "impression": P02_EXAM_RESULT,
            },
        ),
        "first_course_record": (),
        "daily_course_record": (
            {
                "document_id": "DOC-SUB-LATE",
                "submit_datetime": "2026-08-11 10:00:01",
                "record_content": P02_EXAM_COURSE,
            },
        ),
        "senior_course_record": (),
        "rescue_record": (),
        "transfer_in_record": (),
        "evaluation_context.horizon": (
            {
                "basis": "discharge_date",
                "horizon_date": "2026-08-20",
                "horizon_datetime": "2026-08-20 12:00:00",
            },
        ),
    }
    scopes = {
        "exam_master": _verified_scope("available", 1),
        "exam_item_report": _verified_scope("available", 1),
        "first_course_record": _verified_scope("empty", 0),
        "daily_course_record": _verified_scope("available", 1),
        "senior_course_record": _verified_scope("empty", 0),
        "rescue_record": _verified_scope("empty", 0),
        "transfer_in_record": _verified_scope("empty", 0),
    }
    snap, mat = _session(("LX0609-06-01-04",), rows, scopes=scopes)
    client = _StubLlmClient(
        [
            {
                "schema_version": "lx0609-exam-lab-text-facts-v3",
                "facts": [
                    {
                        "rule_id": "LX0609-06-01-04",
                        "applicability": "applicable",
                        "semantic_state": "present",
                        "positive_state": "not_relevant",
                        "course_doc_positions": [1],
                    }
                ],
            }
        ]
    )
    with _cdm_auto_context(rows, scopes, publication_status="metadata_available"):
        res = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=("LX0609-06-01-04",),
            wrapper_rules=(),
            evidence_payload=None,
            llm_client=client,
            evidence_snapshot=snap,
            evidence_materials=mat,
            decision_rule_ids=("LX0609-06-01-04",),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res.decisions,
            expected_rule_ids=("LX0609-06-01-04",),
            snapshot=snap,
            evidence_materials=mat,
        )[0]
    assert reduced.final_state.value == "non_compliant"


# =============================================================================
# 三、P0-03（11类 + 同源调用点）：LX0609-05-01-03 与公共函数覆盖充分性保护
# =============================================================================


def _abx_order(
    order_id: str,
    drug_name: str,
    generic_name: str,
    start: str,
    end: str,
) -> dict[str, Any]:
    return {
        "order_id": order_id,
        "order_name": drug_name,
        "drug_name": drug_name,
        "generic_name": generic_name,
        "repeat_indicator": "长期",
        "order_type": "长期",
        "order_status": "执行",
        "prescribed_datetime": start,
        "plan_begin_datetime": start,
        "plan_end_datetime": end,
    }


async def _run_05_01_03(
    *,
    orders: Sequence[Mapping[str, Any]],
    daily: Sequence[Mapping[str, Any]],
    senior: Sequence[Mapping[str, Any]],
    scopes: Mapping[str, Mapping[str, Any]],
    assertions: Sequence[Mapping[str, Any]],
    horizon_dt: str = "2026-08-10 10:00:00",
    publication_status: str = "metadata_available",
):
    rows = {
        "inpat_drug_order": tuple(orders),
        "daily_course_record": tuple(daily),
        "senior_course_record": tuple(senior),
        "inpat_registration.discharge_horizon": ({"discharge_datetime": horizon_dt},),
    }
    snap, mat = _session(
        ("LX0609-05-01-03",),
        rows,
        scopes=scopes,
        evaluation_as_of_date=horizon_dt[:10],
    )
    client = _StubLlmClient(
        [
            {
                "schema_version": "lx0609-antimicrobial-effect-safety-facts-v2",
                "assertions": list(assertions),
            }
        ]
    )
    with _cdm_auto_context(rows, scopes, publication_status=publication_status):
        res = await execute_luxian_0609_native_extended_document_rules(
            rule_ids=("LX0609-05-01-03",),
            wrapper_rules=(),
            evidence_snapshot=snap,
            evidence_materials=mat,
            llm_client=client,
            decision_rule_ids=("LX0609-05-01-03",),
        )
        reduced = bind_and_reduce_luxian_0609_rule_decisions(
            decisions=res.decisions,
            expected_rule_ids=("LX0609-05-01-03",),
            snapshot=snap,
            evidence_materials=mat,
        )[0]
    return reduced


@pytest.mark.asyncio
async def test_p03_unproven_coverage_never_infers_non_compliant_and_proven_does():
    """P0-03 必测反例 1/2/3/4/5/6/7：覆盖未知必守 data_gap，正向评价必放行 compliant，覆盖完整无评价判 non_compliant。"""
    order = _abx_order(
        "ABX-1", "注射用美罗培南", "美罗培南", "2026-08-01 08:00:00", "2026-08-06 08:00:00"
    )
    no_eval_daily = {
        "document_id": "D-NOEVAL",
        "record_time": "2026-08-03 18:00:00",  # 58h
        "record_content": "今日查房患者生命体征平稳，继续目前诊疗方案。",
    }
    eval_daily = {
        "document_id": "D-EVAL",
        "record_time": "2026-08-03 18:00:00",  # 58h
        "record_content": "美罗培南抗感染治疗第3天，体温降至正常、咳嗽及白细胞较前下降，提示抗感染有效。",
    }
    eval_senior = {
        "document_id": "S-EVAL",
        "record_time": "2026-08-03 20:00:00",  # 60h
        "record_content": "副主任医师查房：美罗培南治疗后热峰下降，炎性指标好转，疗效确切，继续原方案。",
    }
    shell_daily = {
        "document_id": "D-SHELL",
        "record_time": "2026-08-03 18:00:00",
        "record_content": "日常病程记录\n医师签名：王某",
    }

    # 1) 一份病程无评价且覆盖未知 -> 必须 data_gap
    scopes_unproven_1 = {
        "inpat_drug_order": _verified_scope("available", 1),
        "daily_course_record": _unproven_scope("available", 1),
        "senior_course_record": _unproven_scope("empty_unconfirmed", 0),
    }
    red1 = await _run_05_01_03(
        orders=[order],
        daily=[no_eval_daily],
        senior=[],
        scopes=scopes_unproven_1,
        assertions=[
            {
                "row_index": 0,
                "target_index": 0,
                "effect_state": "absent",
                "safety_state": "absent",
                "quote": "",
                "target_quote": "",
            }
        ],
        publication_status="metadata_unavailable",
    )
    assert (red1.final_state.value, red1.reason_code) == ("data_gap", "source_readiness_unproven")

    # 2) 两份病程其中一份未采集（例如日常已采无评价、上级查房未证实完整）-> 必须 data_gap
    scopes_partial = {
        "inpat_drug_order": _verified_scope("available", 1),
        "daily_course_record": _verified_scope("available", 1),
        "senior_course_record": _unproven_scope("empty_unconfirmed", 0),
    }
    red2 = await _run_05_01_03(
        orders=[order],
        daily=[no_eval_daily],
        senior=[],
        scopes=scopes_partial,
        assertions=[
            {
                "row_index": 0,
                "target_index": 0,
                "effect_state": "absent",
                "safety_state": "absent",
                "quote": "",
                "target_quote": "",
            }
        ],
    )
    assert (red2.final_state.value, red2.reason_code) == ("data_gap", "source_readiness_unproven")

    # 3) & 6) 一份病程（只有日常病程）存在有效评价且覆盖未知 -> 正向存在性成立 compliant
    red3 = await _run_05_01_03(
        orders=[order],
        daily=[eval_daily],
        senior=[],
        scopes=scopes_unproven_1,
        assertions=[
            {
                "row_index": 0,
                "target_index": 0,
                "effect_state": "present",
                "safety_state": "absent",
                "quote": "美罗培南抗感染治疗第3天，体温降至正常、咳嗽及白细胞较前下降，提示抗感染有效",
                "target_quote": "美罗培南",
            }
        ],
        publication_status="metadata_unavailable",
    )
    assert red3.final_state.value == "compliant"

    # 4) 全部病程覆盖完整且无评价 -> non_compliant
    scopes_proven = {
        "inpat_drug_order": _verified_scope("available", 1),
        "daily_course_record": _verified_scope("available", 1),
        "senior_course_record": _verified_scope("empty", 0),
    }
    red4 = await _run_05_01_03(
        orders=[order],
        daily=[no_eval_daily],
        senior=[],
        scopes=scopes_proven,
        assertions=[
            {
                "row_index": 0,
                "target_index": 0,
                "effect_state": "absent",
                "safety_state": "absent",
                "quote": "",
                "target_quote": "",
            }
        ],
    )
    assert red4.final_state.value == "non_compliant"

    # 5) 只有上级查房存在评价（日常病程无评价且覆盖未知）-> compliant
    scopes_senior_only = {
        "inpat_drug_order": _verified_scope("available", 1),
        "daily_course_record": _unproven_scope("available", 1),
        "senior_course_record": _unproven_scope("available", 1),
    }
    red5 = await _run_05_01_03(
        orders=[order],
        daily=[no_eval_daily],
        senior=[eval_senior],
        scopes=scopes_senior_only,
        assertions=[
            {
                "row_index": 0,
                "target_index": 0,
                "effect_state": "absent",
                "safety_state": "absent",
                "quote": "",
                "target_quote": "",
            },
            {
                "row_index": 1,
                "target_index": 0,
                "effect_state": "present",
                "safety_state": "absent",
                "quote": "美罗培南治疗后热峰下降，炎性指标好转，疗效确切",
                "target_quote": "美罗培南",
            },
        ],
        publication_status="metadata_unavailable",
    )
    assert red5.final_state.value == "compliant"

    # 7) 空模板病程 + 覆盖未知 -> data_gap（绝不判违规）
    red7 = await _run_05_01_03(
        orders=[order],
        daily=[shell_daily],
        senior=[],
        scopes=scopes_unproven_1,
        assertions=[
            {
                "row_index": 0,
                "target_index": 0,
                "effect_state": "absent",
                "safety_state": "absent",
                "quote": "",
                "target_quote": "",
            }
        ],
        publication_status="metadata_unavailable",
    )
    assert red7.final_state.value == "data_gap"


@pytest.mark.asyncio
async def test_p03_immature_multi_course_other_drug_and_48_72h_boundaries():
    """P0-03 必测反例 8/9/10/11：窗口未成熟、多疗程、评价针对另一种抗菌药物、48h/72h 精确边界。"""
    order1 = _abx_order(
        "ABX-1", "注射用美罗培南", "美罗培南", "2026-08-01 08:00:00", "2026-08-05 08:00:00"
    )
    scopes_proven_1 = {
        "inpat_drug_order": _verified_scope("available", 1),
        "daily_course_record": _verified_scope("available", 1),
        "senior_course_record": _verified_scope("empty", 0),
    }
    scopes_unproven_1 = {
        "inpat_drug_order": _verified_scope("available", 1),
        "daily_course_record": _unproven_scope("available", 1),
        "senior_course_record": _unproven_scope("empty_unconfirmed", 0),
    }

    # 8) 评价窗口未成熟（60h 即出院 < 72h）-> not_applicable
    red_immature = await _run_05_01_03(
        orders=[order1],
        daily=[],
        senior=[],
        scopes={
            "inpat_drug_order": _verified_scope("available", 1),
            "daily_course_record": _verified_scope("empty", 0),
            "senior_course_record": _verified_scope("empty", 0),
        },
        assertions=[],
        horizon_dt="2026-08-03 20:00:00",  # 60h
    )
    assert red_immature.final_state.value == "not_applicable"
    assert red_immature.reason_code == "evaluation_window_not_mature"

    # 9) 多疗程：疗程 1 有评价，疗程 2 无评价 -> 覆盖未知 data_gap；覆盖完整 non_compliant
    order2 = _abx_order(
        "ABX-2", "注射用头孢曲松钠", "头孢曲松", "2026-08-02 08:00:00", "2026-08-06 08:00:00"
    )
    multi_daily = [
        {
            "document_id": "D-C1",
            "record_time": "2026-08-03 18:00:00",  # 疗程1 58h（在窗），疗程2 34h（窗外）
            "record_content": "美罗培南抗感染后体温下降，疗效确切。",
        },
        {
            "document_id": "D-C2",
            "record_time": "2026-08-04 18:00:00",  # 疗程2 58h（在窗），无疗效评价
            "record_content": "患者今日精神可，继续观察。",
        },
    ]
    multi_assertions = [
        {
            "row_index": 0,
            "target_index": 0,
            "effect_state": "present",
            "safety_state": "absent",
            "quote": "美罗培南抗感染后体温下降，疗效确切",
            "target_quote": "美罗培南",
        },
        {
            "row_index": 0,
            "target_index": 1,
            "effect_state": "absent",
            "safety_state": "absent",
            "quote": "",
            "target_quote": "",
        },
        {
            "row_index": 1,
            "target_index": 0,
            "effect_state": "absent",
            "safety_state": "absent",
            "quote": "",
            "target_quote": "",
        },
        {
            "row_index": 1,
            "target_index": 1,
            "effect_state": "absent",
            "safety_state": "absent",
            "quote": "",
            "target_quote": "",
        },
    ]
    red_multi_gap = await _run_05_01_03(
        orders=[order1, order2],
        daily=multi_daily,
        senior=[],
        scopes={
            "inpat_drug_order": _verified_scope("available", 2),
            "daily_course_record": _unproven_scope("available", 2),
            "senior_course_record": _unproven_scope("empty_unconfirmed", 0),
        },
        assertions=multi_assertions,
        publication_status="metadata_unavailable",
    )
    assert red_multi_gap.final_state.value == "data_gap"

    red_multi_nc = await _run_05_01_03(
        orders=[order1, order2],
        daily=multi_daily,
        senior=[],
        scopes={
            "inpat_drug_order": _verified_scope("available", 2),
            "daily_course_record": _verified_scope("available", 2),
            "senior_course_record": _verified_scope("empty", 0),
        },
        assertions=multi_assertions,
    )
    assert red_multi_nc.final_state.value == "non_compliant"

    # 10) 评价针对另一种抗菌药物（使用美罗培南，病程只评价头孢曲松）-> 覆盖未知 data_gap，覆盖完整 non_compliant
    other_drug_daily = [
        {
            "document_id": "D-OTHER-DRUG",
            "record_time": "2026-08-03 18:00:00",
            "record_content": "既往门急诊头孢曲松治疗效果一般，现住院继续观察。",
        }
    ]
    other_drug_assertions = [
        {
            "row_index": 0,
            "target_index": 0,
            "effect_state": "absent",
            "safety_state": "absent",
            "quote": "",
            "target_quote": "",
        }
    ]
    red_other_gap = await _run_05_01_03(
        orders=[order1],
        daily=other_drug_daily,
        senior=[],
        scopes=scopes_unproven_1,
        assertions=other_drug_assertions,
        publication_status="metadata_unavailable",
    )
    assert red_other_gap.final_state.value == "data_gap"

    red_other_nc = await _run_05_01_03(
        orders=[order1],
        daily=other_drug_daily,
        senior=[],
        scopes=scopes_proven_1,
        assertions=other_drug_assertions,
    )
    assert red_other_nc.final_state.value == "non_compliant"

    # 11) 48h 及 72h 精确边界：48:00:00 和 72:00:00 合规；47:59:59 和 72:00:01 窗外（覆盖完整 non_compliant / 覆盖未知 data_gap）
    for boundary_time in ("2026-08-03 08:00:00", "2026-08-04 08:00:00"):
        red_in = await _run_05_01_03(
            orders=[order1],
            daily=[
                {
                    "document_id": "D-BND-IN",
                    "record_time": boundary_time,
                    "record_content": "美罗培南抗感染有效，热峰下降。",
                }
            ],
            senior=[],
            scopes=scopes_unproven_1,
            assertions=[
                {
                    "row_index": 0,
                    "target_index": 0,
                    "effect_state": "present",
                    "safety_state": "absent",
                    "quote": "美罗培南抗感染有效，热峰下降",
                    "target_quote": "美罗培南",
                }
            ],
            publication_status="metadata_unavailable",
        )
        assert red_in.final_state.value == "compliant"

    for outside_time in ("2026-08-03 07:59:59", "2026-08-04 08:00:01"):
        red_out_nc = await _run_05_01_03(
            orders=[order1],
            daily=[
                {
                    "document_id": "D-BND-OUT",
                    "record_time": outside_time,
                    "record_content": "美罗培南抗感染有效，热峰下降。",
                }
            ],
            senior=[],
            scopes=scopes_proven_1,
            assertions=[],
        )
        assert red_out_nc.final_state.value == "non_compliant"

        red_out_gap = await _run_05_01_03(
            orders=[order1],
            daily=[
                {
                    "document_id": "D-BND-OUT",
                    "record_time": outside_time,
                    "record_content": "美罗培南抗感染有效，热峰下降。",
                }
            ],
            senior=[],
            scopes=scopes_unproven_1,
            assertions=[],
            publication_status="metadata_unavailable",
        )
        assert red_out_gap.final_state.value == "data_gap"


def test_p03_shared_helper_and_automatic_material_scope_all_callsites_fail_closed():
    """P0-03 同源公共函数及 automatic_material_scope.py:411/425/438 全部调用点回归保护。"""
    course_row = {
        "document_id": "DC-1",
        "record_time": "2026-08-03 18:00:00",
        "record_content": "患者生命体征平稳，一般情况可，继续原方案观察。",
    }
    rows = {
        "inpat_registration": [{"admission_datetime": "2026-08-01 08:00:00"}],
        "first_course_record": [],
        "daily_course_record": [course_row],
        "senior_course_record": [],
        "rescue_record": [],
    }
    unproven_scopes = {
        "inpat_registration": _verified_scope("available", 1),
        "first_course_record": _unproven_scope("empty_unconfirmed", 0),
        "daily_course_record": _unproven_scope("available", 1),
        "senior_course_record": _unproven_scope("empty_unconfirmed", 0),
        "rescue_record": _unproven_scope("empty_unconfirmed", 0),
    }
    verified_scopes = {
        "inpat_registration": _verified_scope("available", 1),
        "first_course_record": _verified_scope("empty", 0),
        "daily_course_record": _verified_scope("available", 1),
        "senior_course_record": _verified_scope("empty", 0),
        "rescue_record": _verified_scope("empty", 0),
    }

    # 1) 未证覆盖下：window_course_records_minimally_sufficient 必须返回 False，
    #    但单份文书内部缺项 single_document_deficiency_evaluable 与正向证据 positive_evidence_sufficient 不受误伤
    with _cdm_auto_context(rows, unproven_scopes, publication_status="metadata_unavailable"):
        snap_u, mat_u = _session(
            ("LX0609-05-01-03", "LX0609-06-01-04", "LX0609-06-02-03"),
            rows,
            scopes=unproven_scopes,
        )
        assert (
            window_course_records_minimally_sufficient(
                mat_u, ("daily_course_record", "senior_course_record")
            )
            is False
        )
        assert (
            single_document_deficiency_evaluable(
                course_row, source_key="daily_course_record", materials=mat_u
            )
            is True
        )
        assert (
            positive_evidence_sufficient(
                mat_u, ("daily_course_record",), rows=(course_row,), require_substantive_body=True
            )
            is True
        )

        # automatic_material_scope.py 同源调用点（06-01-04 / 06-02-03 / 05-01-03）全部拦截未证覆盖的整窗缺项判违规
        for rule_id, src_keys in (
            (
                "LX0609-06-01-04",
                ("first_course_record", "daily_course_record", "senior_course_record", "rescue_record"),
            ),
            ("LX0609-06-02-03", ("daily_course_record", "senior_course_record")),
            ("LX0609-05-01-03", ("daily_course_record", "senior_course_record")),
        ):
            decision = RuleDecision(
                rule_id=rule_id,
                snapshot_hash=snap_u.snapshot_hash,
                applicability=ApplicabilityState.APPLICABLE,
                evidence_state=EvidenceState.SUFFICIENT,
                qc_direction=QcDirection.DEFECT,
                reason_code="requirement_violated",
                fact_refs=snap_u.document_refs[:1],
                evaluator_version="r2-regression-v1",
            )
            reason = auto_scope._material_source_reason(
                decision, False, False, (), mat_u, src_keys
            )
            assert reason == "source_readiness_unproven", f"{rule_id} must fail-closed when coverage unproven"

    # 2) 覆盖已证明下：window_course_records_minimally_sufficient 返回 True，automatic_material_scope 正常放行
    with _cdm_auto_context(rows, verified_scopes, publication_status="metadata_available"):
        snap_v, mat_v = _session(
            ("LX0609-05-01-03", "LX0609-06-01-04", "LX0609-06-02-03"),
            rows,
            scopes=verified_scopes,
        )
        assert (
            window_course_records_minimally_sufficient(
                mat_v, ("daily_course_record", "senior_course_record")
            )
            is True
        )
        for rule_id, src_keys in (
            (
                "LX0609-06-01-04",
                ("first_course_record", "daily_course_record", "senior_course_record", "rescue_record"),
            ),
            ("LX0609-06-02-03", ("daily_course_record", "senior_course_record")),
            ("LX0609-05-01-03", ("daily_course_record", "senior_course_record")),
        ):
            decision = RuleDecision(
                rule_id=rule_id,
                snapshot_hash=snap_v.snapshot_hash,
                applicability=ApplicabilityState.APPLICABLE,
                evidence_state=EvidenceState.SUFFICIENT,
                qc_direction=QcDirection.DEFECT,
                reason_code="requirement_violated",
                fact_refs=snap_v.document_refs[:1],
                evaluator_version="r2-regression-v1",
            )
            reason = auto_scope._material_source_reason(
                decision, False, False, (), mat_v, src_keys
            )
            assert reason is None, f"{rule_id} should pass when coverage proven"

    # 3) 版本冲突/截断状态：即使 coverage 声称 complete 也必须 fail-closed
    bad_ver_scopes = {
        **verified_scopes,
        "senior_course_record": {
            **_verified_scope("empty", 0),
            "version_status": "conflict",
        },
    }
    with _cdm_auto_context(rows, bad_ver_scopes, publication_status="metadata_available"):
        _, mat_bad = _session(("LX0609-05-01-03",), rows, scopes=bad_ver_scopes)
        assert (
            window_course_records_minimally_sufficient(
                mat_bad, ("daily_course_record", "senior_course_record")
            )
            is False
        )


def test_p02_projection_batching_shared_event_ref_does_not_keyerror():
    """同病例不同培养事件共享同一文档 ref 时，分批选择仅保留当前批事件位置，不抛 KeyError。"""
    from app.services.luxian_0609.exam_lab_fact_extraction import (
        ExamLabSingleEvent,
        ExamLabTextProjection,
    )
    from app.services.luxian_0609.exam_lab_projection_batching import (
        select_exam_lab_projection_batch,
    )

    e1 = ExamLabSingleEvent(
        family="culture",
        document_refs=("E04-01",),
        exam_time=datetime(2026, 8, 10, 9, 0, 0),
        report_time=datetime(2026, 8, 10, 9, 0, 0),
        conflict_roles=(),
        result_texts=("铜绿假单胞菌",),
    )
    e2 = ExamLabSingleEvent(
        family="culture",
        document_refs=("E04-01",),
        exam_time=datetime(2026, 8, 11, 9, 0, 0),
        report_time=datetime(2026, 8, 11, 9, 0, 0),
        conflict_roles=(),
        result_texts=("鲍曼不动杆菌",),
    )
    ctx = "\n".join(
        [
            "[EVENT_DOC=E04-01|FAMILY=culture|EVENT_POSITION=1|TEXT=痰培养1]",
            "[EVENT_DOC=E04-01|FAMILY=culture|EVENT_POSITION=2|TEXT=痰培养2]",
            "[COURSE_DOC_POSITION=1|COURSE_DOC=D06-01|TEXT=已记录痰培养2结果]",
        ]
    )
    proj = ExamLabTextProjection(
        context=ctx,
        document_refs=("E04-01", "D06-01"),
        imaging_events=(),
        culture_events=(e1, e2),
        course_times={"D06-01": datetime(2026, 8, 11, 15, 0, 0)},
        safe_refs={"E04-01": "ref_e4", "D06-01": "ref_d6"},
        event_course_refs={("culture", 1): (), ("culture", 2): ("D06-01",)},
    )
    batch = select_exam_lab_projection_batch(proj, [("culture", 2)])
    assert batch.event_positions == {("culture", 1): 2}
    assert "EVENT_POSITION=1|TEXT=痰培养2" in batch.projection.context
    assert "TEXT=痰培养1" not in batch.projection.context
