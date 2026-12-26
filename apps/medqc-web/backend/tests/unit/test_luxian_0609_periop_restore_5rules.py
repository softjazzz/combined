"""MEDQC-7-RULES-RESTORE-01 围术期 5 条规则修复专项回归测试。

覆盖：
1. LX0609-04-01-03：混合多台手术单台关联保护、四级手术锚定急诊豁免、拟邀请/建议会诊与实际参与区分、evaluation_unknown 展示事实自洽。
2. LX0609-04-01-04：放宽术前主刀查房补证（含 senior_course_record / daily_course_record，保留纯签名与拟查看护栏）、空 document_id 退回 data_gap。
3. LX0609-04-01-05：区分医生漏填与未同步结构化列、v2_schema 白名单结构子字段提取、空 document_id 退回 data_gap。
4. LX0609-04-05-01：postsurg_firstcourse_record 计入 D+1..D+3 覆盖、术者查房可选 LLM 语义复核、postop_first_error 与三源 permits_absence 完备性护栏。
5. LX0609-04-05-02：联合核查 senior_course_record + daily_course_record、上级医师职称与实际查房 LLM 语义核验、双源 permits_absence 完备性护栏。
"""

from __future__ import annotations

import json
from typing import Any, Mapping

import pytest

from app.services.luxian_0609 import native_mdt_execution
from app.services.luxian_0609.canonical_result_finalizer import (
    finalize_luxian_0609_reduced_customer_result,
)
from app.services.luxian_0609.course_body_fact_extraction import (
    SCHEMA_VERSION,
    SURGEON_ROUND_SCHEMA_VERSION,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.decision_model import (
    ApplicabilityState,
    EvidenceState,
    QcDirection,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    SnapshotSourceRows,
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609.native_preop_content_execution import (
    RULE_FIELDS,
    evaluate_preop_content_rules,
)
from app.services.luxian_0609.rule_contracts import load_luxian_0609_rule_contracts
from app.services.luxian_0609.source_evidence_reader import SourceEvidenceUnavailable


# ---------------------------------------------------------------------------
# 1. LX0609-04-01-03 (MDT)
# ---------------------------------------------------------------------------


class _MdtMockLLM:
    def __init__(self, state: str = "present", *, emergency_quote: str = "") -> None:
        self.state = state
        self.emergency_quote = emergency_quote
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        if "本次住院的这次手术属于急诊" in prompt:
            payload = (
                {"state": "emergency", "quote": self.emergency_quote}
                if self.emergency_quote
                else {"state": "not_emergency", "quote": ""}
            )
        else:
            payload = {"state": self.state, "confidence": 0.9}
        return {
            "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 10, "total_tokens": 90},
        }


def _mdt_session(rows_by_source: Mapping[str, list[dict[str, Any]]]):
    def read(**kwargs: Any):
        source_key = kwargs["source_key"]
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows_by_source.get(source_key, []),
            truncated=False,
            limit_rows=50,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=("LX0609-04-01-03",),
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-07-17T18:00:00+08:00",
        row_reader=read,
    )


def _surgery_row(
    *,
    document_id: str,
    begin_time: str,
    level: str,
    name: str,
    content: str = "",
) -> dict[str, Any]:
    return {
        "document_id": document_id,
        "surgery_name": name,
        "surgical_level": level,
        "surgery_begin_time": begin_time,
        "record_time": begin_time,
        "record_content": content or f"本次已实施{name}，手术级别：{level}。",
    }


@pytest.mark.asyncio
async def test_04_01_03_earlier_non_level4_discussion_is_not_borrowed_for_level4() -> None:
    session = _mdt_session(
        {
            "surgery_record": [
                _surgery_row(
                    document_id="S-L2",
                    begin_time="2026-01-02 09:00:00+08:00",
                    level="二级",
                    name="腹腔镜阑尾切除术",
                ),
                _surgery_row(
                    document_id="S-L4",
                    begin_time="2026-01-05 09:00:00+08:00",
                    level="四级",
                    name="开颅血肿清除术",
                ),
            ],
            "presurg_discussion": [
                {
                    "document_id": "D-L2",
                    "record_time": "2026-01-01 15:00:00",
                    "discuss_staff": "普外科甲主任医师、麻醉科乙主任医师",
                    "record_content": "拟行腹腔镜阑尾切除术术前讨论。",
                }
            ],
        }
    )
    llm = _MdtMockLLM("present")
    execution = await native_mdt_execution.execute_luxian_0609_native_mdt_rule(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        llm_client=llm,
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=("LX0609-04-01-03",),
    )
    assert execution.decisions[0].qc_direction is QcDirection.DEFECT
    assert execution.decisions[0].reason_code == "requirement_violated"
    assert llm.prompts == []


@pytest.mark.asyncio
async def test_04_01_03_unanchored_discussion_before_earlier_non_level4_degrades_to_data_gap() -> None:
    session = _mdt_session(
        {
            "surgery_record": [
                _surgery_row(
                    document_id="S-L2",
                    begin_time="2026-01-02 09:00:00+08:00",
                    level="二级",
                    name="腹腔镜阑尾切除术",
                ),
                _surgery_row(
                    document_id="S-L4",
                    begin_time="2026-01-05 09:00:00+08:00",
                    level="四级",
                    name="开颅血肿清除术",
                ),
            ],
            "presurg_discussion": [
                {
                    "document_id": "D-UNANCHORED",
                    "record_time": "2026-01-01 15:00:00",
                    "discuss_staff": "普外科甲主任医师、麻醉科乙主任医师",
                    "record_content": "术前讨论记录，未写明具体术式。",
                }
            ],
        }
    )
    llm = _MdtMockLLM("present")
    execution = await native_mdt_execution.execute_luxian_0609_native_mdt_rule(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        llm_client=llm,
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=("LX0609-04-01-03",),
    )
    assert execution.decisions[0].evidence_state is EvidenceState.DATA_GAP
    assert execution.decisions[0].reason_code == "association_failed"
    assert llm.prompts == []


@pytest.mark.asyncio
async def test_04_01_03_discussion_in_level4_window_after_earlier_non_level4_is_admitted() -> None:
    session = _mdt_session(
        {
            "surgery_record": [
                _surgery_row(
                    document_id="S-L2",
                    begin_time="2026-01-02 09:00:00+08:00",
                    level="二级",
                    name="腹腔镜阑尾切除术",
                ),
                _surgery_row(
                    document_id="S-L4",
                    begin_time="2026-01-05 09:00:00+08:00",
                    level="四级",
                    name="开颅血肿清除术",
                ),
            ],
            "presurg_discussion": [
                {
                    "document_id": "D-L4",
                    "record_time": "2026-01-04 14:00:00",
                    "discuss_staff": "神经外科甲主任医师、麻醉科乙主任医师",
                    "record_content": "术前多学科讨论。",
                }
            ],
        }
    )
    llm = _MdtMockLLM("present")
    execution = await native_mdt_execution.execute_luxian_0609_native_mdt_rule(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        llm_client=llm,
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=("LX0609-04-01-03",),
    )
    assert execution.decisions[0].qc_direction is QcDirection.SATISFIED
    assert len(llm.prompts) == 1
    assert "建议请多学科会诊" in llm.prompts[0]
    assert "计划行MDT" in llm.prompts[0]
    assert "麻醉科算独立科室" in llm.prompts[0]


@pytest.mark.asyncio
async def test_04_01_03_unrelated_emergency_non_level4_cannot_exempt_elective_level4() -> None:
    session = _mdt_session(
        {
            "surgery_record": [
                _surgery_row(
                    document_id="S-L2-EMERG",
                    begin_time="2026-01-02 09:00:00+08:00",
                    level="二级",
                    name="急诊清创缝合术",
                    content="今日急诊抢救，行急诊清创缝合术。",
                ),
                _surgery_row(
                    document_id="S-L4-ELECTIVE",
                    begin_time="2026-01-05 09:00:00+08:00",
                    level="四级",
                    name="择期开颅肿瘤切除术",
                    content="择期行开颅肿瘤切除术。",
                ),
            ],
            "presurg_summary": [
                {
                    "document_id": "SUM-L2-EMERG",
                    "record_time": "2026-01-02 08:30:00",
                    "record_content": "拟行急诊清创缝合术，今日急诊抢救。",
                }
            ],
            "presurg_discussion": [],
        }
    )
    llm = _MdtMockLLM("absent", emergency_quote="今日急诊抢救")
    execution = await native_mdt_execution.execute_luxian_0609_native_mdt_rule(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        llm_client=llm,
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=("LX0609-04-01-03",),
    )
    assert execution.decisions[0].qc_direction is QcDirection.DEFECT
    assert execution.decisions[0].reason_code == "requirement_violated"
    assert llm.prompts == []


@pytest.mark.asyncio
async def test_04_01_03_evaluation_unknown_keeps_consistent_mdt_discussion_state() -> None:
    session = _mdt_session(
        {
            "surgery_record": [
                _surgery_row(
                    document_id="S-L4",
                    begin_time="2026-01-05 09:00:00+08:00",
                    level="四级",
                    name="开颅肿瘤切除术",
                )
            ],
            "presurg_discussion": [
                {
                    "document_id": "D-UNK",
                    "record_time": "2026-01-04 14:00:00",
                    "discuss_staff": "相关科室专家参与讨论（字迹不清）",
                }
            ],
        }
    )
    execution = await native_mdt_execution.execute_luxian_0609_native_mdt_rule(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        llm_client=_MdtMockLLM("unknown"),
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=("LX0609-04-01-03",),
    )
    facts = dict(execution.customer_display_facts)["LX0609-04-01-03"]
    assert facts["mdt_discussion_state"] == "unknown"
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-04-01-03",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    final = finalize_luxian_0609_reduced_customer_result(
        decision=reduced,
        raw_customer_display_facts=facts,
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    assert final["status"] == "uncertain"
    assert final["customer_display_facts"]["mdt_discussion_state"] == "unknown"


# ---------------------------------------------------------------------------
# 2 & 3. LX0609-04-01-04 & LX0609-04-01-05 (Preop Content)
# ---------------------------------------------------------------------------


class _PreopMockLLM:
    def __init__(self, documents_payload: list[dict[str, Any]]) -> None:
        self.payload = json.dumps({"documents": documents_payload}, ensure_ascii=False)
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        return {"content": self.payload, "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}}


def _preop_session(
    *,
    rule_ids: tuple[str, ...],
    rows_by_source: Mapping[str, list[dict[str, Any]]],
    additional_sources: tuple[str, ...] = (),
):
    def read(**kwargs: Any):
        source_key = kwargs["source_key"]
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows_by_source.get(source_key, []),
            truncated=False,
            limit_rows=50,
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-09-20T00:00:00+08:00",
        row_reader=read,
        additional_source_keys=additional_sources,
    )


def _missing_fact() -> dict[str, Any]:
    return {"state": "missing", "quote": None, "reviewed_all_sections": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_key", "round_row", "expected_satisfied"),
    (
        (
            "senior_course_record",
            {
                "document_id": "SR-1",
                "document_title": "主任医师查房记录",
                "record_time": "2026-01-01 16:00:00",
                "author_name": "李明",
                "record_content": "术前查看患者，生命体征平稳，完善术前准备，告知手术风险。",
            },
            True,
        ),
        (
            "daily_course_record",
            {
                "document_id": "DR-1",
                "document_title": "日常病程记录",
                "record_time": "2026-01-01 17:00:00",
                "author_name": "赵医生",
                "record_content": "今日主刀医师李明术前床旁查看患者，查体切口区皮肤完好，嘱明日手术。",
            },
            True,
        ),
        (
            "daily_course_record",
            {
                "document_id": "DR-BARE-SIG",
                "document_title": "日常病程记录",
                "record_time": "2026-01-01 17:00:00",
                "author_name": "李明",
                "record_content": "医师签名：李明",
            },
            False,
        ),
        (
            "senior_course_record",
            {
                "document_id": "SR-PLANNED",
                "document_title": "术前主刀医师查房记录",
                "record_time": "2026-01-01 17:00:00",
                "author_name": "李明",
                "record_content": "拟术前查看患者，待完善术前谈话。",
            },
            False,
        ),
    ),
)
async def test_04_01_04_broadened_preop_surgeon_round_with_safety_guards(
    source_key: str,
    round_row: dict[str, Any],
    expected_satisfied: bool,
) -> None:
    summary_text = "术前小结：拟行腹腔镜胆囊切除术，术前诊断胆囊结石，全麻，注意事项完整。"
    items = {field: summary_text for field in RULE_FIELDS["LX0609-04-01-04"]}
    items["planned_procedure"] = "腹腔镜胆囊切除术"
    items["surgeon_preop_visit"] = _missing_fact()

    session = _preop_session(
        rule_ids=("LX0609-04-01-04",),
        rows_by_source={
            "presurg_summary": [{"document_id": "SUM-1", "record_content": summary_text}],
            "surgery_record": [
                {
                    "document_id": "SURG-1",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "surgery_begin_time": "2026-01-02 09:00:00+08:00",
                    "surgeon": "李明",
                }
            ],
            source_key: [round_row],
        },
        additional_sources=("daily_course_record",),
    )
    result = await evaluate_preop_content_rules(
        rule_ids=("LX0609-04-01-04",),
        snapshot=session.snapshot,
        materials=session.materials,
        llm_client=_PreopMockLLM(
            [{"document_id": "SUM-1", "source_type": "presurg_summary", "items": items}]
        ),
    )
    decision = result.decisions[0]
    facts = dict(result.customer_display_facts)["LX0609-04-01-04"]
    if expected_satisfied:
        assert decision.qc_direction is QcDirection.SATISFIED
        assert facts["missing_fields"] == []
    else:
        assert decision.qc_direction is QcDirection.DEFECT
        assert facts["missing_fields"] == ["surgeon_preop_visit"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rule_id", "source_key"),
    (
        ("LX0609-04-01-04", "presurg_summary"),
        ("LX0609-04-01-05", "presurg_discussion"),
    ),
)
async def test_04_01_04_and_05_empty_document_id_returns_data_gap_not_not_applicable(
    rule_id: str, source_key: str
) -> None:
    session = _preop_session(
        rule_ids=(rule_id,),
        rows_by_source={
            source_key: [
                {
                    "document_id": "",
                    "record_content": "这是一份正文内容非常完整且超过十六字的术前文书记录。",
                }
            ]
        },
    )
    client = _PreopMockLLM([])
    result = await evaluate_preop_content_rules(
        rule_ids=(rule_id,),
        snapshot=session.snapshot,
        materials=session.materials,
        llm_client=client,
    )
    decision = result.decisions[0]
    assert decision.evidence_state is EvidenceState.DATA_GAP
    assert decision.reason_code == "required_field_missing"
    assert decision.applicability is ApplicabilityState.UNKNOWN
    assert result.llm_call_count == 0


@pytest.mark.asyncio
async def test_04_01_05_unsynced_structured_column_degrades_to_data_gap_while_synced_blank_is_defect() -> None:
    body = "术前准备已完成。手术指征明确。手术方案：腹腔镜手术。风险防范：备血。具体讨论意见：同意手术。"
    base_items = {field: "术前准备已完成" for field in RULE_FIELDS["LX0609-04-01-05"]}
    base_items["recorder_signature"] = _missing_fact()

    # 1) submitter 列完全未同步（键不在行中）-> 不判医生漏填，退回 data_gap
    unsynced_session = _preop_session(
        rule_ids=("LX0609-04-01-05",),
        rows_by_source={
            "presurg_discussion": [
                {
                    "document_id": "D-UNSYNCED",
                    "record_content": body,
                    "host_summary": "同意手术。",
                    "discuss_staff": "李主任医师",
                    "record_time": "2026-01-01 09:00:00",
                }
            ]
        },
    )
    unsynced_res = await evaluate_preop_content_rules(
        rule_ids=("LX0609-04-01-05",),
        snapshot=unsynced_session.snapshot,
        materials=unsynced_session.materials,
        llm_client=_PreopMockLLM(
            [{"document_id": "D-UNSYNCED", "source_type": "presurg_discussion", "items": base_items}]
        ),
    )
    assert unsynced_res.decisions[0].evidence_state is EvidenceState.DATA_GAP
    unsynced_facts = dict(unsynced_res.customer_display_facts)["LX0609-04-01-05"]
    assert unsynced_facts["missing_fields"] == []
    assert unsynced_facts["uncertain_fields"] == ["recorder_signature"]

    # 2) submitter 列已同步但为空字符串 -> 医生确实漏签 -> non_compliant
    synced_blank_session = _preop_session(
        rule_ids=("LX0609-04-01-05",),
        rows_by_source={
            "presurg_discussion": [
                {
                    "document_id": "D-BLANK",
                    "record_content": body,
                    "host_summary": "同意手术。",
                    "discuss_staff": "李主任医师",
                    "record_time": "2026-01-01 09:00:00",
                    "submitter": "",
                }
            ]
        },
    )
    synced_res = await evaluate_preop_content_rules(
        rule_ids=("LX0609-04-01-05",),
        snapshot=synced_blank_session.snapshot,
        materials=synced_blank_session.materials,
        llm_client=_PreopMockLLM(
            [{"document_id": "D-BLANK", "source_type": "presurg_discussion", "items": base_items}]
        ),
    )
    assert synced_res.decisions[0].qc_direction is QcDirection.DEFECT
    assert dict(synced_res.customer_display_facts)["LX0609-04-01-05"]["missing_fields"] == [
        "recorder_signature"
    ]

    # 3) 未同步 submitter + 正文确实漏写 surgical_plan -> 仍判 non_compliant，且只列 surgical_plan
    mixed_items = dict(base_items)
    mixed_items["surgical_plan"] = _missing_fact()
    mixed_res = await evaluate_preop_content_rules(
        rule_ids=("LX0609-04-01-05",),
        snapshot=unsynced_session.snapshot,
        materials=unsynced_session.materials,
        llm_client=_PreopMockLLM(
            [{"document_id": "D-UNSYNCED", "source_type": "presurg_discussion", "items": mixed_items}]
        ),
    )
    assert mixed_res.decisions[0].qc_direction is QcDirection.DEFECT
    assert dict(mixed_res.customer_display_facts)["LX0609-04-01-05"]["missing_fields"] == [
        "surgical_plan"
    ]


@pytest.mark.asyncio
async def test_04_01_05_extracts_v2_schema_structured_subfields_without_leaking_pii() -> None:
    session = _preop_session(
        rule_ids=("LX0609-04-01-05",),
        rows_by_source={
            "presurg_discussion": [
                {
                    "document_id": "D-V2",
                    "record_content": "术前准备已完成。手术指征明确。手术方案：腹腔镜手术。风险防范：备血。具体讨论意见：同意手术。",
                    "v2_schema": {
                        "host_name": "王主任",
                        "host_summary": "同意按拟定方案手术。",
                        "discuss_staff": "李主任医师、张主治医师",
                        "discussion_date": "2026-01-01",
                        "recorder_signature": "赵医生",
                        "discuss_suggestion": "围术期监测血压。",
                        "patient_name": "敏感患者姓名不得入模",
                    },
                }
            ]
        },
    )
    items = {
        "preop_preparation": "术前准备已完成",
        "surgical_indication": "手术指征明确",
        "surgical_plan": "手术方案：腹腔镜手术",
        "risk_and_prevention": "风险防范：备血",
        "participants_with_titles": "参加讨论者：李主任医师、张主治医师",
        "specific_opinions": "具体讨论意见：同意手术",
        "chair_summary": "主持人小结：同意按拟定方案手术。",
        "discussion_date": _missing_fact(),
        "recorder_signature": _missing_fact(),
    }
    client = _PreopMockLLM(
        [{"document_id": "D-V2", "source_type": "presurg_discussion", "items": items}]
    )
    result = await evaluate_preop_content_rules(
        rule_ids=("LX0609-04-01-05",),
        snapshot=session.snapshot,
        materials=session.materials,
        llm_client=client,
    )
    assert result.decisions[0].qc_direction is QcDirection.SATISFIED
    prompt = client.prompts[0]
    assert "参加讨论者：李主任医师、张主治医师" in prompt
    assert "主持人小结：同意按拟定方案手术。" in prompt
    assert "敏感患者姓名不得入模" not in prompt


# ---------------------------------------------------------------------------
# 4 & 5. LX0609-04-05-01 & LX0609-04-05-02 (Postoperative)
# ---------------------------------------------------------------------------


def _postop_session(
    *,
    rule_ids: tuple[str, ...],
    rows_by_source: Mapping[str, list[dict[str, Any]]],
    scopes_by_source: Mapping[str, dict[str, Any]] | None = None,
    unavailable_sources: frozenset[str] = frozenset(),
):
    scopes = scopes_by_source or {}

    def read(**kwargs: Any):
        source_key = kwargs["source_key"]
        if source_key in unavailable_sources:
            raise SourceEvidenceUnavailable("source unavailable")
        return SnapshotSourceRows.create(
            source_key=source_key,
            rows=rows_by_source.get(source_key, []),
            truncated=False,
            limit_rows=50,
            material_scope=scopes.get(source_key),
        )

    return build_luxian_0609_evidence_read_session(
        selected_rule_ids=rule_ids,
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        created_at="2026-07-17T18:00:00+08:00",
        evaluation_as_of_date="2026-07-15",
        evaluation_horizon_policy="frozen_task_date",
        row_reader=read,
    )


class _SurgeonRoundMockLLM:
    def __init__(self, facts_by_body: Mapping[str, tuple[str, str | None]]) -> None:
        self.facts_by_body = dict(facts_by_body)
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        docs = json.loads(prompt.split("\nINPUT_JSON=", 1)[1])["documents"]
        items = []
        for doc in docs:
            state, quote = self.facts_by_body[doc["body"]]
            items.append(
                {
                    "document_ref": doc["document_ref"],
                    "surgeon_round": {"state": state, "quote": quote},
                }
            )
        payload = {"schema_version": SURGEON_ROUND_SCHEMA_VERSION, "documents": items}
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps(payload, ensure_ascii=False)},
                }
            ],
            "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
        }


