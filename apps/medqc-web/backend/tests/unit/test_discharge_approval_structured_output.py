"""仅合成响应，验证实际包装链、请求载荷及 JSON 拒绝隐私边界。"""
import json

import jsonschema
import pytest

from app.services.luxian_0609.extended_document import discharge_approval_extraction as module
from app.services.luxian_0609.llm_prompt_privacy import wrap_luxian_0609_llm_client
from app.services.qc_llm_client import SichuanQCLLMClient


DOCUMENTS = (module.DischargeApprovalInput("doc_01", "senior_course_record", "主任医师同意出院。"),)
PAYLOAD = {"schema_version": module.SCHEMA_VERSION, "items": [
    {"local_doc_id": "doc_01", "opinion": "approved", "quote": "主任医师同意出院。"},
]}


def response(content):
    return {"choices": [{"finish_reason": "stop", "message": {"content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}}


@pytest.mark.asyncio
@pytest.mark.parametrize("model,has_schema", [("qwen3.8-flash", True), ("unknown-model", False)])
@pytest.mark.parametrize("numbered_passages", [False, True], ids=["legacy", "passages"])
async def test_schema_reaches_real_request_builder_through_privacy_wrapper(monkeypatch, model, has_schema, numbered_passages):
    reply = {"schema_version": module.PASSAGE_SCHEMA_VERSION, "items": [
        {"local_doc_id": "doc_01", "opinion": "approved", "role": "senior", "passage_id": "doc_01:1"},
    ]} if numbered_passages else PAYLOAD
    client = SichuanQCLLMClient({"api_endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_key": "synthetic-only", "provider_code": "alibaba", "model": model,
        "endpoint_settings_snapshot": {"version": 0, "providers": {}}})
    requests = []

    async def transport(**kwargs):
        requests.append(kwargs["payload"])
        return response(json.dumps(reply, ensure_ascii=False)), None

    monkeypatch.setattr(client, "_perform_observed_attempt", transport)
    result = await module.extract_discharge_approval(
        DOCUMENTS, wrap_luxian_0609_llm_client(client), numbered_passages=numbered_passages,
    )
    assert result.state == "ready" and result.assertions[0].quote == DOCUMENTS[0].text
    assert len(requests) == 1
    assert ("response_format" in requests[0]) is has_schema
    if has_schema:
        contract = requests[0]["response_format"]
        assert contract["type"] == "json_schema" and contract["json_schema"]["strict"] is True
        schema = contract["json_schema"]["schema"]
        jsonschema.Draft202012Validator.check_schema(schema)
        jsonschema.validate(reply, schema)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**reply, "private_extra": "not allowed"}, schema)


class FixedClient:
    def __init__(self, content):
        self.content, self.calls = content, 0
        self.prompts, self.kwargs_history = [], []

    async def generate(self, prompt, **kwargs):
        self.calls += 1
        self.prompts.append(prompt)
        self.kwargs_history.append(dict(kwargs))
        return response(self.content)


class SequencedClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0
        self.prompts, self.kwargs_history = [], []

    async def generate(self, prompt, **kwargs):
        idx = self.calls
        self.calls += 1
        self.prompts.append(prompt)
        self.kwargs_history.append(dict(kwargs))
        reply = self.replies[idx] if idx < len(self.replies) else self.replies[-1]
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.mark.asyncio
@pytest.mark.parametrize("content,reason,fenced", [
    ("", "json_empty", False),
    ("```json\n{invalid}\n```", "json_decode_error", True),
    ('{} PRIVATE-EXTRA-SENTINEL', "json_extra_data", False),
    ('{"private":"PRIVATE-SENTINEL",}', "json_decode_error", False),
    ('{"private":"PRIVATE-SENTINEL}', "json_unterminated_string", False),
])
async def test_safe_json_metadata_does_not_log_content_or_retry(content, reason, fenced, caplog):
    """异常 JSON/空响应在共享 2 次预算内最多触发 1 次有界 format_repair，禁止叠加网关重试且不泄露正文。"""
    client = FixedClient(content)
    result = await module.extract_discharge_approval(DOCUMENTS, client)
    assert (result.state, result.reason_code, result.llm_call_count) == ("technical_error", "model_invalid_output", 2)
    assert client.calls == 2 and not result.assertions
    assert (result.prompt_tokens, result.completion_tokens, result.total_tokens) == (20, 40, 60)
    assert all(call_kwargs.get("allow_length_retry") is False for call_kwargs in client.kwargs_history)
    assert "格式修复要求" not in client.prompts[0] and "格式修复要求" in client.prompts[1]
    assert f"reason={reason}" in caplog.text
    assert f"content_length={len(content)}" in caplog.text
    assert f"complete_code_fence={str(fenced).lower()}" in caplog.text
    assert "json_line=" in caplog.text and "json_column=" in caplog.text and "json_position=" in caplog.text
    assert "PRIVATE" not in caplog.text and DOCUMENTS[0].text not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_bad", [
    "",
    "```json\n{invalid}\n```",
    "{} PRIVATE-EXTRA-SENTINEL",
    '{"private":"PRIVATE-SENTINEL",}',
    '{"private":"PRIVATE-SENTINEL}',
])
async def test_bounded_format_repair_recovers_on_second_call_and_accounts_tokens(first_bad, caplog):
    """首次 JSON 格式错误在有界 1 次格式修复后返回合法结构时可恢复并累计两次 Token。"""
    client = SequencedClient([response(first_bad), response(json.dumps(PAYLOAD, ensure_ascii=False))])
    result = await module.extract_discharge_approval(DOCUMENTS, client)
    assert result.state == "ready"
    assert result.llm_call_count == client.calls == 2
    assert (result.prompt_tokens, result.completion_tokens, result.total_tokens) == (20, 40, 60)
    assert result.assertions[0].quote == DOCUMENTS[0].text
    assert "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_length_truncation_and_timeout_never_trigger_format_repair_retry():
    """finish_reason=length 截断与传输超时严格保持单次调用，不得触发 format_repair 重试。"""
    trunc_reply = {
        "choices": [{"finish_reason": "length", "message": {"content": '{"schema_version":'}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
    }
    trunc_client = SequencedClient([trunc_reply, response(json.dumps(PAYLOAD, ensure_ascii=False))])
    trunc_result = await module.extract_discharge_approval(DOCUMENTS, trunc_client)
    assert (trunc_result.state, trunc_result.reason_code, trunc_result.llm_call_count) == (
        "technical_error", "model_output_truncated", 1,
    )
    assert trunc_client.calls == 1 and not trunc_result.assertions

    timeout_client = SequencedClient([TimeoutError("synthetic timeout"), response(json.dumps(PAYLOAD, ensure_ascii=False))])
    timeout_result = await module.extract_discharge_approval(DOCUMENTS, timeout_client)
    assert (timeout_result.state, timeout_result.reason_code, timeout_result.llm_call_count) == (
        "technical_error", "model_timeout", 1,
    )
    assert timeout_client.calls == 1 and not timeout_result.assertions


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,suffix,expected_state", [
    ("```json\n", "\n```", "ready"),
    ("```\n", "\n```", "ready"),
    ("说明：\n```json\n", "\n```", "technical_error"),
    ("```json\n", "\n```\n附言", "technical_error"),
])
async def test_complete_code_fence_is_unwrapped_while_prose_around_fence_is_rejected(prefix, suffix, expected_state):
    body = json.dumps(PAYLOAD, ensure_ascii=False)
    client = FixedClient(f"{prefix}{body}{suffix}")
    result = await module.extract_discharge_approval(DOCUMENTS, client)
    assert result.state == expected_state
    if expected_state == "ready":
        assert result.assertions[0].quote == DOCUMENTS[0].text
    else:
        assert result.reason_code == "model_invalid_output" and not result.assertions


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    '{"schema_version":"x","schema_version":"y","items":[]}',
    json.dumps({"schema_version": module.SCHEMA_VERSION, "items": [
        {"local_doc_id": "doc_99", "opinion": "approved", "quote": "PRIVATE-QUOTE"}]}),
    json.dumps({"schema_version": module.SCHEMA_VERSION, "items": [
        {"local_doc_id": "doc_01", "opinion": "approved", "quote": "PRIVATE-QUOTE"}]}),
])
async def test_strict_duplicate_mapping_and_exact_quote_guards_remain(content):
    client = FixedClient(content)
    result = await module.extract_discharge_approval(DOCUMENTS, client)
    assert result.reason_code == "model_invalid_output" and not result.assertions
    assert client.calls == 1
