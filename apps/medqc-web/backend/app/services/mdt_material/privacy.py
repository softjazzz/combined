"""所有 MDT 模型调用共用的封包、隐私检查及统计边界。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from time import monotonic

from ..luxian_0609.llm_prompt_privacy import (
    assert_no_known_identity,
    assert_no_known_identity_in_model_request,
    is_luxian_0609_privacy_block,
    redact_luxian_0609_patient_privacy,
)
from ..luxian_0609.privacy_request_scope import (
    current_luxian_0609_redaction_identities,
    luxian_0609_case_identity_scope,
)
from ..patient_panorama_service import _scrub_known_identifiers


class PrivacyBlocked(RuntimeError):
    def __init__(self):
        super().__init__("mdt_privacy_blocked")


class ModelFailure(RuntimeError):
    def __init__(self):
        super().__init__("mdt_model_failed")


class GenerationRevoked(PermissionError):
    """排队期间停用或撤权，禁止按上游故障重试。"""


@dataclass(frozen=True, repr=False)
class IdentityScope:
    case_coordinates: tuple[str, str, str]
    identity_values: tuple[str, ...] = field(repr=False)
    binding_key: str = ""


def identities(identity: IdentityScope) -> tuple[str, ...]:
    """完整病例三键不能代替实际采集的身份值，旧源的绑定键允许空字符串。"""
    if (
        not isinstance(identity, IdentityScope)
        or not isinstance(identity.binding_key, str)
        or not isinstance(identity.case_coordinates, tuple)
        or len(identity.case_coordinates) != 3
        or not isinstance(identity.identity_values, tuple)
        or not all(
            isinstance(s, str) and s.strip() for s in (*identity.case_coordinates, *identity.identity_values)
        )
    ):
        raise PrivacyBlocked()
    coords = tuple(s.strip() for s in identity.case_coordinates)
    values = tuple(s.strip() for s in identity.identity_values)
    if not any(len(v) >= 2 and v not in coords for v in values):
        raise PrivacyBlocked()
    return tuple(dict.fromkeys((*coords, *values)))


def scrub(value, values: tuple[str, ...]):
    if isinstance(value, str):
        return _scrub_known_identifiers(
            redact_luxian_0609_patient_privacy(value, identity_values=values), values
        )
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [scrub(item, values) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: scrub(item, values) for key, item in value.items()}
    if value is None or type(value) in (int, float, bool):
        return value
    raise PrivacyBlocked()


def preflight_document(content: str, values: tuple[str, ...]) -> str:
    """分段前检查整篇，分段边界不得使未标注姓名或转义标识绕过出站检查。"""
    try:
        safe = scrub(content, values)
        assert_no_known_identity(safe, values)
        return safe
    except Exception:
        raise PrivacyBlocked() from None


def model_key(client) -> str:
    """仅使用模型标识，不将端点、令牌或客户端对象写入统计与缓存。"""
    name = getattr(client, "model", None)
    return name if isinstance(name, str) else ""


# 不允许任意模型标签进入统计或错误日志。
_LIMITS = {
    "suggestions": 3000,
    "extract": 8192,
    "draft": 24576,
    "compress": 16384,
    "supplement": 8192,
    "repair": 8192,
}


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(value):
    raise ValueError


async def call_json(
    stage: str,
    payload: dict,
    identity: IdentityScope,
    *,
    client,
    thinking=False,
    stats=None,
    max_tokens: int | None = None,
) -> dict:
    """单次 JSON 对象请求。客户端的各次 HTTP 尝试仍受同一病例作用域保护。"""
    if (
        stage not in _LIMITS
        or not isinstance(payload, dict)
        or "stage" in payload
        or (thinking and stage != "draft")
    ):
        raise ModelFailure()
    values = identities(identity)
    options = dict(
        max_completion_tokens=min(_LIMITS[stage], max_tokens or _LIMITS[stage]),
        allow_length_retry=False,
        temperature=0.0,
        enable_thinking=thinking,
        response_format={"type": "json_object"},
    )
    try:
        with luxian_0609_case_identity_scope(
            case_coordinates=identity.case_coordinates, identity_provider=lambda: values
        ):
            effective = tuple(current_luxian_0609_redaction_identities())
            body = {"stage": stage, **scrub(payload, effective)}
            prompt = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            assert_no_known_identity_in_model_request(
                {"messages": [{"role": "user", "content": prompt}], **options}, effective
            )
            started = monotonic()
            if stats is not None:
                info = stats.setdefault("stages", {}).setdefault(
                    stage,
                    dict(
                        model=model_key(client),
                        calls=0,
                        thinking=thinking,
                        elapsed_ms=0,
                        prompt_tokens=0,
                        completion_tokens=0,
                    ),
                )
                info["calls"] += 1
            try:
                response = await client.generate(prompt, **options)
            except GenerationRevoked:
                raise
            except Exception as exc:
                if is_luxian_0609_privacy_block(exc):
                    raise PrivacyBlocked() from None
                raise ModelFailure() from None
            finally:
                if stats is not None:
                    info["elapsed_ms"] += round((monotonic() - started) * 1000)
    except (ModelFailure, GenerationRevoked):
        raise
    except Exception:
        raise PrivacyBlocked() from None
    try:
        if stats is not None:
            usage = response.get("usage") or {}
            for key, alias in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
                count = usage.get(key, usage.get(alias, 0))
                if type(count) is int and count >= 0:
                    info[key] += count
        choice = response["choices"][0]
        if response.get("_mock") or choice.get("finish_reason") not in ("stop", None):
            raise ValueError
        result = json.loads(
            choice["message"]["content"], object_pairs_hook=_object, parse_constant=_invalid_constant
        )
        if not isinstance(result, dict):
            raise ValueError
        assert_no_known_identity(result, effective)
        if scrub(result, effective) != result:
            raise PrivacyBlocked()
        return result
    except Exception as exc:
        if is_luxian_0609_privacy_block(exc) or isinstance(exc, PrivacyBlocked):
            raise PrivacyBlocked() from None
        raise ModelFailure() from None
