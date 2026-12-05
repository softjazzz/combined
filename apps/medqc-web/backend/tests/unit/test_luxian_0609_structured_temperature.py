"""LX0609 结构化抽取温度控制（LLM_STRUCTURED_TEMPERATURE）单元测试。"""
from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

import app.services.qc_llm_client as qc_llm_client_module
from app.core.settings import Settings, clear_settings_snapshot
from app.services.llm_observability import (
    LLMObservabilityRecorder,
    NullLLMCallEventStore,
)
from app.services.luxian_0609.course_quality.rule_077 import (
    _EvidencePassage,
    _output_options as rule_077_output_options,
)
from app.services.luxian_0609.exam_finding_analysis import (
    _analysis_output_kwargs,
)
from app.services.luxian_0609.llm_prompt_privacy import (
    EXTRACTION_TEMPERATURE,
    wrap_luxian_0609_llm_client,
)
from app.services.luxian_0609.structured_output import (
    structured_output_kwargs,
    structured_output_temperature,
    supports_structured_disable_thinking,
)
from app.services.qc_llm_client import SichuanQCLLMClient


@pytest.fixture(autouse=True)
def _reset_settings_cache(monkeypatch):
    monkeypatch.delenv("LLM_STRUCTURED_TEMPERATURE", raising=False)
    monkeypatch.setenv("JWT_SECRET", "test-jwt-secret-for-unit-tests")
    # 隔离本地开发 .env 中可能配置的 LLM_STRUCTURED_TEMPERATURE，保证“未设置”单测稳定可复现。
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    clear_settings_snapshot()
    yield
    clear_settings_snapshot()


def _base_config(**overrides: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "api_endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_key": "sk-test",
        "model": "qwen4-35b-a3b",
        "provider_code": "alibaba",
        "source": "unit_test",
    }
    cfg.update(overrides)
    return cfg


def test_settings_structured_temperature_parsing_and_validation(monkeypatch):
    assert Settings(_env_file=None).LLM_STRUCTURED_TEMPERATURE is None
    assert Settings(_env_file=None).llm_diagnostics()["structured_temperature"] is None

    for empty_val in ("", "   "):
        monkeypatch.setenv("LLM_STRUCTURED_TEMPERATURE", empty_val)
        assert Settings(_env_file=None).LLM_STRUCTURED_TEMPERATURE is None

    for raw, expected in (("0", 0.0), ("0.0", 0.0), ("0.1", 0.1), ("2.0", 2.0)):
        monkeypatch.setenv("LLM_STRUCTURED_TEMPERATURE", raw)
        s = Settings(_env_file=None)
        assert s.LLM_STRUCTURED_TEMPERATURE == expected
        assert isinstance(s.LLM_STRUCTURED_TEMPERATURE, float)
        assert s.llm_diagnostics()["structured_temperature"] == expected

    for invalid in ("-0.01", "2.01", "nan", "inf", "-inf", "abc"):
        monkeypatch.setenv("LLM_STRUCTURED_TEMPERATURE", invalid)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, LLM_STRUCTURED_TEMPERATURE=True)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, LLM_STRUCTURED_TEMPERATURE=False)


def test_client_structured_output_temperature_resolution_and_precedence(monkeypatch):
    recorder = LLMObservabilityRecorder(store=NullLLMCallEventStore())

    # Unset env and config -> None
    c_unset = SichuanQCLLMClient(_base_config(), observability_recorder=recorder)
    assert c_unset.structured_output_temperature() is None

    # Env init and config init pick up LLM_STRUCTURED_TEMPERATURE=0.0
    monkeypatch.setenv("LLM_STRUCTURED_TEMPERATURE", "0.0")
    clear_settings_snapshot()
    c_from_env_cfg = SichuanQCLLMClient(_base_config(), observability_recorder=recorder)
    assert c_from_env_cfg.structured_output_temperature() == 0.0

    # custom_parameters overrides env; top-level config overrides custom_parameters
    c_custom = SichuanQCLLMClient(
        _base_config(custom_parameters={"structured_temperature": 0.15}),
        observability_recorder=recorder,
    )
    assert c_custom.structured_output_temperature() == 0.15

    c_top = SichuanQCLLMClient(
        _base_config(
            structured_temperature=0.0,
            custom_parameters={"structured_temperature": 0.3},
        ),
        observability_recorder=recorder,
    )
    assert c_top.structured_output_temperature() == 0.0

    # Invalid override rejected
    for bad in (-0.1, 2.5, True, float("nan"), "not-a-float"):
        with pytest.raises(ValueError, match="structured_temperature"):
            SichuanQCLLMClient(
                _base_config(structured_temperature=bad),
                observability_recorder=recorder,
            )


