"""0609 抽取器的结构化输出参数：只对声明能力的正式客户端关闭 thinking。"""
from __future__ import annotations

import json
import jsonschema
import pytest

from app.services.luxian_0609.structured_output import (
    structured_output_kwargs,
    supports_strict_json_schema,
    unwrap_complete_json_fence,
)
from app.services.luxian_0609.llm_prompt_privacy import wrap_luxian_0609_llm_client
from app.services.luxian_0609.course_quality.rule_077 import _EvidencePassage, _output_options


class _Capable:
    def supports_strict_json_schema(self):
        return True


class _DisableThinkingOnly:
    def supports_strict_json_schema(self):
        return False

    def supports_structured_disable_thinking(self):
        return True


class _StrictOnlyForceThinking:
    def supports_strict_json_schema(self):
        return True

    def supports_structured_disable_thinking(self):
        return False


class _Incapable:
    def supports_strict_json_schema(self):
        return False


class _Broken:
    def supports_strict_json_schema(self):
        raise RuntimeError("capability probe failed")


def test_capable_client_disables_thinking_without_json_object_constraint():
    # json_object 与关闭 thinking 叠加会让真实模型输出空事实对象，因此不附加。
    assert structured_output_kwargs(_Capable()) == {"enable_thinking": False}
    assert supports_strict_json_schema(_Capable()) is True


def test_decoupled_disable_thinking_and_strict_schema_capabilities():
    client = _DisableThinkingOnly()
    wrapped = wrap_luxian_0609_llm_client(client)
    assert structured_output_kwargs(wrapped) == {"enable_thinking": False}
    assert supports_strict_json_schema(wrapped) is False

    # rule_077 保留小预算思考，且只在 strict schema 可用时附加 response_format
    passages = {"p01": _EvidencePassage("ref-1", "合成鉴别诊断原文片段")}
    opts = _output_options(wrapped, passages)
    assert opts == {"enable_thinking": True, "thinking_budget": 256}
    assert "response_format" not in opts

    # 强制思考但支持 strict schema 的模型：只发 response_format，不发思考控制参数
    forced = wrap_luxian_0609_llm_client(_StrictOnlyForceThinking())
    assert structured_output_kwargs(forced) == {}
    assert supports_strict_json_schema(forced) is True
    forced_opts = _output_options(forced, passages)
    assert "enable_thinking" not in forced_opts
    assert forced_opts["response_format"]["type"] == "json_schema"


def test_other_clients_keep_default_kwargs():
    for client in (_Incapable(), _Broken(), object(), None):
        assert structured_output_kwargs(client) == {}
        assert supports_strict_json_schema(client) is False


