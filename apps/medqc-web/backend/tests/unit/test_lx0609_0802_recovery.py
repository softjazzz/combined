"""LX0609-08-02-02 段落引用/映射定向补核与 LX0609-08-02-01 纯标点原文定位回归测试。

全程仅使用合成文书与模型替身，不访问生产库、不调用外部模型。
"""

from __future__ import annotations

import json
from typing import Any, Sequence

import pytest

from app.services.luxian_0609.course_body_fact_extraction import (
    SCHEMA_VERSION as COURSE_BODY_SCHEMA,
    CourseBodyDocument,
    _restore_course_body_quote,
    extract_course_body_facts,
)
from app.services.luxian_0609.extended_document import (
    discharge_approval_extraction as approval,
)
from tests.unit.test_luxian_0609_native_extended_document_execution import (
    _canonical_extended_result,
    _evaluate_selected,
)


class _ScriptedApprovalClient:
    def __init__(self, replies: Sequence[Any], *, strict_schema: bool = True) -> None:
        self._replies = list(replies)
        self._strict_schema = strict_schema
        self.calls: list[str] = []
        self.schemas: list[dict[str, Any] | None] = []

    def supports_strict_json_schema(self) -> bool:
        return self._strict_schema

    async def generate(self, prompt: str, **options: Any) -> dict[str, Any]:
        index = len(self.calls)
        self.calls.append(prompt)
        fmt = options.get("response_format")
        self.schemas.append(fmt["json_schema"]["schema"] if isinstance(fmt, dict) else None)
        reply = self._replies[index] if index < len(self._replies) else self._replies[-1]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            content = reply
        else:
            payload = {"schema_version": approval.PASSAGE_SCHEMA_VERSION, "items": reply}
            content = json.dumps(payload, ensure_ascii=False)
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }


class _ScriptedCourseBodyClient:
    def __init__(self, replies: Sequence[Any]) -> None:
        self._replies = list(replies)
        self.calls: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **_options: Any) -> dict[str, Any]:
        index = len(self.calls)
        self.calls.append(prompt)
        reply = self._replies[index] if index < len(self._replies) else self._replies[-1]
        payload = {"schema_version": COURSE_BODY_SCHEMA, "documents": reply}
        return {
            "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }


# ---------------------------------------------------------------------------
# 1. LX0609-08-02-02: 段落引用缺失与文书映射缺项定向补核
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_08_02_02_missing_passage_ref_recovers_single_doc_with_own_passages_only():
    docs = (
        approval.DischargeApprovalInput("doc_01", "daily_course_record", "患者一般情况可，继续观察。"),
        approval.DischargeApprovalInput(
            "doc_02", "senior_course_record", "主任医师查房：体温正常。同意今日办理出院。"
        ),
    )
    client = _ScriptedApprovalClient(
        [
            [
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": ""},
            ],
            [
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:2"},
            ],
        ]
    )

    result = await approval.extract_discharge_approval(docs, client, numbered_passages=True)

    assert result.state == "ready"
    assert result.llm_call_count == len(client.calls) == 2
    assert "doc_02" in client.calls[1]
    assert "doc_01" not in client.calls[1]
    assert "doc_01:1" not in client.calls[1]
    # 补核请求 schema 仅限定本篇候选段落
    recovery_schema = json.dumps(client.schemas[1], ensure_ascii=False)
    assert "doc_02:2" in recovery_schema
    assert "doc_01" not in recovery_schema
    assert [(a.local_doc_id, a.opinion, a.role, a.quote) for a in result.assertions] == [
        ("doc_01", "unknown", "unknown", ""),
        ("doc_02", "approved", "senior", "同意今日办理出院。"),
    ]


@pytest.mark.asyncio
async def test_08_02_02_dual_unknown_empty_ref_and_valid_first_round_add_zero_calls():
    docs = (
        approval.DischargeApprovalInput("doc_01", "daily_course_record", "查房：继续观察。"),
        approval.DischargeApprovalInput("doc_02", "senior_course_record", "主任医师同意今日办理出院。"),
    )
    client = _ScriptedApprovalClient(
        [
            [
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
            ]
        ]
    )

    result = await approval.extract_discharge_approval(docs, client, numbered_passages=True)

    assert result.state == "ready"
    assert result.llm_call_count == len(client.calls) == 1


@pytest.mark.asyncio
async def test_08_02_02_missing_single_doc_mapping_supplements_only_missing_and_preserves_verified():
    docs = (
        approval.DischargeApprovalInput("doc_01", "daily_course_record", "主治医师查房：继续观察。"),
        approval.DischargeApprovalInput("doc_02", "senior_course_record", "主任医师同意今日办理出院。"),
        approval.DischargeApprovalInput("doc_03", "daily_course_record", "患者要求出院。"),
    )
    client = _ScriptedApprovalClient(
        [
            [
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
                {"local_doc_id": "doc_03", "opinion": "patient_request", "role": "other", "passage_id": "doc_03:1"},
            ],
            [
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
            ],
        ]
    )

    result = await approval.extract_discharge_approval(docs, client, numbered_passages=True)

    assert result.state == "ready"
    assert result.llm_call_count == len(client.calls) == 2
    assert "doc_02" in client.calls[1]
    assert "doc_01" not in client.calls[1] and "doc_03" not in client.calls[1]
    assert [(a.local_doc_id, a.opinion, a.role, a.quote) for a in result.assertions] == [
        ("doc_01", "unknown", "unknown", ""),
        ("doc_02", "approved", "senior", "主任医师同意今日办理出院。"),
        ("doc_03", "patient_request", "other", "患者要求出院。"),
    ]


@pytest.mark.asyncio
async def test_08_02_02_end_to_end_mapping_recovery_reaches_compliant_with_verified_evidence():
    rows = {
        "inpat_registration": ({"patient_status": "出院", "discharge_datetime": "2026-07-03 12:00:00"},),
        "daily_course_record": (
            {
                "document_id": "d1",
                "source_version_key": "d1-v1",
                "record_time": "2026-07-02 09:00:00",
                "record_content": "生命体征平稳，继续观察。",
            },
        ),
        "senior_course_record": (
            {
                "document_id": "s1",
                "source_version_key": "s1-v1",
                "record_time": "2026-07-03 08:30:00",
                "record_content": "主任医师查房：病情好转。同意今日办理出院。",
            },
        ),
    }
    client = _ScriptedApprovalClient(
        [
            [{"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""}],
            [{"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:2"}],
        ]
    )
    snapshot, materials, result, reduced = await _evaluate_selected(
        ("LX0609-08-02-02",), rows, llm_client=client
    )
    assert result.llm_call_count == len(client.calls) == 2
    assert reduced[0].final_state.value == "compliant"
    canonical = _canonical_extended_result(
        rule_id="LX0609-08-02-02",
        snapshot=snapshot,
        materials=materials,
        result=result,
        reduced=reduced,
    )
    assert canonical["customer_evidence"][0]["evidence_excerpt"] == "同意今日办理出院。"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_reply", "second_reply", "expected_calls"),
    [
        # 重复文书 ID -> 不触发补核，1 次拒绝
        (
            [
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
            ],
            [],
            1,
        ),
        # 越界文书 ID -> 不触发补核，1 次拒绝
        (
            [
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
                {"local_doc_id": "doc_99", "opinion": "unknown", "role": "unknown", "passage_id": ""},
            ],
            [],
            1,
        ),
        # 身份不明（空字符串） -> 不触发补核，1 次拒绝
        (
            [
                {"local_doc_id": "", "opinion": "unknown", "role": "unknown", "passage_id": ""},
            ],
            [],
            1,
        ),
        # 跨文书段落引用 -> 不触发补核，1 次拒绝
        (
            [
                {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
                {"local_doc_id": "doc_02", "opinion": "unknown", "role": "unknown", "passage_id": ""},
            ],
            [],
            1,
        ),
        # 缺一项且已返回项引用越界 -> 不触发补核，1 次拒绝
        (
            [
                {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:99"},
            ],
            [],
            1,
        ),
        # 两篇同时缺段落引用 -> 共享预算内至多批量定向补核 1 次；补核仍失败则第 2 次严格失败关闭
        (
            [
                {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": ""},
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": ""},
            ],
            [],
            2,
        ),
        # 段落引用补核后仍缺引用 -> 最多 2 次，失败关闭
        (
            [
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": ""},
            ],
            [
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": ""},
            ],
            2,
        ),
        # 段落引用补核后命中纯模板段落 -> 共享预算耗尽不触发第 3 次，严格拒绝
        (
            [
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": ""},
            ],
            [
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
            ],
            2,
        ),
        # 映射补缺后返回跨文书/越界 ID -> 最多 2 次，失败关闭
        (
            [
                {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
            ],
            [
                {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
            ],
            2,
        ),
        # 结构非法（非 JSON） -> 共享预算内至多 1 次格式修复，仍失败则 2 次严格拒绝
        (
            "{bad-json",
            [],
            2,
        ),
    ],
    ids=[
        "duplicate-id",
        "out-of-bounds-id",
        "unidentified-empty-id",
        "cross-document-passage",
        "missing-with-invalid-peer",
        "two-docs-missing-ref",
        "recovery-still-missing-ref",
        "recovery-lacks-disposition",
        "mapping-recovery-wrong-id",
        "malformed-json",
    ],
)
async def test_08_02_02_strict_contract_rejections_and_shared_budget(
    first_reply, second_reply, expected_calls, caplog
):
    docs = (
        approval.DischargeApprovalInput(
            "doc_01", "senior_course_record", "姓名：合成甲；主任医师查房：病情平稳。"
        ),
        approval.DischargeApprovalInput(
            "doc_02", "senior_course_record", "出院医嘱：定期随访。今日可办理出院。"
        ),
    )
    client = _ScriptedApprovalClient([first_reply, second_reply])

    result = await approval.extract_discharge_approval(docs, client, numbered_passages=True)

    assert result.state == "technical_error"
    assert result.reason_code == "model_invalid_output"
    assert result.failed_doc_ids
    assert all(a.local_doc_id not in result.failed_doc_ids for a in result.assertions)
    assert result.llm_call_count == len(client.calls) == expected_calls
    assert "合成甲" not in caplog.text
    assert "病情平稳" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_reply",
    [
        # 场景 A：首轮漏掉 doc_02 映射，次轮补齐后命中含前提条件的批准意见
        [
            {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
        ],
        # 场景 B：首轮 doc_02 漏掉段落引用，次轮补齐后命中含前提条件的批准意见
        [
            {"local_doc_id": "doc_01", "opinion": "unknown", "role": "unknown", "passage_id": ""},
            {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": ""},
        ],
    ],
    ids=["mapping-recovery-then-conditional", "passage-ref-recovery-then-conditional"],
)
async def test_08_02_02_shared_recovery_budget_blocks_unrechecked_conditional_approval(first_reply, caplog):
    rows = {
        "inpat_registration": ({"patient_status": "出院", "discharge_datetime": "2026-07-03 12:00:00"},),
        "daily_course_record": (
            {
                "document_id": "d1",
                "source_version_key": "d1-v1",
                "record_time": "2026-07-02 09:00:00",
                "record_content": "生命体征平稳，继续观察。",
            },
        ),
        "senior_course_record": (
            {
                "document_id": "s1",
                "source_version_key": "s1-v1",
                "record_time": "2026-07-03 08:30:00",
                "record_content": "主任医师查房：复查正常后可办理出院。",
            },
        ),
    }
    client = _ScriptedApprovalClient(
        [
            first_reply,
            [
                {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
            ],
        ]
    )
    _snapshot, _materials, result, reduced = await _evaluate_selected(
        ("LX0609-08-02-02",), rows, llm_client=client
    )
    # 共享预算上限保持最多 2 次调用，且不得跳过条件/主体语义补核把有条件出院判为合规。
    assert result.llm_call_count == len(client.calls) == 2
    assert reduced[0].final_state.value == "technical_error"
    assert reduced[0].reason_code == "model_invalid_output"
    assert "semantic_recheck_budget_exhausted" in caplog.text


# ---------------------------------------------------------------------------
# 2. LX0609-08-02-01: 正文引文纯标点差异恢复与严格拒绝
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "quote", "expected_restored"),
    [
        (
            "患者一般情况可，无发热，双肺呼吸音清。",
            "患者一般情况可,无发热,双肺呼吸音清.",
            "患者一般情况可，无发热，双肺呼吸音清。",
        ),
        (
            "查体：T 36.5℃，P 78次/分，双肺未闻及干湿啰音。",
            "查体: T 36.5℃, P 78次/分, 双肺未闻及干湿啰音。",
            "查体：T 36.5℃，P 78次/分，双肺未闻及干湿啰音。",
        ),
        (
            "查房记录：症状较前明显缓解（无胸闷气促）；明日可出院。",
            "查房记录:症状较前明显缓解(无胸闷气促);明日可出院.",
            "查房记录：症状较前明显缓解（无胸闷气促）；明日可出院。",
        ),
    ],
)
def test_08_02_01_pure_punctuation_diff_locates_unique_verbatim_span(body, quote, expected_restored):
    restored, kind = _restore_course_body_quote(quote, body)
    assert kind == "punctuation"
    assert restored == expected_restored
    assert restored in body


@pytest.mark.parametrize(
    ("body", "quote"),
    [
        # 断句与否定范围变化（句号改顿号/逗号）
        ("未见胸痛。气促", "未见胸痛、气促"),
        ("未见胸痛。气促", "未见胸痛，气促"),
        # 跨类标点替换（逗号改分号、分号改逗号）
        ("患者无发热，无咳嗽。", "患者无发热；无咳嗽。"),
        ("查房记录：症状缓解；明日出院。", "查房记录：症状缓解，明日出院。"),
        # 删去或新增标点
        ("患者一般情况可，无发热。", "患者一般情况可无发热。"),
        # 拼接片段（跳字）
        ("患者一般情况可，精神尚可，饮食睡眠正常，无发热。", "患者一般情况可，无发热。"),
        # 正文中找不到
        ("患者一般情况可，无明显不适。", "术后切口愈合良好，予以拆线。"),
        # 命中多处
        ("早查房：病情平稳，继续观察。晚查房：病情平稳，继续观察。", "病情平稳,继续观察"),
        # 数值小数点差异（改变语义）
        ("今日体温37.5℃，心率80次/分。", "今日体温375℃，心率80次/分。"),
        # 时间冒号差异（改变语义）
        ("09:30查房见患者精神可。", "0930查房见患者精神可。"),
        # 比例/斜杠符号差异（改变语义）
        ("血压120/80mmHg，规律服药。", "血压12080mmHg，规律服药。"),
        # 阴阳性符号差异（改变语义）
        ("双下肢水肿(-)，继续目前方案。", "双下肢水肿()，继续目前方案。"),
        # 问号改为句号（改变不确定语义）
        ("考虑肺部感染？进一步复查胸片。", "考虑肺部感染。"),
        # 问号被抹除（改变语义）
        ("肺部感染？继续抗感染治疗。", "肺部感染，继续抗感染治疗。"),
    ],
    ids=[
        "sentence-boundary-to-enumeration-comma",
        "sentence-boundary-to-comma",
        "comma-to-semicolon",
        "semicolon-to-comma",
        "comma-deleted",
        "spliced-fragments",
        "not-in-body",
        "multiple-hits",
        "decimal-dropped",
        "time-colon-dropped",
        "slash-dropped",
        "negative-sign-dropped",
        "question-changed-to-period",
        "question-dropped-mid-sentence",
    ],
)
def test_08_02_01_semantic_or_ambiguous_or_spliced_quotes_are_rejected(body, quote):
    restored, _kind = _restore_course_body_quote(quote, body)
    assert restored is None


@pytest.mark.asyncio
async def test_08_02_01_end_to_end_pure_punctuation_diff_recovers_in_single_call():
    rows = {
        "inpat_registration": ({"patient_status": "出院", "discharge_datetime": "2026-07-03 12:00:00"},),
        "daily_course_record": (
            {
                "document_id": "course-punct",
                "record_time": "2026-07-02 09:00:00",
                "record_content": "查房：患者症状好转，无发热，体温36.5℃。",
            },
        ),
    }
    client = _ScriptedCourseBodyClient(
        [
            [
                {
                    "document_ref": "c1",
                    "clinical_body": {
                        "state": "present",
                        "quote": "查房:患者症状好转,无发热,体温36.5℃.",
                    },
                }
            ]
        ]
    )
    snapshot, materials, result, reduced = await _evaluate_selected(
        ("LX0609-08-02-01",), rows, llm_client=client
    )
    assert result.llm_call_count == len(client.calls) == 1
    assert reduced[0].final_state.value == "compliant"
    canonical = _canonical_extended_result(
        rule_id="LX0609-08-02-01",
        snapshot=snapshot,
        materials=materials,
        result=result,
        reduced=reduced,
    )
    assert canonical["status"] == "compliant"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("doc_bodies", "bad_quote"),
    [
        # 断句与否定范围改变（句号改顿号）
        (("未见胸痛。气促",), "未见胸痛、气促"),
        # 拼接片段
        (("患者一般情况可，精神尚可，饮食睡眠正常，无发热。",), "患者一般情况可，无发热。"),
        # 正文中找不到
        (("患者一般情况可，无明显不适。",), "切口干燥无渗液。"),
        # 命中多处
        (("早查房：病情平稳，继续观察。晚查房：病情平稳，继续观察。",), "病情平稳,继续观察"),
        # 跨文书引用
        (("今日查房无特殊不适。", "患者体温恢复正常，可准备出院。"), "患者体温恢复正常,可准备出院"),
    ],
    ids=["clause-boundary-changed", "spliced", "not-found", "multiple-hits", "cross-document"],
)
async def test_08_02_01_invalid_quotes_stay_strictly_rejected_after_retry_budget(
    doc_bodies, bad_quote
):
    docs = tuple(
        CourseBodyDocument(f"ref-{idx}", "daily_course_record", text)
        for idx, text in enumerate(doc_bodies, 1)
    )
    reply = [
        {"document_ref": "c1", "clinical_body": {"state": "present", "quote": bad_quote}},
        *(
            {"document_ref": f"c{idx}", "clinical_body": {"state": "absent", "quote": None}}
            for idx in range(2, len(docs) + 1)
        ),
    ]
    client = _ScriptedCourseBodyClient([reply, reply])

    extraction = await extract_course_body_facts(docs, client)

    assert extraction.state == "technical_error"
    assert extraction.reason_code == "model_invalid_output"
    assert extraction.states == {}
    assert extraction.llm_call_count == len(client.calls) == 2