class _SeniorRoundMockLLM:
    def __init__(self, facts_by_body: Mapping[str, tuple[str, str | None]]) -> None:
        self.facts_by_body = dict(facts_by_body)
        self.prompts: list[str] = []

    async def generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.prompts.append(prompt)
        docs = json.loads(prompt.split("\nINPUT_JSON=", 1)[1])["documents"]
        items = []
        for doc in docs:
            state, quote = self.facts_by_body[doc["body"]]
            items.append(
                {
                    "document_ref": doc["document_ref"],
                    "clinical_body": {"state": state, "quote": quote},
                }
            )
        payload = {"schema_version": SCHEMA_VERSION, "documents": items}
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": json.dumps(payload, ensure_ascii=False)},
                }
            ],
            "usage": {"prompt_tokens": 25, "completion_tokens": 10, "total_tokens": 35},
        }


@pytest.mark.asyncio
async def test_04_05_01_postsurg_firstcourse_on_d_plus_1_covers_day1() -> None:
    """深夜手术次日零点后书写的术后首次病程应计入 D+1 连续三日病程覆盖。"""
    session = _postop_session(
        rule_ids=("LX0609-04-05-01",),
        rows_by_source={
            "surgery_record": [
                {
                    "document_id": "S-LATE",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "颅内血肿清除术",
                    "surgery_begin_time": "2026-07-07 21:30:00+08:00",
                    "surgery_end_time": "2026-07-07 23:45:00+08:00",
                    "surgeon": "李明",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "PRE-1",
                    "record_time": "2026-07-07 10:00:00",
                    "author_name": "李明",
                    "record_content": "术前查房，完善术前准备。",
                }
            ],
            "postsurg_firstcourse_record": [
                {
                    "document_id": "PF-D1",
                    "record_time": "2026-07-08 00:30:00",
                    "author_name": "李明",
                    "record_content": "术后首次病程记录：术毕安返病房，生命体征平稳。",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "D-D2",
                    "record_time": "2026-07-09 08:30:00",
                    "author_name": "赵医生",
                    "record_content": "术后第2天，患者生命体征平稳。",
                },
                {
                    "document_id": "D-D3",
                    "record_time": "2026-07-10 08:30:00",
                    "author_name": "赵医生",
                    "record_content": "术后第3天，切口干燥无渗液。",
                },
            ],
            "evaluation_context.horizon": [
                {"horizon_date": "2026-07-15", "basis": "evaluation_as_of"}
            ],
        },
    )
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-01",),
        decision_rule_ids=("LX0609-04-05-01",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-04-05-01",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state.value == "compliant"
    facts = dict(execution.customer_display_facts)["LX0609-04-05-01"]
    assert facts["covered_postop_dates"] == ["2026-07-08", "2026-07-09", "2026-07-10"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "llm_fact", "expected_state"),
    (
        (
            "术后第一天，李明教授床旁仔细查视患者，切口敷料干燥无渗液，指导继续抗感染。",
            ("present", "李明教授床旁仔细查视患者"),
            "compliant",
        ),
        (
            "术后查房记录：患者本次手术由李明顺利完成，住院医师查看切口无渗液。",
            ("absent", None),
            "non_compliant",
        ),
        (
            "术后随访中提及李明相关意见，具体是否床旁查看不明确。",
            ("unknown", None),
            "data_gap",
        ),
    ),
)
async def test_04_05_01_optional_llm_verifies_surgeon_round_semantics(
    body: str,
    llm_fact: tuple[str, str | None],
    expected_state: str,
) -> None:
    session = _postop_session(
        rule_ids=("LX0609-04-05-01",),
        rows_by_source={
            "surgery_record": [
                {
                    "document_id": "S1",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "颅内血肿清除术",
                    "surgery_begin_time": "2026-07-07 14:00:00+08:00",
                    "surgery_end_time": "2026-07-07 16:00:00+08:00",
                    "surgeon": "李明",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "PRE",
                    "record_time": "2026-07-07 09:00:00",
                    "author_name": "李明",
                    "record_content": "术前查房，完善术前准备。",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "D1",
                    "record_time": "2026-07-08 09:00:00",
                    "author_name": "赵医生",
                    "record_content": body,
                },
                {
                    "document_id": "D2",
                    "record_time": "2026-07-09 09:00:00",
                    "author_name": "赵医生",
                    "record_content": "术后第2天恢复平稳。",
                },
                {
                    "document_id": "D3",
                    "record_time": "2026-07-10 09:00:00",
                    "author_name": "赵医生",
                    "record_content": "术后第3天恢复平稳。",
                },
            ],
            "evaluation_context.horizon": [
                {"horizon_date": "2026-07-15", "basis": "evaluation_as_of"}
            ],
        },
    )
    llm = _SurgeonRoundMockLLM({body: llm_fact})
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-01",),
        decision_rule_ids=("LX0609-04-05-01",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=llm,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-04-05-01",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state.value == expected_state
    assert execution.llm_call_count == 1
    assert "李明" in llm.prompts[0]


@pytest.mark.asyncio
async def test_04_05_01_source_readiness_guards_postop_first_and_senior_completeness() -> None:
    base_rows = {
        "surgery_record": [
            {
                "document_id": "S1",
                "surgery_code": "01.2400X013",
                "surgery_name": "颅内血肿清除术",
                "surgery_begin_time": "2026-07-07 14:00:00+08:00",
                "surgery_end_time": "2026-07-07 16:00:00+08:00",
                "surgeon": "李明",
            }
        ],
        "daily_course_record": [],
        "senior_course_record": [],
        "postsurg_firstcourse_record": [],
        "evaluation_context.horizon": [
            {"horizon_date": "2026-07-15", "basis": "evaluation_as_of"}
        ],
    }
    # 1) postsurg_firstcourse_record 不可用 -> data_gap
    unavail_session = _postop_session(
        rule_ids=("LX0609-04-05-01",),
        rows_by_source=base_rows,
        unavailable_sources=frozenset({"postsurg_firstcourse_record"}),
    )
    unavail_exec = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-01",),
        decision_rule_ids=("LX0609-04-05-01",),
        evidence_snapshot=unavail_session.snapshot,
        evidence_materials=unavail_session.materials,
    )
    assert unavail_exec.decisions[0].evidence_state is EvidenceState.DATA_GAP

    # 2) senior_course_record 缺完备性证明 -> 即使 daily 完整也不判 non_compliant
    unproven_session = _postop_session(
        rule_ids=("LX0609-04-05-01",),
        rows_by_source=base_rows,
        scopes_by_source={
            "daily_course_record": {"status": "empty", "can_judge_clinical_absence": True},
            "senior_course_record": {"status": "empty_unconfirmed", "can_judge_clinical_absence": False},
            "postsurg_firstcourse_record": {"status": "empty", "can_judge_clinical_absence": True},
        },
    )
    unproven_exec = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-01",),
        decision_rule_ids=("LX0609-04-05-01",),
        evidence_snapshot=unproven_session.snapshot,
        evidence_materials=unproven_session.materials,
    )
    assert unproven_exec.decisions[0].evidence_state is EvidenceState.DATA_GAP


