"""MEDQC-PRIVACY-EXECUTOR-FIX-02 永久回归测试。

覆盖核心根因与修复契约：
1. cjk_name 发送前脱敏缺口与 pre-slicing / pre-filtering 一致性：
   - 临床医师姓名后紧邻患者标签/姓名无分隔符不被贪婪吞并；
   - JSON 引号/等号/全角空格/空格分隔姓名标签与受检者/会诊对象标签可靠脱敏；
   - 等号/床号/括号/斜杠/全角空格/直连性别年龄/临床常用后续词的已知患者介绍可靠脱敏；
   - identity_values=None 时自动触发作用域身份查询（含“性别：”“年龄：”“床”等）；
   - ct_order_course_consistency 分句筛选前整篇脱敏、consultation_disposition_record 尾部截断前整篇脱敏；
   - probe_context_budget 与 generate 脱敏和 fail-closed 拦截完全一致（裸残余与部分子串继续阻断，不弱化护栏）。
2. execution._family_outcome_decisions 保留 privacy_guard_blocked，绝不覆写为 executor_exception。
3. 会诊族隔离：03-01-05 隐私拦截不取消/不扩散到同族 03-01-01..04；check_consultation_measures 隐私拦截
   仅阻断 03-01-04 并归类为 technical_error/privacy_guard_blocked（绝不降级为 data_gap 或 executor_exception）。
4. 检查检验/CT-MRI 族隔离：resolve_unlinked_exam_events_with_llm、culture_order_linkage、
   resolve_culture_trigger_absence、exam_trigger_absence、exam_token_budget.plan_events 单点隐私拦截
   仅阻断受影响规则/事件为 privacy_guard_blocked，绝不扩散导致同族可正常执行规则变 executor_exception。
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import case_material_snapshot
from app.services.llm_token_budget import BudgetVerdict
from app.services.luxian_0609 import ct_order_course_consistency as ct_consistency
from app.services.luxian_0609 import exam_token_budget
from app.services.luxian_0609 import native_consultation_episode_execution as consultation_ep
from app.services.luxian_0609 import native_exam_lab_execution as exam_lab
from app.services.luxian_0609.consultation_disposition_record import (
    RULE_ID as DISPOSITION_RULE_ID,
    _redact_tail_clip,
)
from app.services.luxian_0609.consultation_measure_check import check_consultation_measures
from app.services.luxian_0609.engine import FamilyExecutionFailure
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.exam_lab_fact_extraction import (
    build_exam_lab_fact_prompt,
    build_exam_lab_text_projection,
)
from app.services.luxian_0609.llm_prompt_privacy import (
    PatientPrivacyViolation,
    assert_no_known_identity_in_model_request,
    redact_luxian_0609_patient_privacy,
    wrap_luxian_0609_llm_client,
)
from app.services.luxian_0609.privacy_request_scope import (
    luxian_0609_case_identity_scope,
)
from app.services.luxian_0609.rule_contracts import load_luxian_0609_rule_contracts
from app.services.luxian_0609.execution import _family_outcome_decisions
from app.services.material_review import material_review


COORDINATES = ("SYNTH-INST", "SYNTH-PAT-02", "SYNTH-VISIT-02")


class _CaptureDelegate:
    def __init__(self, reply: str = "{}") -> None:
        self.prompts: list[str] = []
        self.probe_prompts: list[str] = []
        self.reply = reply
        self.provider_code = "strata"
        self.model = "synthetic-local"

    def probe_context_budget(self, prompt: str, **kwargs: Any) -> BudgetVerdict:
        self.probe_prompts.append(prompt)
        return BudgetVerdict(
            status="ACCEPT",
            reason="fits",
            profile="synthetic",
            model=self.model,
        )

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        return {
            "content": self.reply,
            "choices": [{"message": {"content": self.reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
        }


def _build_session(
    *,
    selected_rule_ids: tuple[str, ...],
    rows_by_source: dict[str, list[dict[str, Any]]],
    full_universe: bool = False,
):
    snapshot_rule_ids = (
        tuple(item.rule_id for item in load_luxian_0609_rule_contracts())
        if full_universe
        else selected_rule_ids
    )

    def reader(**kw: Any) -> SnapshotSourceRows:
        source_key = kw["source_key"]
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows_by_source.get(source_key, ()),
            truncated=False,
            limit_rows=50,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=snapshot_rule_ids,
        institute_id=COORDINATES[0],
        patient_id=COORDINATES[1],
        visit_id=COORDINATES[2],
        source_schema=None,
        created_at="2026-12-26T08:00:00+08:00",
        row_reader=reader,
    )


def _auto_material_state(rows: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    base_tables = (
        "consultation_record",
        "daily_course_record",
        "senior_course_record",
        "first_course_record",
        "discharge_record",
        "inpat_nondrug_order",
        "inpat_nondrug_order.exam_lab_order",
        "inpat_drug_order",
        "exam_master",
        "exam_item_report",
        "labtest_master",
        "labtest_item_report",
    )
    return {
        "binding": "synth-auto-02",
        "automatic_material": {
            "sources": {
                table: {"status": "available"}
                for table in (*base_tables, *rows.keys())
            }
        },
        "tables": rows,
    }


# ---------------------------------------------------------------------------
# 1. cjk_name 发送前脱敏缺口 & probe/generate 一致性
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_text", "identities", "keep_clinician"),
    [
        ("主治医师：李明患者姓名：牟甲乙；病情平稳。", ["牟甲乙"], "主治医师：李明"),
        ("记录医师：王敏患者牟甲乙，男，65岁，因咳嗽入院。", ["牟甲乙"], "记录医师：王敏"),
        ('{"患者姓名": "牟甲乙", "note": "复查胸部CT"}', ["牟甲乙"], None),
        ('{"patient_name": "牟甲乙", "exam": "胸部CT"}', ["牟甲乙"], None),
        ("受检者：牟甲乙；检查项目：胸部CT平扫。", ["牟甲乙"], None),
        ("患者姓名　牟甲乙；会诊对象：牟甲乙。", ["牟甲乙"], None),
        ("姓名=牟甲乙，今日复查血常规。", ["牟甲乙"], None),
        ("正文=牟甲乙，男，65岁，因发热入院。", ["牟甲乙"], None),
        ("12床牟甲乙，男，65岁，拟复查CT。", ["牟甲乙"], None),
        ("（牟甲乙，男，65岁）因胸闷入院。", ["牟甲乙"], None),
        ("牟甲乙/男/65岁，复查肺部CT。", ["牟甲乙"], None),
        ("牟甲乙　男　65岁，复查肺部CT。", ["牟甲乙"], None),
        ("牟甲乙男65岁，复查肺部CT。", ["牟甲乙"], None),
        ("患者牟甲乙目前一般情况可，无发热。", ["牟甲乙"], None),
        ("患者牟甲乙拒绝行增强CT检查。", ["牟甲乙"], None),
        ("患者牟甲乙的血培养结果已回。", ["牟甲乙"], None),
    ],
)
def test_cjk_name_redaction_and_probe_generate_consistency(
    raw_text: str,
    identities: list[str],
    keep_clinician: str | None,
):
    redacted = redact_luxian_0609_patient_privacy(raw_text, identity_values=identities)
    assert "牟甲乙" not in redacted
    assert "[患者姓名已脱敏]" in redacted
    if keep_clinician:
        assert keep_clinician in redacted
    assert_no_known_identity_in_model_request(redacted, identities)
    # 幂等
    assert redact_luxian_0609_patient_privacy(redacted, identity_values=identities) == redacted

    # probe_context_budget 与 generate 必须完全一致通过且不外泄原值
    delegate = _CaptureDelegate(reply='{"ok": true}')
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=identities)
    verdict = wrapped.probe_context_budget(raw_text)
    assert verdict is not None and verdict.status == "ACCEPT"
    asyncio.run(wrapped.generate(raw_text))
    assert delegate.probe_prompts == delegate.prompts
    assert "牟甲乙" not in delegate.prompts[0]


@pytest.mark.parametrize(
    "raw_text",
    [
        "拟为牟甲乙实施治疗，请知悉。",
        "患者牟甲乙丰，拟行检查。",
        "李四的记录。",
    ],
)
def test_unlabelled_or_substring_cjk_name_still_fail_closed_in_both_probe_and_generate(
    raw_text: str,
):
    identities = ["牟甲乙", "李四"]
    delegate = _CaptureDelegate()
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=identities)

    with pytest.raises(PatientPrivacyViolation):
        wrapped.probe_context_budget(raw_text)
    with pytest.raises(PatientPrivacyViolation):
        asyncio.run(wrapped.generate(raw_text))
    assert delegate.probe_prompts == []
    assert delegate.prompts == []


def test_scope_identity_lookup_triggers_before_fragmentation_on_labelled_sex_age():
    """exam_finding_analysis 等在切分逗号片段前以 identity_values=None 调用脱敏，
    “新建S章节:牟甲乙，性别：女，年龄：75岁。” 必须命中作用域身份并完成整句脱敏。"""
    text = "新建S章节:牟甲乙，性别：女，年龄：75岁。复查胸部CT提示肺炎吸收。"
    with luxian_0609_case_identity_scope(
        case_coordinates=COORDINATES,
        identity_provider=lambda: ("牟甲乙",),
    ):
        redacted = redact_luxian_0609_patient_privacy(text)
    assert "牟甲乙" not in redacted
    assert redacted.startswith("新建S章节:[患者姓名已脱敏]，性别：女，年龄：75岁。")


def test_ct_prompt_redacts_full_document_before_clause_filtering():
    """CT 长病程筛选丢弃文首患者介绍分句时，后续影像分句中的患者姓名仍必须已脱敏。"""
    filler = [
        ct_consistency.CourseClause(
            clause_id=f"C{idx}",
            document_ref="doc-1",
            text=f"第{idx}日查房记录：一般情况尚可，继续当前对症支持治疗。",
            document_position=1,
            source="daily_course_record",
            record_time="2026-12-20 09:00:00",
        )
        for idx in range(2, 46)
    ]
    clauses = (
        ct_consistency.CourseClause(
            clause_id="C1",
            document_ref="doc-1",
            text="患者牟甲乙，男，65岁，因咳嗽咳痰入院。",
            document_position=1,
            source="daily_course_record",
            record_time="2026-12-20 08:00:00",
        ),
        *filler,
        ct_consistency.CourseClause(
            clause_id="C46",
            document_ref="doc-1",
            text="牟甲乙今日行胸部CT平扫提示右肺下叶斑片影。",
            document_position=1,
            source="daily_course_record",
            record_time="2026-12-20 10:00:00",
        ),
    )
    review = ct_consistency.CtReviewInput(
        events=(),
        eligible_positions=(),
        clauses=clauses,
        initial_findings={},
        complete=True,
    )
    with luxian_0609_case_identity_scope(
        case_coordinates=COORDINATES,
        identity_provider=lambda: ("牟甲乙",),
    ):
        prompt = ct_consistency.build_ct_fact_prompt(review, full_context=False)
    assert "牟甲乙" not in prompt
    assert "[患者姓名已脱敏]今日行胸部CT平扫提示右肺下叶斑片影。" in prompt
    assert_no_known_identity_in_model_request(prompt, ("牟甲乙",))


def test_consultation_disposition_tail_clip_redacts_before_slicing():
    """会诊核验尾部截断前必须先整篇脱敏，避免截去文首患者介绍后尾部姓名残留。"""
    long_body = "患者牟甲乙，男，65岁。" + ("病情平稳，继续观察。" * 300) + "与牟甲乙沟通后暂缓检查。"
    with luxian_0609_case_identity_scope(
        case_coordinates=COORDINATES,
        identity_provider=lambda: ("牟甲乙",),
    ):
        _, tail = _redact_tail_clip(long_body, 120)
    assert "牟甲乙" not in tail
    assert "[患者姓名已脱敏]" in tail
    assert_no_known_identity_in_model_request(tail, ("牟甲乙",))


# ---------------------------------------------------------------------------
# 2. execution._family_outcome_decisions 保留 privacy_guard_blocked
# ---------------------------------------------------------------------------


def test_family_outcome_decisions_preserves_privacy_guard_blocked_not_executor_exception():
    rule_ids = ("LX0609-03-01-02", "LX0609-03-01-03", "LX0609-03-01-05")
    session = _build_session(selected_rule_ids=rule_ids, rows_by_source={})
    failure = FamilyExecutionFailure.create(
        executor_key="consultation_quality",
        selected_rule_ids=rule_ids,
        failure_kind="exception",
        reason_code="privacy_guard_blocked",
    )
    decisions = _family_outcome_decisions(failure, session.snapshot, set(rule_ids))
    assert len(decisions) == len(rule_ids)
    for decision in decisions:
        assert decision.reason_code == "privacy_guard_blocked"
        assert decision.reason_code != "executor_exception"


# ---------------------------------------------------------------------------
# 3. 会诊族隔离：03-01-05 / measure_check 隐私拦截绝不扩散为同族 executor_exception
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consultation_disposition_privacy_block_isolates_from_sibling_rules(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """03-01-05 触发隐私拦截时仅 03-01-05 落 privacy_guard_blocked，同族 03-01-02/03 正常完成。"""
    rule_ids = ("LX0609-03-01-02", "LX0609-03-01-03", DISPOSITION_RULE_ID)
    rows = {
        "consultation_record": [],
        "inpat_nondrug_order": [],
        "daily_course_record": [
            {
                "document_id": "doc-course-1",
                "record_time": "2026-12-20 10:00:00",
                "record_content": "拟为牟甲乙调整抗感染方案，病情平稳。",
            }
        ],
    }
    session = _build_session(selected_rule_ids=rule_ids, rows_by_source=rows)

    async def _raise_privacy(**kwargs: Any):
        raise PatientPrivacyViolation(
            "Patient identity remains in model request",
            identity_kind="cjk_name",
            match_layer="raw",
            request_field="request",
            stage="generate",
        )

    monkeypatch.setattr(consultation_ep, "verify_consultation_absence", _raise_privacy)
    delegate = _CaptureDelegate()
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=("牟甲乙",))

    with caplog.at_level(logging.WARNING), case_material_snapshot.activate(
        _auto_material_state(rows)
    ), material_review():
        result = await consultation_ep.execute_luxian_0609_native_consultation_episode_rules(
            rule_ids=rule_ids,
            institute_id=COORDINATES[0],
            patient_id=COORDINATES[1],
            visit_id=COORDINATES[2],
            source_schema=None,
            llm_client=wrapped,
            evidence_materials=session.materials,
            evidence_snapshot=session.snapshot,
            decision_rule_ids=rule_ids,
        )

    by_rule = {item.rule_id: item for item in result.decisions}
    assert set(by_rule) == set(rule_ids)
    assert by_rule[DISPOSITION_RULE_ID].reason_code == "privacy_guard_blocked"
    assert by_rule["LX0609-03-01-02"].reason_code != "executor_exception"
    assert by_rule["LX0609-03-01-02"].reason_code != "privacy_guard_blocked"
    assert by_rule["LX0609-03-01-03"].reason_code != "executor_exception"
    assert by_rule["LX0609-03-01-03"].reason_code != "privacy_guard_blocked"
    # 脱敏日志包含规则与阶段，绝不含患者姓名
    assert "LX0609-03-01-05" in caplog.text
    assert "consultation_disposition_rule" in caplog.text
    assert "牟甲乙" not in caplog.text


@pytest.mark.asyncio
async def test_consultation_measure_check_privacy_block_not_downgraded_to_data_gap():
    """check_consultation_measures 触发隐私拦截时返回 privacy_guard_blocked，不得降级为 failed/data_gap。"""
    class _StubRec:
        recommendation_ref = "R1"
        action_type = "medication"
        source_quote = "拟为牟甲乙加用抗生素"
        normalized_action = "加用抗生素"
        opinion_ref = "C1"

    class _StubCompleted:
        recommendation = _StubRec()
        declined_measures = ()

    class _StubCandidate:
        ref = "DO1"
        source_key = "inpat_drug_order"
        text = "头孢曲松"
        observed_time = SimpleNamespace(value=datetime(2026, 12, 20, 10, 0, 0))

    delegate = _CaptureDelegate()
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=("牟甲乙",))
    outcome = await check_consultation_measures(
        completed=(_StubCompleted(),),
        candidates=(_StubCandidate(),),
        allowed_refs={"R1": frozenset({"DO1"})},
        alias_by_ref={"DO1": "O1"},
        llm_client=wrapped,
    )
    assert outcome.state == "privacy_guard_blocked"
    assert delegate.prompts == []


# ---------------------------------------------------------------------------
# 4. 检查检验 / CT-MRI 族隔离：单点隐私拦截绝不扩散到同族其余规则
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exam_lab_unlinked_exam_privacy_block_isolates_to_060103(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """resolve_unlinked_exam_events_with_llm 触发隐私拦截仅阻断 06-01-03，常规检验与培养规则正常执行。"""
    rule_ids = ("LX0609-06-03-05", "LX0609-06-01-03", "LX0609-06-03-02")
    rows = {
        "inpat_nondrug_order": [],
        "inpat_nondrug_order.exam_lab_order": [],
        "exam_master": [],
        "exam_item_report": [],
        "labtest_master": [
            {
                "document_id": "lab-blood-1",
                "labtest_subject": "血常规",
                "report_datetime": "2026-12-20 10:00:00",
            }
        ],
        "labtest_item_report": [
            {
                "document_id": "lab-blood-item-1",
                "labtest_subject": "血常规",
                "item_name": "白细胞计数",
                "result": "6.2",
                "report_time": "2026-12-20 10:00:00",
            }
        ],
        "daily_course_record": [],
        "senior_course_record": [],
        "first_course_record": [],
        "discharge_record": [],
    }
    session = _build_session(selected_rule_ids=rule_ids, rows_by_source=rows)

    async def _raise_unlinked_privacy(ledger: Any, *, llm_client: Any = None):
        raise PatientPrivacyViolation(
            "Patient identity remains in model request",
            identity_kind="cjk_name",
            match_layer="raw",
            request_field="request",
            stage="generate",
        )

    monkeypatch.setattr(exam_lab, "resolve_unlinked_exam_events_with_llm", _raise_unlinked_privacy)
    delegate = _CaptureDelegate()
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=("牟甲乙",))

    with caplog.at_level(logging.WARNING):
        result = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=rule_ids,
            wrapper_rules=[{"rule_id": r} for r in rule_ids],
            evidence_payload=None,
            llm_client=wrapped,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=rule_ids,
        )

    by_rule = {item.rule_id: item for item in result.decisions}
    assert set(by_rule) == set(rule_ids)
    assert by_rule["LX0609-06-01-03"].reason_code == "privacy_guard_blocked"
    assert by_rule["LX0609-06-03-05"].reason_code not in {"executor_exception", "privacy_guard_blocked"}
    assert by_rule["LX0609-06-03-02"].reason_code not in {"executor_exception", "privacy_guard_blocked"}
    assert "resolve_unlinked_exam_events" in caplog.text
    assert "LX0609-06-01-03" in caplog.text
    assert "牟甲乙" not in caplog.text


@pytest.mark.asyncio
async def test_exam_lab_culture_linkage_privacy_block_isolates_to_060302(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """culture_order_linkage 触发隐私拦截仅阻断 06-03-02，常规检验与 CT 规则正常执行。"""
    rule_ids = ("LX0609-06-03-05", "LX0609-06-01-03", "LX0609-06-03-02")
    rows = {
        "inpat_nondrug_order": [],
        "inpat_nondrug_order.exam_lab_order": [],
        "exam_master": [],
        "exam_item_report": [],
        "labtest_master": [
            {
                "document_id": "lab-blood-1",
                "labtest_subject": "血常规",
                "report_datetime": "2026-12-20 10:00:00",
            }
        ],
        "labtest_item_report": [],
        "daily_course_record": [],
        "senior_course_record": [],
        "first_course_record": [],
        "discharge_record": [],
    }
    session = _build_session(selected_rule_ids=rule_ids, rows_by_source=rows)

    class _FakeCulturePlan:
        needs_model = True

    monkeypatch.setattr(exam_lab, "build_culture_linkage_plan", lambda ledger: _FakeCulturePlan())
    monkeypatch.setattr(exam_lab, "build_culture_linkage_prompt", lambda plan: "拟为牟甲乙核对培养")
    monkeypatch.setattr(exam_lab, "culture_linkage_response_format", lambda plan: {"type": "json_object"})

    delegate = _CaptureDelegate()
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=("牟甲乙",))

    with caplog.at_level(logging.WARNING):
        result = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=rule_ids,
            wrapper_rules=[{"rule_id": r} for r in rule_ids],
            evidence_payload=None,
            llm_client=wrapped,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=rule_ids,
        )

    by_rule = {item.rule_id: item for item in result.decisions}
    assert set(by_rule) == set(rule_ids)
    assert by_rule["LX0609-06-03-02"].reason_code == "privacy_guard_blocked"
    assert by_rule["LX0609-06-03-05"].reason_code not in {"executor_exception", "privacy_guard_blocked"}
    assert by_rule["LX0609-06-01-03"].reason_code not in {"executor_exception", "privacy_guard_blocked"}
    assert delegate.prompts == []
    assert "culture_order_linkage" in caplog.text
    assert "牟甲乙" not in caplog.text


@pytest.mark.asyncio
async def test_exam_lab_culture_absence_privacy_block_isolates_to_culture_rule(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """resolve_culture_trigger_absence 触发隐私拦截仅阻断 06-03-02，绝不扩散到 06-03-05/06-01-03。"""
    rule_ids = ("LX0609-06-03-05", "LX0609-06-01-03", "LX0609-06-03-02")
    rows = {
        "inpat_nondrug_order": [],
        "inpat_nondrug_order.exam_lab_order": [],
        "exam_master": [
            {
                "document_id": "ex-1",
                "exam_id": "EX1",
                "exam_type": "CT",
                "exam_name": "胸部CT平扫",
                "exam_time": "2026-12-20 09:00:00",
                "report_time": "2026-12-20 11:00:00",
                "exam_conclusion": "双肺未见明显异常。",
            }
        ],
        "exam_item_report": [],
        "labtest_master": [],
        "labtest_item_report": [],
        "daily_course_record": [
            {
                "document_id": "dc-1",
                "record_time": "2026-12-20 12:00:00",
                "record_content": "胸部CT未见明显异常，继续观察。",
            }
        ],
        "senior_course_record": [],
        "first_course_record": [],
        "discharge_record": [],
    }
    session = _build_session(selected_rule_ids=rule_ids, rows_by_source=rows)

    async def _raise_culture_absence_privacy(**kwargs: Any):
        raise PatientPrivacyViolation(
            "Patient identity remains in model request",
            identity_kind="cjk_name",
            match_layer="raw",
            request_field="request",
            stage="probe_context_budget",
        )

    monkeypatch.setattr(exam_lab, "resolve_culture_trigger_absence", _raise_culture_absence_privacy)
    delegate = _CaptureDelegate()
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=("牟甲乙",))

    with caplog.at_level(logging.WARNING), case_material_snapshot.activate(
        _auto_material_state(rows)
    ), material_review():
        result = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=rule_ids,
            wrapper_rules=[{"rule_id": r} for r in rule_ids],
            evidence_payload=None,
            llm_client=wrapped,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=rule_ids,
        )

    by_rule = {item.rule_id: item for item in result.decisions}
    assert set(by_rule) == set(rule_ids)
    assert by_rule["LX0609-06-03-02"].reason_code == "privacy_guard_blocked"
    assert by_rule["LX0609-06-03-05"].reason_code not in {"executor_exception", "privacy_guard_blocked"}
    assert by_rule["LX0609-06-01-03"].reason_code not in {"executor_exception", "privacy_guard_blocked"}
    assert "culture_trigger_absence" in caplog.text
    assert "牟甲乙" not in caplog.text


@pytest.mark.asyncio
async def test_exam_lab_scheme_b_absence_privacy_block_returns_privacy_guard_blocked_not_data_gap(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """exam_trigger_absence 触发隐私拦截时仅受影响 CT 规则落 privacy_guard_blocked（绝不落 data_gap/executor_exception）。"""
    from app.services.luxian_0609.exam_trigger_absence import ExamTriggerAbsenceResolution

    rule_ids = ("LX0609-06-03-05", "LX0609-06-01-03")
    rows = {
        "inpat_nondrug_order": [],
        "inpat_nondrug_order.exam_lab_order": [],
        "exam_master": [],
        "exam_item_report": [],
        "labtest_master": [
            {
                "document_id": "lab-blood-1",
                "labtest_subject": "血常规",
                "report_datetime": "2026-12-20 10:00:00",
            }
        ],
        "labtest_item_report": [],
        "daily_course_record": [
            {
                "document_id": "dc-1",
                "record_time": "2026-12-20 12:00:00",
                "record_content": "拟为牟甲乙调整方案，无影像检查。",
            }
        ],
        "senior_course_record": [],
        "first_course_record": [],
        "discharge_record": [],
    }
    session = _build_session(selected_rule_ids=rule_ids, rows_by_source=rows)

    async def _blocked_exam_absence(**kwargs: Any):
        return ExamTriggerAbsenceResolution(
            confirmed_absent=False,
            reason="llm_privacy_blocked",
            llm_call_count=0,
        )

    monkeypatch.setattr(exam_lab, "resolve_exam_trigger_absence", _blocked_exam_absence)
    delegate = _CaptureDelegate()
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=("牟甲乙",))

    with caplog.at_level(logging.WARNING), case_material_snapshot.activate(
        _auto_material_state(rows)
    ), material_review():
        result = await exam_lab.execute_luxian_0609_native_exam_lab_rules(
            rule_ids=rule_ids,
            wrapper_rules=[{"rule_id": r} for r in rule_ids],
            evidence_payload=None,
            llm_client=wrapped,
            evidence_snapshot=session.snapshot,
            evidence_materials=session.materials,
            decision_rule_ids=rule_ids,
        )

    by_rule = {item.rule_id: item for item in result.decisions}
    assert set(by_rule) == set(rule_ids)
    assert by_rule["LX0609-06-01-03"].reason_code == "privacy_guard_blocked"
    assert by_rule["LX0609-06-03-05"].reason_code not in {"executor_exception", "privacy_guard_blocked"}
    assert "exam_trigger_absence" in caplog.text
    assert "牟甲乙" not in caplog.text


def test_exam_token_budget_plan_events_isolates_privacy_blocked_event_via_binary_split(
    monkeypatch: pytest.MonkeyPatch,
):
    """exam_token_budget.plan_events 单事件探针命中隐私拦截时拆分隔离，干净事件仍被 ACCEPT。"""
    monkeypatch.setenv("LX0609_TOKEN_SPLIT_ENABLED", "true")
    monkeypatch.setenv("LLM_LOCAL_TOKEN_BUDGET_ENABLED", "true")

    rows_by_source = {
        "exam_master": (
            {
                "document_id": "ex-bad",
                "exam_id": "EX-BAD",
                "exam_type": "CT",
                "exam_name": "胸部CT平扫",
                "exam_time": "2026-12-20 08:00:00",
                "report_time": "2026-12-20 10:00:00",
                "exam_conclusion": "拟为牟甲乙复查胸部CT提示结节。",
            },
        ),
        "labtest_master": (
            {
                "document_id": "cult-clean",
                "test_type": "血培养",
                "report_time": "2026-12-20 11:00:00",
                "result": "血培养阴性，无细菌生长。",
            },
        ),
        "daily_course_record": (
            {
                "document_id": "course-1",
                "record_time": "2026-12-20 13:00:00",
                "record_content": "查房记录：一般情况可，已查看检查检验报告。",
            },
        ),
        "evaluation_context.horizon": ({"horizon_date": "2026-12-21"},),
    }
    projection = build_exam_lab_text_projection(rows_by_source=rows_by_source)
    delegate = _CaptureDelegate()
    wrapped = wrap_luxian_0609_llm_client(delegate, identity_values=("牟甲乙",))

    accepted, rejected = exam_token_budget.plan_events(
        projection,
        (("exam", 1), ("culture", 1)),
        ("LX0609-06-01-04", "LX0609-06-03-03"),
        wrapped,
        lambda current, rules: build_exam_lab_fact_prompt(
            selected_rule_ids=rules, projection=current
        ),
    )
    assert len(accepted) == 1
    assert tuple(accepted[0].event_positions.values()) == (1,)
    assert ("culture", 1) in accepted[0].event_positions
    assert len(rejected) == 1
    rejected_batch, verdict = rejected[0]
    assert ("exam", 1) in rejected_batch.event_positions
    assert verdict.status == "PRIVACY_BLOCKED"
    assert verdict.reason == "privacy_guard_blocked"
