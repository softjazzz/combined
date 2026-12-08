"""出院审批的意见主体、完成状态与单次补核边界。"""

import json

import pytest

from app.services.luxian_0609.extended_document.discharge_approval_extraction import (
    MAX_COMPLETION_TOKENS,
    PASSAGE_SCHEMA_VERSION,
    SCHEMA_VERSION,
    DischargeApprovalInput,
    extract_discharge_approval,
)
from tests.unit.test_luxian_0609_native_extended_document_execution import (
    CustomerFinalState,
    _evaluate,
)


def _payload(opinion: str, quote: str) -> str:
    return json.dumps({
        "schema_version": "lx0609_discharge_approval_v3",
        "items": [{"local_doc_id": "doc_01", "opinion": opinion, "quote": quote}],
    }, ensure_ascii=False)


class SequencedClient:
    def __init__(self, *responses: str):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def generate(self, prompt: str, **kwargs: object) -> dict[str, object]:
        self.calls.append((prompt, kwargs))
        content = self.responses[min(len(self.calls) - 1, len(self.responses) - 1)]
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            "_api_time": 0.01,
        }


# 用户口径（2026-10-22）：同意、附条件、拒绝以模型意见为准，程序不再用关键词正则复核语义；
# 正则命中请示类条件只触发一次补核。


@pytest.mark.asyncio
async def test_future_senior_consultation_uses_one_recheck_and_keeps_conditional():
    body = "患者要求出院，请示上级医师后可办理出院"
    # approved 引文须为整句（2026-11-18 合同变更）；本测验证补核一次后保留 conditional，替身首轮改给整句。
    client = SequencedClient(
        _payload("approved", body),
        _payload("conditional", body),
    )

    result = await extract_discharge_approval((
        DischargeApprovalInput("doc_01", "daily_course_record", body),
    ), client)

    assert result.state == "ready"
    assert result.assertions[0].opinion == "conditional"
    # 同句两次“出院”可能混有不同主体，按句子结构判身份未定。
    assert result.assertions[0].role == "unknown"
    assert result.llm_call_count == len(client.calls) == 2
    assert result.total_tokens == 36
    assert all(call[1] == {
        "max_completion_tokens": MAX_COMPLETION_TOKENS,
        "allow_length_retry": False,
    } for call in client.calls)


@pytest.mark.asyncio
async def test_model_approval_kept_after_one_recheck_is_not_overridden_by_regex():
    body = "请示上级医师后可办理出院"
    approved = _payload("approved", body)
    client = SequencedClient(approved, approved)

    result = await extract_discharge_approval((
        DischargeApprovalInput("doc_01", "daily_course_record", body),
    ), client)

    assert result.state == "ready"
    assert result.assertions[0].opinion == "approved"
    assert result.assertions[0].role == "senior"
    assert result.llm_call_count == len(client.calls) == 2


@pytest.mark.asyncio
async def test_completed_senior_approval_needs_no_recheck():
    body = "经请示上级医师并获同意后，安排今日出院"
    client = SequencedClient(_payload("approved", body))

    result = await extract_discharge_approval((
        DischargeApprovalInput("doc_01", "daily_course_record", body),
    ), client)

    assert result.state == "ready"
    assert result.assertions[0].opinion == "approved"
    assert result.assertions[0].role == "senior"
    assert result.llm_call_count == len(client.calls) == 1
    assert result.total_tokens == 18


_D1_APPROVED_TEXT = "主任医师查房：患者恢复良好，同意今日出院。"
_D2_CONDITIONAL_TEXT = "上级医师查房后指示：复查血常规后出院。"


