"""Concurrency overlap and deterministic-ordering tests for cold-run scheduling optimizations."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services.luxian_0609 import native_course_quality_execution as course_mod
from app.services.luxian_0609 import native_exam_lab_execution as exam_mod
from app.services.luxian_0609 import native_extended_document_execution as ext_mod
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
    RuleDecision,
)
from app.services.luxian_0609.exam_finding_analysis import FindingAnalysisOutcome
from app.services.luxian_0609.exam_lab_fact_extraction import (
    ExamLabSingleEvent,
    ExamLabTextProjection,
)
from app.services.luxian_0609.exam_reason_check import ExamReasonOutcome
from app.services.luxian_0609.exam_result_record_check import ResultRecordOutcome
from test_luxian_0609_native_extended_document_execution import _session as _ext_session


class _Barrier:
    def __init__(self, parties: int) -> None:
        self._parties = parties
        self.arrivals = 0
        self._event = asyncio.Event()

    async def arrive(self) -> None:
        self.arrivals += 1
        if self.arrivals >= self._parties:
            self._event.set()
        await asyncio.wait_for(self._event.wait(), timeout=2.0)


@pytest.mark.asyncio
async def test_exam_lab_main_and_specialty_checks_overlap_concurrently(monkeypatch):
    barrier = _Barrier(4)
    event = ExamLabSingleEvent(
        family="exam",
        document_refs=("exam:1",),
        exam_time=datetime(2026, 4, 26, 8, 0, 0),
        report_time=datetime(2026, 4, 26, 12, 0, 0),
        conflict_roles=frozenset(),
        positive_hint="positive",
        target_confirmed=True,
        result_text_available=True,
        result_texts=("阳性：右肺结节。",),
    )
    projection = ExamLabTextProjection(
        context="胸部CT示右肺结节。",
        document_refs=frozenset({"exam:1", "course:1"}),
        course_times={"course:1": datetime(2026, 4, 26, 13, 0, 0)},
        imaging_event=event,
        imaging_events=(event,),
        event_course_refs={("exam", 1): ("course:1",)},
        course_texts={"course:1": "已分析处理。"},
    )
    rules = ("LX0609-06-01-02", "LX0609-06-01-04", "LX0609-06-01-05")

    async def fake_main(*, llm_client, selected_rule_ids, projection, **kwargs):
        await barrier.arrive()
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"schema_version":"lx0609-exam-lab-text-facts-v3","facts":['
                            '{"rule_id":"LX0609-06-01-02","applicability":"applicable","semantic_state":"present","positive_state":"not_relevant","course_doc_positions":[1]},'
                            '{"rule_id":"LX0609-06-01-04","applicability":"applicable","semantic_state":"present","positive_state":"not_relevant","course_doc_positions":[1]},'
                            '{"rule_id":"LX0609-06-01-05","applicability":"applicable","semantic_state":"present","positive_state":"positive","course_doc_positions":[1]}'
                            "]}"
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "_api_time": 0.1,
        }

    async def fake_analysis(_projection, _client):
        await barrier.arrive()
        return FindingAnalysisOutcome("ready", {1: ("course:1",)}, 1, 10, 5, 15, 0.1)

    async def fake_reason(_projection, _client):
        await barrier.arrive()
        return ExamReasonOutcome("ready", {1: ("course:1",)}, 1, 10, 5, 15, 0.1)

    async def fake_result(_projection, _client):
        await barrier.arrive()
        return ResultRecordOutcome("ready", {1: ("course:1",)}, 1, 10, 5, 15, 0.1)

    monkeypatch.setattr(exam_mod, "_generate_exam_lab_fact_response", fake_main)
    monkeypatch.setattr(exam_mod, "check_exam_finding_analysis", fake_analysis)
    monkeypatch.setattr(exam_mod, "check_exam_reason", fake_reason)
    monkeypatch.setattr(exam_mod, "check_exam_result_record", fake_result)

    batch = await exam_mod._extract_exam_lab_batch_uncached(
        projection=projection,
        eligible_rule_ids=rules,
        llm_client=object(),
    )
    assert barrier.arrivals == 4
    assert batch.facts is not None
    assert len(batch.facts) == 3
    assert batch.llm_call_count == 4


@pytest.mark.asyncio
async def test_course_quality_rules_overlap_and_preserve_selected_order(monkeypatch):
    barrier = _Barrier(2)
    snapshot, materials = _ext_session({})
    rules = ("LX0609-02-01-05", "LX0609-01-02-02")

    def _decision(rid: str) -> RuleDecision:
        return RuleDecision(
            rule_id=rid,
            snapshot_hash=snapshot.snapshot_hash,
            applicability=ApplicabilityState.APPLICABLE,
            evidence_state=EvidenceState.SUFFICIENT,
            qc_direction=QcDirection.SATISFIED,
            reason_code="requirement_satisfied",
            fact_refs=(),
            evaluator_version="test-v1",
        )

    async def fake_009(*, rule_id, snapshot, materials, llm_client, usage_parser):
        await barrier.arrive()
        # Finish second intentionally to verify deterministic ordering.
        await asyncio.sleep(0.02)
        return SimpleNamespace(
            decision=_decision(rule_id),
            customer_display_facts=((rule_id, {"k": "v"}),),
            llm_call_count=1,
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            api_time=0.1,
        )

    async def fake_077(*, snapshot, materials, llm_client):
        await barrier.arrive()
        return SimpleNamespace(
            decision=_decision("LX0609-01-02-02"),
            llm_call_count=1,
            prompt_tokens=12,
            completion_tokens=6,
            total_tokens=18,
            api_time=0.2,
        )

    monkeypatch.setattr(course_mod, "evaluate_rules_008_009_typed", fake_009)
    monkeypatch.setattr(course_mod, "evaluate_rule_077", fake_077)

    out = await course_mod.execute_luxian_0609_native_course_quality_rules(
        rule_ids=rules,
        wrapper_rules=[],
        evidence_payload=None,
        llm_client=object(),
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        decision_rule_ids=rules,
    )
    assert barrier.arrivals == 2
    assert tuple(d.rule_id for d in out.decisions) == rules
    assert out.llm_call_count == 2
    assert out.total_tokens == 33


@pytest.mark.asyncio
async def test_extended_document_documents_group_rules_overlap_and_preserve_order(monkeypatch):
    barrier = _Barrier(2)
    snapshot, materials = _ext_session({})
    # Include a non-discharge rule (10-03-01) so _execute_extended_document_group
    # exercises the multi-rule documents group instead of the discharge-only fast path.
    rules = ("LX0609-08-01-02", "LX0609-10-03-01", "LX0609-08-02-02")

    async def fake_discharge(*, rule_ids, evidence_snapshot, evidence_materials, llm_client, source_cache):
        rid = rule_ids[0]
        await barrier.arrive()
        if rid == "LX0609-08-01-02":
            await asyncio.sleep(0.02)
        return SimpleNamespace(
            decisions=(
                RuleDecision(
                    rule_id=rid,
                    snapshot_hash=evidence_snapshot.snapshot_hash,
                    applicability=ApplicabilityState.APPLICABLE,
                    evidence_state=EvidenceState.SUFFICIENT,
                    qc_direction=QcDirection.SATISFIED,
                    reason_code="requirement_satisfied",
                    fact_refs=(),
                    evaluator_version="test-v1",
                ),
            ),
            display_facts=((rid, {"ok": True}),),
            pending_results=(),
            llm_call_count=1,
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            api_time=0.1,
        )

    monkeypatch.setattr(ext_mod, "execute_discharge_family", fake_discharge)

    out = await ext_mod._execute_extended_document_group(
        rule_ids=rules,
        decision_rule_ids=rules,
        evidence_snapshot=snapshot,
        evidence_materials=materials,
        llm_client=object(),
    )
    assert barrier.arrivals == 2
    assert tuple(d.rule_id for d in out.decisions) == rules
    assert tuple(k for k, _ in out.customer_display_facts) == ("LX0609-08-01-02", "LX0609-08-02-02")
    assert out.llm_call_count == 2
    assert out.total_tokens == 30


@pytest.mark.asyncio
async def test_exam_lab_parent_cancellation_during_recovery_cancels_specialty_tasks(monkeypatch):
    """主抽取进入补核阶段后若父任务被取消，并发启动的专项子任务必须立即取消且不得继续运行。"""
    event = ExamLabSingleEvent(
        family="exam",
        document_refs=("exam:1",),
        exam_time=datetime(2026, 4, 26, 8, 0, 0),
        report_time=datetime(2026, 4, 26, 12, 0, 0),
        conflict_roles=frozenset(),
        positive_hint="positive",
        target_confirmed=True,
        result_text_available=True,
        result_texts=("阳性：右肺结节。",),
    )
    projection = ExamLabTextProjection(
        context="胸部CT示右肺结节。",
        document_refs=frozenset({"exam:1", "course:1"}),
        course_times={"course:1": datetime(2026, 4, 26, 13, 0, 0)},
        imaging_event=event,
        imaging_events=(event,),
        event_course_refs={("exam", 1): ("course:1",)},
        course_texts={"course:1": "已分析处理。"},
    )
    rules = ("LX0609-06-01-04",)

    retry_entered = asyncio.Event()
    specialty_started = asyncio.Event()
    specialty_release = asyncio.Event()
    specialty_state = {"cancelled": False, "completed": False}
    main_calls = 0

    async def fake_main(*, llm_client, selected_rule_ids, projection, **kwargs):
        nonlocal main_calls
        main_calls += 1
        if main_calls == 1:
            # 触发单规则补核分支
            return {
                "choices": [{"message": {"content": '{"schema_version":"lx0609-exam-lab-text-facts-v3","facts":[{"rule_id":"LX0609-06-01-04","applicability":"applicable","semantic_state":"present","positive_state":"not_relevant","course_doc_positions":[99]}]}'}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                "_api_time": 0.05,
            }
        retry_entered.set()
        await asyncio.Future()

    async def fake_result(_projection, _client):
        specialty_started.set()
        try:
            await specialty_release.wait()
            specialty_state["completed"] = True
            return ResultRecordOutcome("ready", {1: ("course:1",)}, 1, 10, 5, 15, 0.1)
        except asyncio.CancelledError:
            specialty_state["cancelled"] = True
            raise

    monkeypatch.setattr(exam_mod, "_generate_exam_lab_fact_response", fake_main)
    monkeypatch.setattr(exam_mod, "check_exam_result_record", fake_result)

    parent = asyncio.create_task(
        exam_mod._extract_exam_lab_batch_uncached(
            projection=projection,
            eligible_rule_ids=rules,
            llm_client=object(),
        )
    )
    await asyncio.wait_for(asyncio.gather(retry_entered.wait(), specialty_started.wait()), timeout=2.0)
    parent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await parent

    specialty_release.set()
    await asyncio.sleep(0.02)
    assert specialty_state["cancelled"] is True
    assert specialty_state["completed"] is False


@pytest.mark.asyncio
async def test_exam_lab_accounts_completed_specialty_usage_when_main_fails(monkeypatch):
    """专项先成功返回、主抽取随后失败时，已经发生的专项调用次数与 token 用量不得漏计。"""
    event = ExamLabSingleEvent(
        family="exam",
        document_refs=("exam:1",),
        exam_time=datetime(2026, 4, 26, 8, 0, 0),
        report_time=datetime(2026, 4, 26, 12, 0, 0),
        conflict_roles=frozenset(),
        positive_hint="positive",
        target_confirmed=True,
        result_text_available=True,
        result_texts=("阳性：右肺结节。",),
    )
    projection = ExamLabTextProjection(
        context="胸部CT示右肺结节。",
        document_refs=frozenset({"exam:1", "course:1"}),
        course_times={"course:1": datetime(2026, 4, 26, 13, 0, 0)},
        imaging_event=event,
        imaging_events=(event,),
        event_course_refs={("exam", 1): ("course:1",)},
        course_texts={"course:1": "已分析处理。"},
    )
    specialty_done = asyncio.Event()

    async def fake_main(*, llm_client, selected_rule_ids, projection, **kwargs):
        await asyncio.wait_for(specialty_done.wait(), timeout=2.0)
        raise RuntimeError("simulated main transport failure")

    async def fake_result(_projection, _client):
        try:
            return ResultRecordOutcome("ready", {1: ("course:1",)}, 1, 14, 8, 22, 0.12)
        finally:
            specialty_done.set()

    monkeypatch.setattr(exam_mod, "_generate_exam_lab_fact_response", fake_main)
    monkeypatch.setattr(exam_mod, "check_exam_result_record", fake_result)

    batch = await exam_mod._extract_exam_lab_batch_uncached(
        projection=projection,
        eligible_rule_ids=("LX0609-06-01-04",),
        llm_client=object(),
    )
    assert batch.facts is None
    assert batch.llm_call_count == 2
    assert batch.prompt_tokens == 14
    assert batch.completion_tokens == 8
    assert batch.total_tokens == 22
    assert batch.api_time == pytest.approx(0.12)