def test_client_role_clones_forward_structured_temperature(monkeypatch):
    recorder = LLMObservabilityRecorder(store=NullLLMCallEventStore())
    parent = SichuanQCLLMClient(
        _base_config(structured_temperature=0.05),
        observability_recorder=recorder,
    )
    # Inject synthetic task role and legacy role runtimes to test forwarding without DB/endpoint lookups.
    child_runtime = _base_config(model="qwen3.8-flash", model_role="fact_extraction")
    parent._task_role_runtimes["fact_extraction"] = child_runtime
    parent._legacy_role_runtimes["exam_finding_analysis"] = _base_config(
        model="qwen3.8-flash",
        model_role="adjudicator",
        legacy_role_runtimes={},
        task_role_runtimes={},
        task_role_identity=None,
    )

    task_child = parent.for_task_role("fact_extraction")
    assert task_child is not parent
    assert task_child.structured_output_temperature() == 0.05

    legacy_child = parent.for_legacy_role("exam_finding_analysis")
    assert legacy_child is not parent
    assert legacy_child.structured_output_temperature() == 0.05


@pytest.mark.asyncio
async def test_privacy_wrapper_forwards_structured_temperature_and_preserves_defaults():
    class _TempDelegate:
        def __init__(self, configured_temp: float | None):
            self._configured_temp = configured_temp
            self.calls: list[dict[str, Any]] = []

        def supports_strict_json_schema(self) -> bool:
            return True

        def supports_structured_disable_thinking(self) -> bool:
            return True

        def structured_output_temperature(self) -> float | None:
            return self._configured_temp

        async def generate(self, prompt: str, *, temperature: float | None = None, **kwargs):
            self.calls.append({"temperature": temperature, **kwargs})
            return {"choices": [{"message": {"content": "{}"}}]}

    # Unset -> structured_output_temperature() is None, structured_output_kwargs omits "temperature",
    # and wrapper still defaults to EXTRACTION_TEMPERATURE (0.0) on generate.
    d_unset = _TempDelegate(None)
    w_unset = wrap_luxian_0609_llm_client(d_unset)
    assert w_unset.structured_output_temperature() is None
    assert structured_output_kwargs(w_unset) == {"enable_thinking": False}
    await w_unset.generate("合成提示", **structured_output_kwargs(w_unset))
    assert d_unset.calls == [{"enable_thinking": False, "temperature": EXTRACTION_TEMPERATURE}]

    # Configured to 0.0 -> emitted by structured_output_kwargs and forwarded cleanly.
    d_zero = _TempDelegate(0.0)
    w_zero = wrap_luxian_0609_llm_client(d_zero)
    assert w_zero.structured_output_temperature() == 0.0
    assert structured_output_kwargs(w_zero) == {"enable_thinking": False, "temperature": 0.0}
    await w_zero.generate("合成提示", **structured_output_kwargs(w_zero))
    assert d_zero.calls == [{"enable_thinking": False, "temperature": 0.0}]

    # Configured to 0.15 -> wrapper respects configured temperature even if caller omits kwargs.
    d_custom = _TempDelegate(0.15)
    w_custom = wrap_luxian_0609_llm_client(d_custom)
    assert w_custom.structured_output_temperature() == 0.15
    assert structured_output_kwargs(w_custom) == {"enable_thinking": False, "temperature": 0.15}
    await w_custom.generate("合成提示")
    assert d_custom.calls == [{"temperature": 0.15}]