@pytest.mark.asyncio
async def test_04_05_02_accepts_senior_round_in_daily_course_and_rejects_passive_mention() -> None:
    contracts = {c.rule_id: c for c in load_luxian_0609_rule_contracts()}
    assert "daily_course_record" in contracts["LX0609-04-05-02"].applicable_documents

    # 1) 上级医师查房记录写在日常病程中 -> LLM 核验通过 -> compliant
    senior_in_daily = "王副主任医师术后查房：患者生命体征平稳，切口干燥无渗液，嘱继续抗感染治疗。"
    session_ok = _postop_session(
        rule_ids=("LX0609-04-05-02",),
        rows_by_source={
            "surgery_record": [
                {
                    "document_id": "S1",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "颅内血肿清除术",
                    "surgery_end_time": "2026-07-07 16:00:00+08:00",
                    "surgeon": "李明",
                }
            ],
            "senior_course_record": [],
            "daily_course_record": [
                {
                    "document_id": "D-SENIOR",
                    "record_time": "2026-07-08 09:30:00",
                    "document_title": "日常病程记录",
                    "author_name": "赵住院医师",
                    "record_content": senior_in_daily,
                }
            ],
            "evaluation_context.horizon": [
                {"horizon_date": "2026-07-15", "basis": "evaluation_as_of"}
            ],
        },
    )
    llm_ok = _SeniorRoundMockLLM({senior_in_daily: ("present", "王副主任医师术后查房")})
    exec_ok = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-02",),
        decision_rule_ids=("LX0609-04-05-02",),
        evidence_snapshot=session_ok.snapshot,
        evidence_materials=session_ok.materials,
        llm_client=llm_ok,
    )
    reduced_ok = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_ok.decisions,
        expected_rule_ids=("LX0609-04-05-02",),
        snapshot=session_ok.snapshot,
        evidence_materials=session_ok.materials,
    )[0]
    assert reduced_ok.final_state.value == "compliant"
    assert "上级医师（主治医师、副主任医师、主任医师" in llm_ok.prompts[0]
    assert "汇报王主任" in llm_ok.prompts[0]

    # 2) 日常病程仅住院医师汇报上级医师姓名 -> LLM 判 absent -> non_compliant
    passive_daily = "住院医师日常病程：汇报王主任，患者术后病情平稳，继续观察。"
    session_nc = _postop_session(
        rule_ids=("LX0609-04-05-02",),
        rows_by_source={
            "surgery_record": [
                {
                    "document_id": "S1",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "颅内血肿清除术",
                    "surgery_end_time": "2026-07-07 16:00:00+08:00",
                    "surgeon": "李明",
                }
            ],
            "senior_course_record": [],
            "daily_course_record": [
                {
                    "document_id": "D-PASSIVE",
                    "record_time": "2026-07-08 09:30:00",
                    "document_title": "日常病程记录",
                    "author_name": "赵住院医师",
                    "record_content": passive_daily,
                }
            ],
            "evaluation_context.horizon": [
                {"horizon_date": "2026-07-15", "basis": "evaluation_as_of"}
            ],
        },
    )
    llm_nc = _SeniorRoundMockLLM({passive_daily: ("absent", None)})
    exec_nc = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-02",),
        decision_rule_ids=("LX0609-04-05-02",),
        evidence_snapshot=session_nc.snapshot,
        evidence_materials=session_nc.materials,
        llm_client=llm_nc,
    )
    reduced_nc = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=exec_nc.decisions,
        expected_rule_ids=("LX0609-04-05-02",),
        snapshot=session_nc.snapshot,
        evidence_materials=session_nc.materials,
    )[0]
    assert reduced_nc.final_state.value == "non_compliant"
    assert reduced_nc.reason_code == "required_document_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("senior_complete", "daily_complete", "expected_state"),
    (
        (False, True, "data_gap"),
        (True, False, "data_gap"),
        (True, True, "non_compliant"),
    ),
)
async def test_04_05_02_requires_permits_absence_on_both_senior_and_daily_sources(
    senior_complete: bool, daily_complete: bool, expected_state: str
) -> None:
    session = _postop_session(
        rule_ids=("LX0609-04-05-02",),
        rows_by_source={
            "surgery_record": [
                {
                    "document_id": "S1",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "颅内血肿清除术",
                    "surgery_end_time": "2026-07-07 16:00:00+08:00",
                    "surgeon": "李明",
                }
            ],
            "senior_course_record": [],
            "daily_course_record": [],
            "evaluation_context.horizon": [
                {"horizon_date": "2026-07-15", "basis": "evaluation_as_of"}
            ],
        },
        scopes_by_source={
            "senior_course_record": {
                "status": "empty" if senior_complete else "empty_unconfirmed",
                "can_judge_clinical_absence": senior_complete,
            },
            "daily_course_record": {
                "status": "empty" if daily_complete else "empty_unconfirmed",
                "can_judge_clinical_absence": daily_complete,
            },
        },
    )
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-02",),
        decision_rule_ids=("LX0609-04-05-02",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-04-05-02",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state.value == expected_state


# ---------------------------------------------------------------------------
# Red-Team P1 & P2-3 永久回归测试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_04_05_02_daily_candidate_input_error_stays_data_gap_not_non_compliant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-1：04-05-02 仅 daily_course_record 含上级查房候选且 candidate_inputs 抛错时，必须判 data_gap。"""
    from app.services.luxian_0609.extended_document import postoperative_family

    def _raise_unavailable(*_args: Any, **_kwargs: Any):
        raise ValueError("simulated candidate occurrence mismatch")

    monkeypatch.setattr(
        postoperative_family, "course_body_candidate_inputs", _raise_unavailable
    )
    session = _postop_session(
        rule_ids=("LX0609-04-05-02",),
        rows_by_source={
            "surgery_record": [
                {
                    "document_id": "S1",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "颅内血肿清除术",
                    "surgery_end_time": "2026-07-07 16:00:00+08:00",
                    "surgeon": "李明",
                }
            ],
            "senior_course_record": [],
            "daily_course_record": [
                {
                    "document_id": "D-SENIOR-1",
                    "record_time": "2026-07-08 09:30:00",
                    "document_title": "日常病程记录",
                    "author_name": "赵住院医师",
                    "record_content": "王副主任医师术后查房：患者生命体征平稳，切口干燥无渗液。",
                }
            ],
        },
    )
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-02",),
        decision_rule_ids=("LX0609-04-05-02",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=_SeniorRoundMockLLM({}),
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-04-05-02",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state.value == "data_gap"
    assert reduced.reason_code == "source_readiness_unproven"


@pytest.mark.asyncio
async def test_p1_2_04_01_03_emergency_level4_session1_cannot_exempt_elective_level4_session2() -> None:
    """P1-2：同一住院存在两台不同台次四级手术时，急诊台次1不得豁免择期台次2，必须落入 data_gap。"""
    session = _mdt_session(
        {
            "surgery_record": [
                _surgery_row(
                    document_id="S-L4-EMERG",
                    begin_time="2026-01-02 09:00:00+08:00",
                    level="四级",
                    name="急诊开颅血肿清除术",
                    content="今日急诊抢救，为挽救生命行急诊开颅血肿清除术。",
                ),
                _surgery_row(
                    document_id="S-L4-ELECTIVE",
                    begin_time="2026-01-06 09:00:00+08:00",
                    level="四级",
                    name="择期颅骨修补术",
                    content="择期行颅骨修补术。",
                ),
            ],
            "presurg_summary": [
                {
                    "document_id": "SUM-L4-EMERG",
                    "record_time": "2026-01-02 08:30:00",
                    "record_content": "今日急诊抢救，行急诊开颅血肿清除术。",
                }
            ],
            "presurg_discussion": [],
        }
    )
    llm = _MdtMockLLM("absent", emergency_quote="今日急诊抢救")
    execution = await native_mdt_execution.execute_luxian_0609_native_mdt_rule(
        institute_id="I",
        patient_id="P",
        visit_id="V",
        source_schema=None,
        llm_client=llm,
        evidence_materials=session.materials,
        evidence_snapshot=session.snapshot,
        decision_rule_ids=("LX0609-04-01-03",),
    )
    assert execution.decisions[0].evidence_state is EvidenceState.DATA_GAP
    assert execution.decisions[0].applicability is ApplicabilityState.UNKNOWN
    assert execution.llm_call_count == 0
    assert llm.prompts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected_satisfied"),
    (
        ("张伟", False),
        ("主刀：张伟", False),
        ("张伟 主任医师", False),
        ("2026-01-01 张伟", False),
        ("患者一般情况可，生命体征平稳，拟请术者术前查看患者，明日手术。", False),
        ("原拟请术者术前查看，今日主刀医师张伟已亲自床旁查看患者，交代手术风险。", True),
    ),
)
async def test_p1_3_04_01_04_rejects_bare_identity_and_planned_only_with_vitals(
    body: str, expected_satisfied: bool
) -> None:
    """P1-3：04-01-04 禁止无“签名：”前缀的裸署名以及带常规生命体征的“拟请术者术前查看”绕过校验。"""
    summary_text = "术前小结：拟行腹腔镜胆囊切除术，术前诊断胆囊结石，全麻，注意事项完整。"
    items = {field: summary_text for field in RULE_FIELDS["LX0609-04-01-04"]}
    items["planned_procedure"] = "腹腔镜胆囊切除术"
    items["surgeon_preop_visit"] = _missing_fact()

    session = _preop_session(
        rule_ids=("LX0609-04-01-04",),
        rows_by_source={
            "presurg_summary": [{"document_id": "SUM-1", "record_content": summary_text}],
            "surgery_record": [
                {
                    "document_id": "SURG-1",
                    "surgery_name": "腹腔镜胆囊切除术",
                    "surgery_begin_time": "2026-01-02 09:00:00+08:00",
                    "surgeon": "张伟",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "DR-1",
                    "document_title": "日常病程记录",
                    "record_time": "2026-01-01 17:00:00",
                    "author_name": "张伟",
                    "record_content": body,
                }
            ],
        },
        additional_sources=("daily_course_record",),
    )
    result = await evaluate_preop_content_rules(
        rule_ids=("LX0609-04-01-04",),
        snapshot=session.snapshot,
        materials=session.materials,
        llm_client=_PreopMockLLM(
            [{"document_id": "SUM-1", "source_type": "presurg_summary", "items": items}]
        ),
    )
    decision = result.decisions[0]
    facts = dict(result.customer_display_facts)["LX0609-04-01-04"]
    if expected_satisfied:
        assert decision.qc_direction is QcDirection.SATISFIED
        assert facts["missing_fields"] == []
    else:
        assert decision.qc_direction is QcDirection.DEFECT
        assert facts["missing_fields"] == ["surgeon_preop_visit"]


@pytest.mark.asyncio
async def test_p1_4_04_05_01_multi_surgery_batches_into_single_llm_call() -> None:
    """P1-4(a)：多台手术均需术者查房语义复核时，合并为单次模型调用（严格遵守 max_llm_calls_per_rule=1）。"""
    body_1 = "术后第一天，李明教授床旁仔细查视患者，切口干燥无渗液，指导后续治疗。"
    body_2 = "术后第一天，王强教授床旁查视患者，引流液清亮，嘱继续抗感染。"
    session = _postop_session(
        rule_ids=("LX0609-04-05-01",),
        rows_by_source={
            "surgery_record": [
                {
                    "document_id": "S1",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "颅内血肿清除术",
                    "surgery_begin_time": "2026-07-02 14:00:00+08:00",
                    "surgery_end_time": "2026-07-02 16:00:00+08:00",
                    "surgeon": "李明",
                },
                {
                    "document_id": "S2",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "二次清创术",
                    "surgery_begin_time": "2026-07-07 14:00:00+08:00",
                    "surgery_end_time": "2026-07-07 16:00:00+08:00",
                    "surgeon": "王强",
                },
            ],
            "senior_course_record": [
                {
                    "document_id": "PRE-1",
                    "record_time": "2026-07-02 09:00:00",
                    "author_name": "李明",
                    "record_content": "术前查房，完善术前准备。",
                },
                {
                    "document_id": "PRE-2",
                    "record_time": "2026-07-07 09:00:00",
                    "author_name": "王强",
                    "record_content": "二次术前查房，完善术前准备。",
                },
            ],
            "daily_course_record": [
                {"document_id": "D1", "record_time": "2026-07-03 09:00:00", "author_name": "赵医生", "record_content": body_1},
                {"document_id": "D2", "record_time": "2026-07-04 09:00:00", "author_name": "赵医生", "record_content": "恢复平稳。"},
                {"document_id": "D3", "record_time": "2026-07-05 09:00:00", "author_name": "赵医生", "record_content": "恢复平稳。"},
                {"document_id": "D4", "record_time": "2026-07-08 09:00:00", "author_name": "赵医生", "record_content": body_2},
                {"document_id": "D5", "record_time": "2026-07-09 09:00:00", "author_name": "赵医生", "record_content": "恢复平稳。"},
                {"document_id": "D6", "record_time": "2026-07-10 09:00:00", "author_name": "赵医生", "record_content": "恢复平稳。"},
            ],
        },
    )
    llm = _SurgeonRoundMockLLM(
        {
            body_1: ("present", "李明教授床旁仔细查视患者"),
            body_2: ("present", "王强教授床旁查视患者"),
        }
    )
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-01",),
        decision_rule_ids=("LX0609-04-05-01",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=llm,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-04-05-01",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state.value == "compliant"
    assert execution.llm_call_count == 1
    assert len(llm.prompts) == 1
    sent_docs = json.loads(llm.prompts[0].split("\nINPUT_JSON=", 1)[1])["documents"]
    assert len(sent_docs) == 2
    assert {tuple(doc["target_surgeons"]) for doc in sent_docs} == {("李明",), ("王强",)}


@pytest.mark.asyncio
async def test_p1_4_and_p2_3_04_05_01_fails_closed_when_llm_none_and_hides_misleading_display() -> None:
    """P1-4(b) & P2-3：存在需语义复核候选但 llm_client=None 时，必须 fail-closed 为 technical_error 且不附带 unmet_surgery_events。"""
    body = "术后第一天，李明教授床旁仔细查视患者，切口敷料干燥无渗液，指导继续抗感染。"
    session = _postop_session(
        rule_ids=("LX0609-04-05-01",),
        rows_by_source={
            "surgery_record": [
                {
                    "document_id": "S1",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "颅内血肿清除术",
                    "surgery_begin_time": "2026-07-07 14:00:00+08:00",
                    "surgery_end_time": "2026-07-07 16:00:00+08:00",
                    "surgeon": "李明",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "PRE",
                    "record_time": "2026-07-07 09:00:00",
                    "author_name": "李明",
                    "record_content": "术前查房，完善术前准备。",
                }
            ],
            "daily_course_record": [
                {"document_id": "D1", "record_time": "2026-07-08 09:00:00", "author_name": "赵医生", "record_content": body},
                {"document_id": "D2", "record_time": "2026-07-09 09:00:00", "author_name": "赵医生", "record_content": "恢复平稳。"},
                {"document_id": "D3", "record_time": "2026-07-10 09:00:00", "author_name": "赵医生", "record_content": "恢复平稳。"},
            ],
        },
    )
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-01",),
        decision_rule_ids=("LX0609-04-05-01",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=None,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-04-05-01",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert reduced.final_state.value == "technical_error"
    assert reduced.reason_code == "model_configuration_error"
    assert "LX0609-04-05-01" not in dict(execution.customer_display_facts)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "author_name", "llm_state", "llm_quote", "expected_state", "expected_present"),
    [
        ("术者王明未查房。", "赵住院医师", "absent", None, "non_compliant", False),
        ("拟请主刀医师王明明日查房。", "赵住院医师", "absent", None, "non_compliant", False),
        ("术者王明已查房。", "赵住院医师", "present", "术者王明已查房。", "compliant", True),
        # 即使病程作者列为术者本人，正文出现否定/计划表述也不得跳过 LLM 误判已查房
        ("术者王明未查房。", "王明", "absent", None, "non_compliant", False),
        ("拟请主刀医师王明明日查房。", "王明", "absent", None, "non_compliant", False),
    ],
)
async def test_r2_04_05_01_codex_counterexamples_never_bypass_llm_on_name_keyword(
    body: str,
    author_name: str,
    llm_state: str,
    llm_quote: str | None,
    expected_state: str,
    expected_present: bool,
) -> None:
    """MEDQC-7-RULES-RESTORE-01-R2 Codex 独立反例回归（经正式执行器 + Reducer + Finalizer 全链路）：
    - “术者王明未查房。”不得跳过 LLM 或误判已查房；
    - “拟请主刀医师王明明日查房。”不得跳过 LLM 或误判已查房；
    - “术者王明已查房。”经 LLM 核验保留正常肯定判断。
    """
    session = _postop_session(
        rule_ids=("LX0609-04-05-01",),
        rows_by_source={
            "surgery_record": [
                {
                    "document_id": "S-R2",
                    "surgery_code": "01.2400X013",
                    "surgery_name": "颅内血肿清除术",
                    "surgery_begin_time": "2026-07-07 14:00:00+08:00",
                    "surgery_end_time": "2026-07-07 16:00:00+08:00",
                    "surgeon": "王明",
                }
            ],
            "senior_course_record": [
                {
                    "document_id": "PRE-R2",
                    "record_time": "2026-07-07 09:00:00",
                    "author_name": "王明",
                    "record_content": "术前查房，评估病情并完善术前准备。",
                }
            ],
            "daily_course_record": [
                {
                    "document_id": "D1-R2",
                    "record_time": "2026-07-08 09:00:00",
                    "author_name": author_name,
                    "record_content": body,
                },
                {
                    "document_id": "D2-R2",
                    "record_time": "2026-07-09 09:00:00",
                    "author_name": "赵住院医师",
                    "record_content": "患者术后第2天，生命体征平稳。",
                },
                {
                    "document_id": "D3-R2",
                    "record_time": "2026-07-10 09:00:00",
                    "author_name": "赵住院医师",
                    "record_content": "患者术后第3天，恢复平稳。",
                },
            ],
        },
    )
    llm = _SurgeonRoundMockLLM({body: (llm_state, llm_quote)})
    execution = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-01",),
        decision_rule_ids=("LX0609-04-05-01",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=llm,
    )
    reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=execution.decisions,
        expected_rule_ids=("LX0609-04-05-01",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    finalized = finalize_luxian_0609_reduced_customer_result(
        decision=reduced,
        raw_customer_display_facts=dict(execution.customer_display_facts).get("LX0609-04-05-01"),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
    )
    # 核心保护：正文含术者姓名+查房表述时必须经过 LLM，绝不凭关键词直接放行
    assert execution.llm_call_count == 1
    assert len(llm.prompts) == 1
    assert reduced.final_state.value == expected_state
    assert finalized["status"] == expected_state
    facts = dict(execution.customer_display_facts)["LX0609-04-05-01"]
    assert facts["surgeon_round_present"] is expected_present

    # 同时验证 P2-3：LLM 返回 unknown 时为 data_gap，也不附带含 unmet_surgery_events 的误导展示事实
    unknown_exec = await execute_luxian_0609_native_extended_document_rules(
        rule_ids=("LX0609-04-05-01",),
        decision_rule_ids=("LX0609-04-05-01",),
        evidence_snapshot=session.snapshot,
        evidence_materials=session.materials,
        llm_client=_SurgeonRoundMockLLM({body: ("unknown", None)}),
    )
    unknown_reduced = bind_and_reduce_luxian_0609_rule_decisions(
        decisions=unknown_exec.decisions,
        expected_rule_ids=("LX0609-04-05-01",),
        snapshot=session.snapshot,
        evidence_materials=session.materials,
    )[0]
    assert unknown_reduced.final_state.value == "data_gap"
    assert unknown_reduced.reason_code == "semantic_extraction_unresolved"
    assert "LX0609-04-05-01" not in dict(unknown_exec.customer_display_facts)