def test_unwrap_complete_json_fence_strict_boundaries():
    assert unwrap_complete_json_fence('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert unwrap_complete_json_fence('  ```JSON\r\n{"a": 1}\r\n```  ') == '{"a": 1}'
    assert unwrap_complete_json_fence('```\n{"a": 1}\n```') == '{"a": 1}'
    # 前后夹杂解释文本或未闭合围栏，保持原样交给严格解析器拒收
    prose = '说明如下：\n```json\n{"a": 1}\n```'
    assert unwrap_complete_json_fence(prose) == prose
    trailing = '```json\n{"a": 1}\n```\n以上。'
    assert unwrap_complete_json_fence(trailing) == trailing
    unclosed = '```json\n{"a": 1}'
    assert unwrap_complete_json_fence(unclosed) == unclosed


@pytest.mark.asyncio
async def test_malignancy_pathology_and_discharge_med_fences_and_strict_schema():
    from app.services.luxian_0609.malignancy_fact import (
        MalignancyFactResolver,
        MalignancySource,
        SCHEMA_VERSION as MALIGNANCY_SCHEMA,
    )
    from app.services.luxian_0609.pathology_documentation_extraction import (
        PathologyDocument,
        PathologyEvent,
        SCHEMA_VERSION as PATHOLOGY_SCHEMA,
        extract_pathology_documentation_facts,
    )
    from app.services.luxian_0609.extended_document.discharge_medication_extraction import (
        SCHEMA_VERSION as DISCHARGE_MED_SCHEMA,
        extract_discharge_medications,
    )

    class _StubClient:
        def __init__(self, content: str, *, strict: bool) -> None:
            self._content = content
            self._strict = strict
            self.calls: list[dict] = []

        def supports_strict_json_schema(self) -> bool:
            return self._strict

        def supports_structured_disable_thinking(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs):
            self.calls.append(dict(kwargs))
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": self._content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
                "_api_time": 0.1,
            }

    # 1) malignancy_fact: 接受完整围栏 + strict 客户端附带合法 json_schema；拒绝夹带杂文
    mal_payload = {"schema_version": MALIGNANCY_SCHEMA, "results": [{"ref": "D01", "state": "explicit_nonmalignant"}]}
    mal_fenced = f"```json\n{json.dumps(mal_payload, ensure_ascii=False)}\n```"
    mal_strict = _StubClient(mal_fenced, strict=True)
    mal_sources = (MalignancySource("diagnosis", "present", ({"diagnosis_name": "合成良性诊断"},)),)
    mal_res = await MalignancyFactResolver(mal_strict).resolve(mal_sources)
    assert mal_res.state == "absent"
    assert len(mal_strict.calls) == 1
    mal_rf = mal_strict.calls[0]["response_format"]
    assert mal_rf["type"] == "json_schema"
    jsonschema.validate(mal_payload, mal_rf["json_schema"]["schema"])

    mal_nonstrict = _StubClient(mal_fenced, strict=False)
    assert (await MalignancyFactResolver(mal_nonstrict).resolve(mal_sources)).state == "absent"
    assert "response_format" not in mal_nonstrict.calls[0]

    mal_prose = _StubClient("分析如下：\n" + mal_fenced, strict=False)
    assert (await MalignancyFactResolver(mal_prose).resolve(mal_sources)).state == "technical_error"

    # 2) pathology_documentation_extraction: strict 客户端附带合法 json_schema，非 strict 不附带
    path_payload = {
        "schema_version": PATHOLOGY_SCHEMA,
        "events": [{"event": "e1", "state": "documented", "document": "d1", "quote": "病理示慢性炎症"}],
    }
    path_strict = _StubClient(f"```json\n{json.dumps(path_payload, ensure_ascii=False)}\n```", strict=True)
    path_res = await extract_pathology_documentation_facts(
        sampling=False,
        events=(PathologyEvent("e1", "胃窦组织", "慢性炎症", "2026-01-02 10:00"),),
        documents=(PathologyDocument("doc-1", "病程记录", "2026-01-03 09:00", "今日查看病理示慢性炎症。"),),
        llm_client=path_strict,
    )
    assert path_res.state == "ready"
    path_rf = path_strict.calls[0]["response_format"]
    assert path_rf["type"] == "json_schema"
    jsonschema.validate(path_payload, path_rf["json_schema"]["schema"])

    path_nonstrict = _StubClient(json.dumps(path_payload, ensure_ascii=False), strict=False)
    assert (await extract_pathology_documentation_facts(
        sampling=False,
        events=(PathologyEvent("e1", "胃窦组织", "慢性炎症", "2026-01-02 10:00"),),
        documents=(PathologyDocument("doc-1", "病程记录", "2026-01-03 09:00", "今日查看病理示慢性炎症。"),),
        llm_client=path_nonstrict,
    )).state == "ready"
    assert "response_format" not in path_nonstrict.calls[0]

    # 3) discharge_medication_extraction: 接受完整围栏 + strict 客户端附带合法 json_schema；拒绝夹带杂文
    med_text = "出院带药：阿司匹林肠溶片 100mg 口服 每日1次。"
    med_payload = {
        "schema_version": DISCHARGE_MED_SCHEMA,
        "state": "medications_present",
        "items": [
            {
                "drug_name": {"state": "present", "quote": "阿司匹林肠溶片"},
                "dose": {"judgement": "complete", "quote": "100mg", "evidence_quote": "阿司匹林肠溶片 100mg"},
                "route": {"state": "present", "quote": "口服"},
                "medication_time": {"state": "present", "quote": "每日1次"},
            }
        ],
    }
    med_fenced = f"```json\n{json.dumps(med_payload, ensure_ascii=False)}\n```"
    med_strict = _StubClient(med_fenced, strict=True)
    med_res = await extract_discharge_medications(med_text, med_strict)
    assert med_res.state == "ready"
    med_rf = med_strict.calls[0]["response_format"]
    assert med_rf["type"] == "json_schema"
    jsonschema.validate(med_payload, med_rf["json_schema"]["schema"])

    med_nonstrict = _StubClient(med_fenced, strict=False)
    assert (await extract_discharge_medications(med_text, med_nonstrict)).state == "ready"
    assert "response_format" not in med_nonstrict.calls[0]

    med_prose = _StubClient("说明：\n" + med_fenced, strict=False)
    assert (await extract_discharge_medications(med_text, med_prose)).state == "technical_error"