def test_structured_output_kwargs_and_thinking_callers_with_temperature():
    class _Stub:
        def __init__(self, *, strict: bool, disable_thinking: bool, temp: Any):
            self._strict = strict
            self._disable = disable_thinking
            self._temp = temp

        def supports_strict_json_schema(self) -> bool:
            return self._strict

        def supports_structured_disable_thinking(self) -> bool:
            return self._disable

        def structured_output_temperature(self):
            return self._temp

    class _BrokenTemp:
        def supports_strict_json_schema(self) -> bool:
            return True

        def structured_output_temperature(self):
            raise RuntimeError("boom")

    passages = {"p01": _EvidencePassage("ref-1", "合成鉴别诊断原文片段")}

    # Unset temperature -> no "temperature" key emitted anywhere
    c_unset = _Stub(strict=True, disable_thinking=True, temp=None)
    assert structured_output_temperature(c_unset) is None
    assert structured_output_kwargs(c_unset) == {"enable_thinking": False}
    assert _analysis_output_kwargs(c_unset) == {"enable_thinking": True, "thinking_budget": 1000}
    r77_unset = rule_077_output_options(c_unset, passages)
    assert r77_unset["enable_thinking"] is True
    assert r77_unset["thinking_budget"] == 256
    assert "temperature" not in r77_unset

    # Configured 0.0 -> emitted cleanly on structured AND thinking-enabled callers
    c_zero = _Stub(strict=True, disable_thinking=True, temp=0.0)
    assert structured_output_temperature(c_zero) == 0.0
    assert structured_output_kwargs(c_zero) == {"enable_thinking": False, "temperature": 0.0}
    assert _analysis_output_kwargs(c_zero) == {
        "enable_thinking": True,
        "thinking_budget": 1000,
        "temperature": 0.0,
    }
    r77_zero = rule_077_output_options(c_zero, passages)
    assert r77_zero["enable_thinking"] is True
    assert r77_zero["thinking_budget"] == 256
    assert r77_zero["temperature"] == 0.0

    # Forced-thinking client with temp=0.0 must NOT falsely enable_thinking control
    c_forced = _Stub(strict=True, disable_thinking=False, temp=0.0)
    assert supports_structured_disable_thinking(c_forced) is False
    assert structured_output_kwargs(c_forced) == {"temperature": 0.0}
    assert _analysis_output_kwargs(c_forced) == {"temperature": 0.0}
    r77_forced = rule_077_output_options(c_forced, passages)
    assert "enable_thinking" not in r77_forced
    assert r77_forced["temperature"] == 0.0
    assert r77_forced["response_format"]["type"] == "json_schema"

    # Broken or invalid temperature getters fall back safely to None
    assert structured_output_temperature(_BrokenTemp()) is None
    assert structured_output_kwargs(_BrokenTemp()) == {"enable_thinking": False}
    for invalid in (True, False, -0.5, 2.5, float("nan"), "0.0"):
        c_bad = _Stub(strict=False, disable_thinking=False, temp=invalid)
        assert structured_output_temperature(c_bad) is None
        assert structured_output_kwargs(c_bad) == {}


@pytest.mark.asyncio
async def test_client_generate_forwards_zero_temperature_without_falsy_drop(monkeypatch):
    sent_payloads: list[dict[str, Any]] = []

    async def fake_safe_post_json(**kwargs: Any) -> dict[str, Any]:
        sent_payloads.append(dict(kwargs["payload"]))
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        }

    monkeypatch.setattr(qc_llm_client_module, "safe_post_json", fake_safe_post_json)
    monkeypatch.setenv("LLM_STRUCTURED_TEMPERATURE", "0.0")
    clear_settings_snapshot()

    client = SichuanQCLLMClient(
        _base_config(custom_parameters={"temperature": 0.2}),
        observability_recorder=LLMObservabilityRecorder(store=NullLLMCallEventStore()),
    )
    assert client.temperature == 0.2
    assert client.structured_output_temperature() == 0.0

    # 1) Explicit temperature=0.0 via structured_output_kwargs must send 0.0 (NOT fall back to 0.2)
    await client.generate("structured prompt", **structured_output_kwargs(client))
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["temperature"] == 0.0
    assert sent_payloads[0]["enable_thinking"] is False

    # 2) Without temperature override, generate keeps client default (0.2)
    await client.generate("default prompt")
    assert len(sent_payloads) == 2
    assert sent_payloads[1]["temperature"] == 0.2

    # 3) Invalid temperature values are rejected
    for bad in (-0.1, 2.1, True, False, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="temperature"):
            await client.generate("bad temp", temperature=bad)
