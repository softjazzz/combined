"""0609 结构化事实抽取的模型输出约束。

thinking 模式下模型偶尔把推理写进正文、JSON 前夹带分析，严格解析器会整批
拒收。客户端声明支持结构化输出时关闭 thinking；不附加 json_object 约束：
真实验证中 json_object 与关闭 thinking 叠加会让模型输出空的事实对象 {}。
不支持的客户端（含测试替身）参数保持不变，解析器始终严格、不放宽。
"""

from __future__ import annotations

import math
import re
from typing import Any

_COMPLETE_JSON_CODE_FENCE = re.compile(
    r"\s*```(?:json)?[ \t]*\r?\n([\s\S]*?)\r?\n```\s*",
    re.IGNORECASE,
)


def unwrap_complete_json_fence(content: str) -> str:
    """仅剥离整段唯一且闭合的 Markdown JSON 代码围栏，不放宽前后杂文或截断块。"""
    fenced = _COMPLETE_JSON_CODE_FENCE.fullmatch(content)
    return fenced.group(1) if fenced is not None else content


def supports_strict_json_schema(llm_client: Any) -> bool:
    capability = getattr(llm_client, "supports_strict_json_schema", None)
    try:
        return bool(capability()) if callable(capability) else False
    except Exception:
        return False


def supports_structured_disable_thinking(llm_client: Any) -> bool:
    capability = getattr(llm_client, "supports_structured_disable_thinking", None)
    if not callable(capability):
        capability = getattr(llm_client, "supports_strict_json_schema", None)
    try:
        return bool(capability()) if callable(capability) else False
    except Exception:
        return False


def structured_output_temperature(llm_client: Any) -> float | None:
    getter = getattr(llm_client, "structured_output_temperature", None)
    if not callable(getter):
        return None
    try:
        value = getter()
    except Exception:
        return None
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value) and 0.0 <= value <= 2.0:
        return float(value)
    return None


def structured_output_kwargs(llm_client: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if supports_structured_disable_thinking(llm_client):
        kwargs["enable_thinking"] = False
    temperature = structured_output_temperature(llm_client)
    if temperature is not None:
        kwargs["temperature"] = temperature
    return kwargs
