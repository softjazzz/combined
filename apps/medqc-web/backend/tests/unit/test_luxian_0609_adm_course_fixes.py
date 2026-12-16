"""入院记录、首次病程与病程复制质控修复（P0/P1/P2）纯合成回归单测。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services.luxian_0609 import native_course_quality_execution as course
from app.services.luxian_0609.course_quality.copy_special_form_llm import (
    CopySpecialFormCandidate,
    validate_special_form_classification_payload,
)
from app.services.luxian_0609.course_quality.rule_018 import _lx018_prompt
from app.services.luxian_0609.course_quality.rule_077 import evaluate_rule_077
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_reducer import CustomerFinalState
from app.services.luxian_0609.evaluation_horizon import (
    EVALUATION_HORIZON_POLICY_DISABLED,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.llm_prompt_privacy import PatientPrivacyViolation
from app.services.luxian_0609.native_basic_timeliness import (
    execute_luxian_0609_native_basic_timeliness,
)
from app.services.luxian_0609.source_evidence_reader import SnapshotSourceRows


def _build_session(
    rows_by_source: dict[str, list[dict[str, Any]]],
    *,
    selected_rule_ids: tuple[str, ...],
    created_at: str = "2026-12-15T12:00:00+08:00",
    evaluation_as_of_date: str | None = "2026-09-25",
    evaluation_horizon_policy: str | None = None,
    evaluation_horizon_snapshot: dict[str, Any] | None = None,
    horizon_unavailable_reason: str | None = None,
):
    def reader(**kwargs):
        source_key = kwargs["source_key"]
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows_by_source.get(source_key, []),
            truncated=False,
            limit_rows=200,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=selected_rule_ids,
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VIS",
        source_schema=None,
        created_at=created_at,
        evaluation_as_of_date=evaluation_as_of_date,
        evaluation_horizon_policy=evaluation_horizon_policy,
        evaluation_horizon_snapshot=evaluation_horizon_snapshot,
        horizon_unavailable_reason=horizon_unavailable_reason,
        row_reader=reader,
    )


def _run_typed_basic(session, rule_ids: tuple[str, ...]):
    execution = execute_luxian_0609_native_basic_timeliness(
        rule_ids=rule_ids,
        evidence_payload={},
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VIS",
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        decision_rule_ids=rule_ids,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=rule_ids,
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    return execution, reduced


# ---------------------------------------------------------------------------
# 1. LX0609-01-01-01：缺失结构化 record_time 时采信合法正文初始落款（防修正诊断覆盖）
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_001_recovers_initial_body_record_time_when_amended_diagnosis_refreshed_record_datetime():
    session = _build_session(
        {
            "admission_record": [
                {
                    "document_id": "adm-amend-01",
                    "document_title": "入院记录",
                    "admission_datetime": "2026-09-10 11:58:26",
                    "record_time": None,
                    "record_datetime": "2026-09-17 09:29:19+08:00",
                    "submit_datetime": "2026-09-17 09:29:19",
                    "chief_complaint": "转移性右下腹痛1天",
                    "record_content": (
                        "主诉：转移性右下腹痛1天。\n"
                        "初步诊断：1.急性阑尾炎。\n"
                        "医师签名：主治甲  记录时间：2026年09月10日 14:22\n"
                        "修正诊断：1.急性阑尾炎伴腹膜炎  2026年09月17日"
                    ),
                }
            ],
        },
        selected_rule_ids=("LX0609-01-01-01",),
    )

    execution, reduced = _run_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert reduced[0].reason_code == "requirement_within_threshold"
    facts = dict(execution.customer_display_facts)["LX0609-01-01-01"]
    assert facts["observed_time"] == "2026-09-10 14:22:00"
    assert facts["timeliness_state"] == "within"


@pytest.mark.unit
def test_001_recovers_initial_body_record_time_when_secondary_save_matches_submit_datetime():
    session = _build_session(
        {
            "admission_record": [
                {
                    "document_id": "adm-resave-01",
                    "document_title": "入院记录",
                    "admission_datetime": "2026-09-10 10:00:00",
                    "record_time": None,
                    "record_datetime": "2026-09-15 16:00:00",
                    "submit_datetime": "2026-09-15 16:00:00",
                    "chief_complaint": "持续胸痛2小时",
                    "record_content": (
                        "主诉：持续胸痛2小时。\n"
                        "初步诊断：1.急性冠脉综合征。\n"
                        "记录时间：2026年09月10日 13:15"
                    ),
                }
            ],
        },
        selected_rule_ids=("LX0609-01-01-01",),
    )

    _, reduced = _run_typed_basic(session, ("LX0609-01-01-01",))
    assert reduced[0].final_state is CustomerFinalState.COMPLIANT
    assert reduced[0].reason_code == "requirement_within_threshold"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("row_overrides", "expected_state", "expected_reason"),
    [
        # 真实超时：初始落款也超过 24 小时，仍判违规
        (
            {
                "record_time": None,
                "record_datetime": "2026-09-17 09:29:19",
                "submit_datetime": "2026-09-17 09:29:19",
                "record_content": (
                    "主诉：腹痛1天。记录时间：2026年09月12日 14:22\n"
                    "修正诊断：急性阑尾炎 2026年09月17日"
                ),
            },
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
        ),
        # 无正文落款：按回退 record_datetime 判超时
        (
            {
                "record_time": None,
                "record_datetime": "2026-09-17 09:29:19",
                "submit_datetime": "2026-09-17 09:29:19",
                "record_content": "主诉：腹痛1天。初步诊断：急性阑尾炎。",
            },
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
        ),
        # 全部结构化时间缺失：不得仅凭正文落款伪造权威完成时间
        (
            {
                "record_time": None,
                "record_datetime": None,
                "submit_datetime": None,
                "record_content": "主诉：腹痛1天。记录时间：2026年09月10日 14:22",
            },
            CustomerFinalState.DATA_GAP,
            "authoritative_time_missing",
        ),
        # 正文初始落款早于入院时间：拒绝采信，维持原超时结论
        (
            {
                "record_time": None,
                "record_datetime": "2026-09-17 09:29:19",
                "submit_datetime": "2026-09-17 09:29:19",
                "record_content": (
                    "主诉：腹痛1天。记录时间：2026年09月09日 08:00\n"
                    "修正诊断：急性阑尾炎 2026年09月17日"
                ),
            },
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
        ),
        # 结构化 record_time 已明确存在且超时：绝不被正文更早时间覆盖
        (
            {
                "record_time": "2026-09-13 10:00:00",
                "record_datetime": "2026-09-13 10:00:00",
                "submit_datetime": "2026-09-17 09:29:19",
                "record_content": (
                    "主诉：腹痛1天。记录时间：2026年09月10日 14:22\n"
                    "修正诊断：急性阑尾炎 2026年09月17日"
                ),
            },
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
        ),
        # 修正前存在两个冲突的初始落款：拒绝猜测，维持原超时结论
        (
            {
                "record_time": None,
                "record_datetime": "2026-09-17 09:29:19",
                "submit_datetime": "2026-09-17 09:29:19",
                "record_content": (
                    "主诉：腹痛1天。记录时间：2026年09月10日 14:22\n"
                    "记录时间：2026年09月10日 16:00\n"
                    "修正诊断：急性阑尾炎 2026年09月17日"
                ),
            },
            CustomerFinalState.NON_COMPLIANT,
            "threshold_exceeded",
        ),
    ],
)
def test_001_initial_body_record_time_counterexamples_stay_protected(
    row_overrides: dict[str, Any],
    expected_state: CustomerFinalState,
    expected_reason: str,
):
    base_row = {
        "document_id": "adm-counter-01",
        "document_title": "入院记录",
        "admission_datetime": "2026-09-10 11:58:26",
        "chief_complaint": "转移性右下腹痛1天",
    }
    session = _build_session(
        {"admission_record": [{**base_row, **row_overrides}]},
        selected_rule_ids=("LX0609-01-01-01",),
    )

    _, reduced = _run_typed_basic(session, ("LX0609-01-01-01",))

    assert reduced[0].final_state is expected_state
    assert reduced[0].reason_code == expected_reason


# ---------------------------------------------------------------------------
# 2. LX0609-01-01-01 & LX0609-01-02-01：scene_uncertain 缺出院终点不阻断已有完结文书
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_001_and_002_evaluate_completed_documents_when_horizon_missing_due_to_scene_uncertain():
    rule_ids = ("LX0609-01-01-01", "LX0609-01-02-01", "LX0609-02-01-01", "LX0609-02-01-02")
    session = _build_session(
        {
            "inpat_registration": [{"admission_datetime": "2026-08-31 20:50:55"}],
            "admission_record": [
                {
                    "document_id": "adm-s24-syn",
                    "document_title": "入院记录",
                    "admission_datetime": "2026-08-31 20:50:55",
                    "record_time": "2026-08-31 21:34:40",
                    "chief_complaint": "外伤致左腕肿痛1小时",
                    "record_content": "主诉：外伤致左腕肿痛1小时。初步诊断：左桡骨远端骨折。",
                }
            ],
            "first_course_record": [
                {
                    "document_id": "fc-s24-syn",
                    "document_title": "首次病程记录",
                    "record_time": "2026-09-07 21:07:49",
                    "case_characteristic": "患者外伤致左腕肿痛畸形，X线提示桡骨远端粉碎性骨折。",
                }
            ],
            "discharge_record": [],
            "daily_course_record": [],
            "senior_course_record": [],
        },
        selected_rule_ids=rule_ids,
        created_at="2026-12-15T12:00:00+08:00",
        evaluation_as_of_date=None,
        evaluation_horizon_policy=EVALUATION_HORIZON_POLICY_DISABLED,
        horizon_unavailable_reason="authoritative_time_missing",
    )

    _, reduced = _run_typed_basic(session, rule_ids)
    by_rule = {item.rule_id: (item.final_state, item.reason_code) for item in reduced}

    assert by_rule["LX0609-01-01-01"] == (
        CustomerFinalState.COMPLIANT,
        "requirement_within_threshold",
    )
    assert by_rule["LX0609-01-02-01"] == (
        CustomerFinalState.NON_COMPLIANT,
        "threshold_exceeded",
    )
    # 需出院/在院终点的 48h/72h 查房规则仍严格阻断，不受影响。
    assert by_rule["LX0609-02-01-01"] == (
        CustomerFinalState.DATA_GAP,
        "authoritative_time_missing",
    )
    assert by_rule["LX0609-02-01-02"] == (
        CustomerFinalState.DATA_GAP,
        "authoritative_time_missing",
    )


@pytest.mark.unit
def test_001_and_002_keep_data_gap_when_target_missing_or_horizon_conflict():
    # 目标文书缺失 + 终点缺失 -> 仍必须 data_gap，绝不误判 non_compliant
    missing_session = _build_session(
        {
            "inpat_registration": [{"admission_datetime": "2026-08-31 20:50:55"}],
            "admission_record": [],
            "first_course_record": [],
            "discharge_record": [],
        },
        selected_rule_ids=("LX0609-01-01-01", "LX0609-01-02-01"),
        created_at="2026-12-15T12:00:00+08:00",
        evaluation_as_of_date=None,
        evaluation_horizon_policy=EVALUATION_HORIZON_POLICY_DISABLED,
        horizon_unavailable_reason="authoritative_time_missing",
    )
    _, reduced_missing = _run_typed_basic(
        missing_session, ("LX0609-01-01-01", "LX0609-01-02-01")
    )
    assert all(
        item.final_state is CustomerFinalState.DATA_GAP
        and item.reason_code == "authoritative_time_missing"
        for item in reduced_missing
    )

    # 终点时间冲突（出院早于入院等） -> 即使文书完整也必须阻断为 authoritative_time_conflict
    conflict_session = _build_session(
        {
            "inpat_registration": [{"admission_datetime": "2026-08-31 20:50:55"}],
            "admission_record": [
                {
                    "document_id": "adm-conflict",
                    "admission_datetime": "2026-08-31 20:50:55",
                    "record_time": "2026-08-31 21:30:00",
                    "chief_complaint": "外伤致左腕肿痛1小时",
                }
            ],
            "first_course_record": [
                {
                    "document_id": "fc-conflict",
                    "record_time": "2026-08-31 22:00:00",
                    "case_characteristic": "患者左腕肿痛畸形，拟行复位固定。",
                }
            ],
        },
        selected_rule_ids=("LX0609-01-01-01", "LX0609-01-02-01"),
        created_at="2026-12-15T12:00:00+08:00",
        evaluation_as_of_date=None,
        evaluation_horizon_policy=EVALUATION_HORIZON_POLICY_DISABLED,
        horizon_unavailable_reason="authoritative_time_conflict",
    )
    _, reduced_conflict = _run_typed_basic(
        conflict_session, ("LX0609-01-01-01", "LX0609-01-02-01")
    )
    assert all(
        item.final_state is CustomerFinalState.DATA_GAP
        and item.reason_code == "authoritative_time_conflict"
        for item in reduced_conflict
    )


# ---------------------------------------------------------------------------
# 3. LX0609-01-01-02：未限侧别主诊断不得因单次门诊彩超局部描述误判侧别冲突
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_018_prompt_distinguishes_unlateralized_primary_diagnosis_from_explicit_side_conflict():
    prompt = _lx018_prompt(context="主诉：左下腹痛1天；第一诊断：输尿管结石伴有积水和感染")

    assert "受控第一诊断本身未限定侧别" in prompt
    assert "不得仅凭现病史中单次院外或门诊辅助检查" in prompt
    assert "左侧腹股沟斜疝" in prompt
    assert "laterality_relation应判not_applicable" in prompt


# ---------------------------------------------------------------------------
# 4. LX0609-01-02-02：无初步诊断主诊断时兼容唯一无冲突的入院诊断主诊断
# ---------------------------------------------------------------------------


class _Rule077StubLLM:
    def __init__(self, payload: dict[str, str]):
        self.payload = payload
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **_kwargs):
        self.prompts.append(prompt)
        return {
            "choices": [
                {"message": {"content": json.dumps(self.payload, ensure_ascii=False)}}
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
            "_api_time": 0.05,
        }


@pytest.mark.asyncio
async def test_077_falls_back_to_unique_admission_main_diagnosis_when_preliminary_rows_are_non_main():
    session = _build_session(
        {
            "first_course_record": [
                {
                    "document_id": "fc-adm-main-01",
                    "document_title": "首次病程记录",
                    "record_time": "2026-10-08 14:52:49",
                    "case_characteristic": "患者近1月反复乏力，血常规示三系减少。",
                    "diagnose_based_on": "1.全血细胞减少：MDS？其他？",
                    "differential_diagnosis": "诊断明确，无需鉴别。",
                }
            ],
            "first_course_record_diagnosis": [
                {
                    "document_id": "fc-adm-main-01",
                    "diagnosis_type": "入院诊断",
                    "diagnosis_main": "是",
                    "diagnosis_name": "全血细胞减少",
                },
                {
                    "document_id": "fc-adm-main-01",
                    "diagnosis_type": "初步诊断",
                    "diagnosis_main": "否",
                    "diagnosis_name": "便秘",
                },
                {
                    "document_id": "fc-adm-main-01",
                    "diagnosis_type": "初步诊断",
                    "diagnosis_main": "否",
                    "diagnosis_name": "缺铁性贫血",
                },
            ],
        },
        selected_rule_ids=("LX0609-01-02-02",),
    )
    client = _Rule077StubLLM(
        {
            "relation_state": "unrelated",
            "rationale_code": "no_related_item",
            "medical_analysis": "第一诊断全血细胞减少病因未明，仅写诊断明确无需鉴别，未围绕该核心临床问题列出任何鉴别诊断。",
            "evidence_id": "p01",
        }
    )

    execution = await evaluate_rule_077(
        snapshot=session.snapshot,
        materials=session.materials,
        llm_client=client,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=(execution.decision,),
        expected_rule_ids=("LX0609-01-02-02",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]

    assert len(client.prompts) == 1
    assert "第一诊断：全血细胞减少" in client.prompts[0]
    assert "未列出任何具体备选疾病" in client.prompts[0]
    assert "不得将“诊断依据”或病史中的待排线索视作已写出的鉴别诊断" in client.prompts[0]
    assert reduced.final_state is CustomerFinalState.NON_COMPLIANT
    assert reduced.reason_code == "requirement_violated"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "diagnosis_rows",
    [
        # 初步诊断主诊断与入院诊断主诊断冲突 -> 严格 fail-closed
        [
            {
                "document_id": "fc-conflict-01",
                "diagnosis_type": "初步诊断",
                "diagnosis_main": "是",
                "diagnosis_name": "肿瘤性贫血",
            },
            {
                "document_id": "fc-conflict-01",
                "diagnosis_type": "入院诊断",
                "diagnosis_main": "是",
                "diagnosis_name": "全血细胞减少",
            },
        ],
        # 入院诊断主诊断与初步诊断显式第1顺位冲突 -> 严格 fail-closed
        [
            {
                "document_id": "fc-conflict-01",
                "diagnosis_type": "入院诊断",
                "diagnosis_main": "是",
                "diagnosis_name": "全血细胞减少",
            },
            {
                "document_id": "fc-conflict-01",
                "diagnosis_type": "初步诊断",
                "diagnosis_main": "否",
                "diagnosis_no": "1",
                "diagnosis_name": "缺铁性贫血",
            },
        ],
        # 两条入院诊断主诊断互相冲突 -> 严格 fail-closed
        [
            {
                "document_id": "fc-conflict-01",
                "diagnosis_type": "入院诊断",
                "diagnosis_main": "是",
                "diagnosis_name": "全血细胞减少",
            },
            {
                "document_id": "fc-conflict-01",
                "diagnosis_type": "入院诊断",
                "diagnosis_main": "是",
                "diagnosis_name": "急性白血病",
            },
        ],
    ],
)
async def test_077_conflicting_main_diagnoses_fail_closed_without_llm(
    diagnosis_rows: list[dict[str, Any]],
):
    session = _build_session(
        {
            "first_course_record": [
                {
                    "document_id": "fc-conflict-01",
                    "document_title": "首次病程记录",
                    "record_time": "2026-10-08 14:52:49",
                    "differential_diagnosis": "诊断明确，无需鉴别。",
                }
            ],
            "first_course_record_diagnosis": diagnosis_rows,
        },
        selected_rule_ids=("LX0609-01-02-02",),
    )

    class _NeverCalledLLM:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("冲突主诊断不得调用 LLM")

    execution = await evaluate_rule_077(
        snapshot=session.snapshot,
        materials=session.materials,
        llm_client=_NeverCalledLLM(),
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=(execution.decision,),
        expected_rule_ids=("LX0609-01-02-02",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]

    assert execution.llm_call_count == 0
    assert reduced.final_state is CustomerFinalState.DATA_GAP
    assert reduced.reason_code == "linkage_unresolved"


# ---------------------------------------------------------------------------
# 5. LX0609-12-01-02：结构化快路径零调用 + 兜底 LLM 排除专项表单及硬边界
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_017_canonical_daily_title_fast_path_never_calls_llm():
    copied = "今日查房，患者生命体征平稳，双肺呼吸音粗，继续当前抗感染与对症支持治疗并观察。"
    session = _build_session(
        {
            "daily_course_record": [
                {
                    "document_id": "daily-1",
                    "document_title": "日常病程记录",
                    "record_time": "2026-08-01 09:00:00",
                    "record_content": copied,
                },
                {
                    "document_id": "daily-2",
                    "document_title": "日常病程记录",
                    "record_time": "2026-08-02 09:00:00",
                    "record_content": copied,
                },
            ],
            "senior_course_record": [],
        },
        selected_rule_ids=("LX0609-12-01-02",),
    )

    class _NeverCalledLLM:
        async def generate(self, *_args, **_kwargs):
            raise AssertionError("标准标题日常病程记录快路径不得调用 LLM")

    result = await course.execute_luxian_0609_native_course_quality_rules(
        rule_ids=("LX0609-12-01-02",),
        wrapper_rules=[{"rule_id": "LX0609-12-01-02", "custom_prompt": "unused"}],
        evidence_payload={},
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VIS",
        llm_client=_NeverCalledLLM(),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        decision_rule_ids=("LX0609-12-01-02",),
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions,
        expected_rule_ids=("LX0609-12-01-02",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]

    assert result.llm_call_count == 0
    assert reduced.final_state is CustomerFinalState.NON_COMPLIANT
    assert reduced.reason_code == "threshold_exceeded"


@pytest.mark.asyncio
async def test_017_llm_excludes_special_procedure_forms_and_switches_evidence_to_ordinary_or_compliant():
    bronch_template = (
        "床旁电子纤支镜检查及肺泡灌洗操作经过：局部麻醉后进镜，见双侧支气管黏膜充血水肿，"
        "予生理盐水分次灌洗并吸净痰液，操作顺利，术中生命体征平稳，安返观察。"
    )
    ordinary_a = "今日查房，患者体温正常，咳嗽咳痰明显减轻，血常规白细胞下降，拟继续当前治疗方案。"
    ordinary_b = "复查胸部影像示右下肺渗出较前吸收，改口服序贯抗感染，指导呼吸康复锻炼并准备出院。"

    session = _build_session(
        {
            "daily_course_record": [
                {
                    "document_id": "spec-1",
                    "document_title": "纤支镜检查及肺泡灌洗记录",
                    "record_time": "2026-08-01 14:00:00",
                    "record_content": bronch_template,
                },
                {
                    "document_id": "spec-2",
                    "document_title": "纤维支气管镜检查及肺灌洗记录",
                    "record_time": "2026-08-05 14:00:00",
                    "record_content": bronch_template,
                },
                {
                    "document_id": "ord-1",
                    "document_title": "日常病程记录",
                    "record_time": "2026-08-02 09:00:00",
                    "record_content": ordinary_a,
                },
                {
                    "document_id": "ord-2",
                    "document_title": "日常病程记录",
                    "record_time": "2026-08-06 09:00:00",
                    "record_content": ordinary_b,
                },
            ],
            "senior_course_record": [],
        },
        selected_rule_ids=("LX0609-12-01-02",),
    )

    class _SpecialFormLLM:
        def __init__(self):
            self.calls = 0

        async def generate(self, prompt: str, **_kwargs):
            self.calls += 1
            # 确认标准标题日常病程记录未被送入模型
            assert "复查胸部影像示右下肺渗出较前吸收" not in prompt
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "results": [
                                        {
                                            "doc_id": "D1",
                                            "form_kind": "special_form_record",
                                            "evidence_quote": "纤支镜检查及肺泡灌洗记录",
                                        },
                                        {
                                            "doc_id": "D2",
                                            "form_kind": "special_form_record",
                                            "evidence_quote": "纤维支气管镜检查及肺灌洗记录",
                                        },
                                    ]
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
                "_api_time": 0.12,
            }

    client = _SpecialFormLLM()
    result = await course.execute_luxian_0609_native_course_quality_rules(
        rule_ids=("LX0609-12-01-02",),
        wrapper_rules=[{"rule_id": "LX0609-12-01-02", "custom_prompt": "unused"}],
        evidence_payload={},
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VIS",
        llm_client=client,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        decision_rule_ids=("LX0609-12-01-02",),
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions,
        expected_rule_ids=("LX0609-12-01-02",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]

    assert client.calls == 1
    assert result.llm_call_count == 1
    assert result.total_tokens == 150
    assert reduced.final_state is CustomerFinalState.COMPLIANT
    assert reduced.reason_code == "requirement_within_threshold"
    facts = dict(result.customer_display_facts)["LX0609-12-01-02"]
    assert facts["copy_document_record_times"] == [
        "2026-08-02 09:00:00",
        "2026-08-06 09:00:00",
    ]


@pytest.mark.asyncio
async def test_017_llm_excludes_special_form_and_preserves_true_ordinary_copy_evidence():
    crit_template = (
        "危急值报告：血小板计数 28×10^9/L，立即核实标本并复查血常规，密切观察皮肤黏膜出血征象，必要时申请输注血小板。"
    )
    copied_senior = (
        "今日主任医师查房，患者神志清楚，生命体征平稳，双肺呼吸音清，腹软无压痛，继续当前治疗方案并定期复查血常规。"
    )
    session = _build_session(
        {
            "daily_course_record": [
                {
                    "document_id": "cv-1",
                    "document_title": "危急值记录",
                    "record_time": "2026-08-01 09:00:00",
                    "record_content": crit_template,
                },
                {
                    "document_id": "cv-2",
                    "document_title": "危急值记录",
                    "record_time": "2026-08-02 09:00:00",
                    "record_content": crit_template,
                },
            ],
            "senior_course_record": [
                {
                    "document_id": "sr-1",
                    "document_title": "主任医师查房记录",
                    "record_time": "2026-08-03 10:00:00",
                    "record_content": copied_senior,
                },
                {
                    "document_id": "sr-2",
                    "document_title": "主治医师查房记录",
                    "record_time": "2026-08-04 10:00:00",
                    "record_content": copied_senior,
                },
            ],
        },
        selected_rule_ids=("LX0609-12-01-02",),
    )

    class _SpecialFormLLM:
        async def generate(self, _prompt: str, **_kwargs):
            return {
                "content": json.dumps(
                    {
                        "results": [
                            {
                                "doc_id": "D1",
                                "form_kind": "special_form_record",
                                "evidence_quote": "危急值记录",
                            },
                            {
                                "doc_id": "D2",
                                "form_kind": "special_form_record",
                                "evidence_quote": "危急值记录",
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                "usage": {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
            }

    result = await course.execute_luxian_0609_native_course_quality_rules(
        rule_ids=("LX0609-12-01-02",),
        wrapper_rules=[{"rule_id": "LX0609-12-01-02", "custom_prompt": "unused"}],
        evidence_payload={},
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VIS",
        llm_client=_SpecialFormLLM(),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        decision_rule_ids=("LX0609-12-01-02",),
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=result.decisions,
        expected_rule_ids=("LX0609-12-01-02",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]

    assert reduced.final_state is CustomerFinalState.NON_COMPLIANT
    assert reduced.reason_code == "threshold_exceeded"
    facts = dict(result.customer_display_facts)["LX0609-12-01-02"]
    assert facts["copy_document_sources"] == [
        "senior_course_record",
        "senior_course_record",
    ]
    assert facts["copy_document_record_times"] == [
        "2026-08-03 10:00:00",
        "2026-08-04 10:00:00",
    ]


@pytest.mark.unit
def test_017_special_form_validator_enforces_canonical_title_and_verbatim_quote_boundaries():
    chunk = (
        CopySpecialFormCandidate(
            slot_id="D1",
            row_index=0,
            raw_title="日常病程记录",
            raw_body="今日查房，患者生命体征平稳。",
            redacted_title="日常病程记录",
            redacted_body="今日查房，患者生命体征平稳。",
        ),
        CopySpecialFormCandidate(
            slot_id="D2",
            row_index=1,
            raw_title="纤支镜检查记录",
            raw_body="纤支镜下吸痰灌洗顺利。",
            redacted_title="纤支镜检查记录",
            redacted_body="纤支镜下吸痰灌洗顺利。",
        ),
        CopySpecialFormCandidate(
            slot_id="D3",
            row_index=2,
            raw_title="危急值记录",
            raw_body="血钾 2.4 mmol/L，立即补钾复查。",
            redacted_title="危急值记录",
            redacted_body="血钾 2.4 mmol/L，立即补钾复查。",
        ),
        CopySpecialFormCandidate(
            slot_id="D4",
            row_index=3,
            raw_title="特殊操作记录",
            raw_body="床旁中心静脉置管顺利。",
            redacted_title="特殊操作记录",
            redacted_body="床旁中心静脉置管顺利。",
        ),
    )
    payload = {
        "results": [
            # 标准标题“日常病程记录”绝不允许被模型排除
            {"doc_id": "D1", "form_kind": "special_form_record", "evidence_quote": "日常病程记录"},
            # 幻觉 quote（原文中不存在）必须拒绝排除
            {"doc_id": "D2", "form_kind": "special_form_record", "evidence_quote": "胃肠镜检查报告"},
            # 原文逐字命中 >= 3 字 -> 允许排除
            {"doc_id": "D3", "form_kind": "special_form_record", "evidence_quote": "危急值记录"},
            # 重复槽位冲突 -> 必须 fail-closed 保留
            {"doc_id": "D4", "form_kind": "special_form_record", "evidence_quote": "中心静脉置管"},
            {"doc_id": "D4", "form_kind": "ordinary_course_record", "evidence_quote": ""},
        ]
    }
    excluded = validate_special_form_classification_payload(chunk, payload)
    assert excluded == frozenset({2})


@pytest.mark.asyncio
async def test_017_without_llm_or_on_privacy_violation_behaves_deterministically():
    bronch = (
        "床旁电子纤支镜检查及肺泡灌洗操作经过：局部麻醉后进镜，见双侧支气管黏膜充血水肿，"
        "予生理盐水分次灌洗并吸净痰液，操作顺利，术中生命体征平稳，安返观察。"
    )
    session = _build_session(
        {
            "daily_course_record": [
                {
                    "document_id": "sp-1",
                    "document_title": "纤支镜检查及肺泡灌洗记录",
                    "record_time": "2026-08-01 14:00:00",
                    "record_content": bronch,
                },
                {
                    "document_id": "sp-2",
                    "document_title": "纤支镜检查及肺泡灌洗记录",
                    "record_time": "2026-08-05 14:00:00",
                    "record_content": bronch,
                },
            ],
            "senior_course_record": [],
        },
        selected_rule_ids=("LX0609-12-01-02",),
    )

    # 无 llm_client 时 fail-closed 兼容旧行为，不报技术错误
    no_llm_result = await course.execute_luxian_0609_native_course_quality_rules(
        rule_ids=("LX0609-12-01-02",),
        wrapper_rules=[{"rule_id": "LX0609-12-01-02", "custom_prompt": "unused"}],
        evidence_payload={},
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VIS",
        llm_client=None,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        decision_rule_ids=("LX0609-12-01-02",),
    )
    reduced_no_llm = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=no_llm_result.decisions,
        expected_rule_ids=("LX0609-12-01-02",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced_no_llm.final_state is CustomerFinalState.NON_COMPLIANT
    assert no_llm_result.llm_call_count == 0

    # 隐私阻断异常必须返回受控 technical_error (privacy_guard_blocked)
    class _PrivacyBlockedLLM:
        async def generate(self, *_args, **_kwargs):
            raise PatientPrivacyViolation("synthetic privacy block")

    blocked_result = await course.execute_luxian_0609_native_course_quality_rules(
        rule_ids=("LX0609-12-01-02",),
        wrapper_rules=[{"rule_id": "LX0609-12-01-02", "custom_prompt": "unused"}],
        evidence_payload={},
        institute_id="SYN-INST",
        patient_id="SYN-PAT",
        visit_id="SYN-VIS",
        llm_client=_PrivacyBlockedLLM(),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        decision_rule_ids=("LX0609-12-01-02",),
    )
    reduced_blocked = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=blocked_result.decisions,
        expected_rule_ids=("LX0609-12-01-02",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced_blocked.final_state is CustomerFinalState.TECHNICAL_ERROR
    assert reduced_blocked.reason_code == "privacy_guard_blocked"