class _BatchRepairClient:
    """首轮返回两份文书结果，次轮对补核调用注入超时、非法 JSON、伪造引文或成功结果。"""

    def __init__(self, first_items: list[dict[str, object]], second_outcome: object):
        self.first_items = first_items
        self.second_outcome = second_outcome
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def generate(self, prompt: str, **kwargs: object) -> dict[str, object]:
        self.calls.append((prompt, kwargs))
        is_passage = PASSAGE_SCHEMA_VERSION in prompt
        schema_version = PASSAGE_SCHEMA_VERSION if is_passage else SCHEMA_VERSION
        if len(self.calls) == 1:
            content = json.dumps(
                {"schema_version": schema_version, "items": self.first_items},
                ensure_ascii=False,
            )
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                "_api_time": 0.02,
            }
        if isinstance(self.second_outcome, Exception):
            raise self.second_outcome
        if isinstance(self.second_outcome, str):
            content = self.second_outcome
        else:
            content = json.dumps(
                {"schema_version": schema_version, "items": self.second_outcome},
                ensure_ascii=False,
            )
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            "_api_time": 0.03,
        }


def _batch_first_items(*, numbered_passages: bool) -> list[dict[str, object]]:
    if numbered_passages:
        return [
            {
                "local_doc_id": "doc_01",
                "opinion": "approved",
                "role": "senior",
                "passage_id": "doc_01:1",
            },
            {
                "local_doc_id": "doc_02",
                "opinion": "approved",
                "role": "senior",
                "passage_id": "doc_02:1",
            },
        ]
    return [
        {"local_doc_id": "doc_01", "opinion": "approved", "quote": _D1_APPROVED_TEXT},
        {"local_doc_id": "doc_02", "opinion": "approved", "quote": _D2_CONDITIONAL_TEXT},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("numbered_passages", [False, True], ids=["quote-mode", "passage-mode"])
@pytest.mark.parametrize(
    ("second_outcome", "expected_reason"),
    [
        (TimeoutError("synthetic repair timeout"), "model_timeout"),
        ("{invalid-json", "model_invalid_output"),
    ],
    ids=["repair-timeout", "repair-invalid-json"],
)
async def test_repair_failure_preserves_verified_assertions_and_marks_failed_docs(
    numbered_passages: bool,
    second_outcome: object,
    expected_reason: str,
) -> None:
    documents = (
        DischargeApprovalInput("doc_01", "senior_course_record", _D1_APPROVED_TEXT),
        DischargeApprovalInput("doc_02", "daily_course_record", _D2_CONDITIONAL_TEXT),
    )
    client = _BatchRepairClient(_batch_first_items(numbered_passages=numbered_passages), second_outcome)

    result = await extract_discharge_approval(
        documents, client, numbered_passages=numbered_passages,
    )

    assert result.state == "technical_error"
    assert result.reason_code == expected_reason
    assert result.llm_call_count == len(client.calls) == 2
    assert '"local_doc_id":"doc_02"' in client.calls[1][0]
    assert '"local_doc_id":"doc_01"' not in client.calls[1][0]
    # D1 首轮已核验为 approved，必须保留；D2 补核失败，单独记录在 failed_doc_ids 中。
    assert len(result.assertions) == 1
    assert result.assertions[0].local_doc_id == "doc_01"
    assert result.assertions[0].role == "senior"
    assert result.assertions[0].opinion == "approved"
    assert result.assertions[0].quote == _D1_APPROVED_TEXT
    assert result.failed_doc_ids == ("doc_02",)
    assert {a.local_doc_id for a in result.assertions}.isdisjoint(result.failed_doc_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("numbered_passages", [False, True], ids=["quote-mode", "passage-mode"])
async def test_repair_success_behavior_unchanged_for_mixed_batch(numbered_passages: bool) -> None:
    documents = (
        DischargeApprovalInput("doc_01", "senior_course_record", _D1_APPROVED_TEXT),
        DischargeApprovalInput("doc_02", "daily_course_record", _D2_CONDITIONAL_TEXT),
    )
    repaired_d2 = (
        [{"local_doc_id": "doc_02", "opinion": "conditional", "role": "senior", "passage_id": "doc_02:1"}]
        if numbered_passages
        else [{"local_doc_id": "doc_02", "opinion": "conditional", "quote": _D2_CONDITIONAL_TEXT}]
    )
    client = _BatchRepairClient(_batch_first_items(numbered_passages=numbered_passages), repaired_d2)

    result = await extract_discharge_approval(
        documents, client, numbered_passages=numbered_passages,
    )

    assert result.state == "ready"
    assert result.reason_code == "discharge_approval_extracted"
    assert result.llm_call_count == len(client.calls) == 2
    assert result.failed_doc_ids == ()
    assert [(a.local_doc_id, a.role, a.opinion, a.quote) for a in result.assertions] == [
        ("doc_01", "senior", "approved", _D1_APPROVED_TEXT),
        ("doc_02", "senior", "conditional", _D2_CONDITIONAL_TEXT),
    ]


@pytest.mark.asyncio
async def test_repair_fabricated_quote_still_rejected_while_preserving_d1() -> None:
    documents = (
        DischargeApprovalInput("doc_01", "senior_course_record", _D1_APPROVED_TEXT),
        DischargeApprovalInput("doc_02", "daily_course_record", _D2_CONDITIONAL_TEXT),
    )
    client = _BatchRepairClient(
        _batch_first_items(numbered_passages=False),
        [{"local_doc_id": "doc_02", "opinion": "approved", "quote": "上级医师已同意今日出院。"}],
    )

    result = await extract_discharge_approval(documents, client, numbered_passages=False)

    assert result.state == "technical_error"
    assert result.reason_code == "model_invalid_output"
    assert result.llm_call_count == len(client.calls) == 2
    assert [a.local_doc_id for a in result.assertions] == ["doc_01"]
    assert result.failed_doc_ids == ("doc_02",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_outcome", "expected_state", "expected_reason"),
    [
        (TimeoutError("synthetic repair timeout"), CustomerFinalState.TECHNICAL_ERROR, "model_timeout"),
        ("{invalid-json", CustomerFinalState.TECHNICAL_ERROR, "model_invalid_output"),
        (
            [{"local_doc_id": "doc_01", "opinion": "conditional", "role": "senior", "passage_id": "doc_01:1"}],
            CustomerFinalState.COMPLIANT,
            "requirement_satisfied",
        ),
    ],
    ids=["repair-timeout", "repair-invalid-json", "repair-succeeds"],
)
async def test_08_02_02_rule_contract_on_batch_repair_outcome(
    second_outcome: object,
    expected_state: CustomerFinalState,
    expected_reason: str,
) -> None:
    # discharge_family 按 daily_course_record (doc_01) -> senior_course_record (doc_02) 排序送检。
    # 规则合同未授权在 doc_01 补核失败时仅凭 doc_02 已核验断言推定合规，须保守维持 technical_error；
    # 仅在补核成功后，由已核验的 doc_02 支撑 compliant。
    client = _BatchRepairClient(
        [
            {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
            {"local_doc_id": "doc_02", "opinion": "approved", "role": "senior", "passage_id": "doc_02:1"},
        ],
        second_outcome,
    )
    execution, reduced = await _evaluate(
        "LX0609-08-02-02",
        {
            "inpat_registration": ({"patient_status": "出院", "discharge_datetime": "2026-07-03 12:00:00"},),
            "discharge_record": ({"record_time": "2026-07-03 12:00:00"},),
            "senior_course_record": ({
                "document_id": "d1-senior-approved",
                "record_time": "2026-07-03 08:00:00",
                "record_content": _D1_APPROVED_TEXT,
            },),
            "daily_course_record": ({
                "document_id": "d2-daily-conditional",
                "record_time": "2026-07-03 09:00:00",
                "record_content": _D2_CONDITIONAL_TEXT,
            },),
        },
        llm_client=client,
    )

    assert reduced.final_state is expected_state
    assert reduced.reason_code == expected_reason
    assert execution.llm_call_count == len(client.calls) == 2
    assert '"local_doc_id":"doc_01"' in client.calls[1][0]
    assert '"local_doc_id":"doc_02"' not in client.calls[1][0]
    if expected_state is CustomerFinalState.COMPLIANT:
        facts = dict(execution.customer_display_facts)["LX0609-08-02-02"]
        assert facts["checked_source"] == "senior_course_record"
        assert facts["approval_path"] == "senior_approval"
    else:
        assert "LX0609-08-02-02" not in dict(execution.customer_display_facts)
