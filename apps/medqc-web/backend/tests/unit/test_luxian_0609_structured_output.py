"""0609 抽取器的结构化输出参数：只对声明能力的正式客户端关闭 thinking。"""
from __future__ import annotations

from app.services.luxian_0609.structured_output import (
    structured_output_kwargs,
    supports_strict_json_schema,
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

    # rule_077 只在 strict schema 可用时附加 response_format，避免触发百炼 27B 数组包裹 bug
    passages = {"p01": _EvidencePassage("ref-1", "合成鉴别诊断原文片段")}
    opts = _output_options(wrapped, passages)
    assert opts == {"enable_thinking": False}
    assert "response_format" not in opts

    # 强制思考但支持 strict schema 的模型：只发 response_format，不发 enable_thinking=False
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
