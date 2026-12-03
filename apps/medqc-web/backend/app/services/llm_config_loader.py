"""
LLM 配置加载服务
数据库仅保存 provider/model/custom_parameters；
连接信息默认由部署配置注入；超级管理员的加密连接覆盖仅用于新运行时。
"""
from typing import Dict, Any, Optional
import hashlib
import logging
import os
import threading

from ..core.supabase_client import get_supabase
from ..core.settings import get_settings
from ..storage.memory import llm_configs
from . import llm_endpoint_settings as endpoints
from .llm_execution_concurrency import (
    concurrency_from_custom_parameters,
    with_execution_concurrency_defaults,
)
from .llm_dispatch.provider_profiles import (
    ProviderConfigurationError,
    SUPPORTED_PROVIDER_CODES,
    dispatch_runtime_fields,
    strata_is_explicitly_configured,
    validate_provider_code,
)

logger = logging.getLogger(__name__)

_USER_LLM_CONFIGS_TABLE_UNAVAILABLE = False
QC_USE_SELECTED_MODEL_KEY = "qc_use_selected_model"
_CLIENT_RELOAD_LOCK = threading.RLock()


def _deployed_provider_codes() -> tuple[str, ...]:
    """返回当前环境允许暴露和使用的 provider 列表。"""
    settings = get_settings()
    configured_visible = tuple(
        str(code or "").strip().lower()
        for code in settings.LLM_VISIBLE_PROVIDERS
        if str(code or "").strip()
    )
    unsupported = tuple(
        code for code in configured_visible if code not in SUPPORTED_PROVIDER_CODES
    )
    if unsupported:
        raise ProviderConfigurationError("LLM visible provider list is invalid")
    visible = tuple(dict.fromkeys(configured_visible))
    if visible:
        return visible

    env_name = str(settings.ENV or os.getenv("ENV") or "development").strip().lower()
    if env_name == "production":
        production = ("alibaba", "deepseek", "ollama")
        if strata_is_explicitly_configured(settings):
            return (*production, "strata")
        return production
    legacy = tuple(code for code in SUPPORTED_PROVIDER_CODES if code != "strata")
    if strata_is_explicitly_configured(settings):
        return (*legacy, "strata")
    return legacy


def get_enabled_provider_codes() -> tuple[str, ...]:
    return endpoints.enabled_codes(_deployed_provider_codes())


def get_default_provider_code() -> str:
    """返回当前环境默认 provider。"""
    settings = get_settings()
    enabled = get_enabled_provider_codes()
    default_code = str(settings.LLM_DEFAULT_PROVIDER or "").strip().lower()
    if default_code and default_code not in SUPPORTED_PROVIDER_CODES:
        raise ProviderConfigurationError("unsupported default LLM provider")
    if default_code and default_code not in enabled:
        raise ProviderConfigurationError("default LLM provider is not enabled")
    if default_code in enabled:
        return default_code
    env_name = str(settings.ENV or os.getenv("ENV") or "development").strip().lower()
    if env_name == "production" and "ollama" in enabled:
        return "ollama"
    if "alibaba" in enabled:
        return "alibaba"
    if "deepseek" in enabled:
        return "deepseek"
    if not enabled:
        raise ProviderConfigurationError("no LLM provider enabled")
    return enabled[0]


def build_provider_runtime_config(
    provider_code: str,
    model_code: Optional[str] = None,
    custom_parameters: Optional[Dict[str, Any]] = None,
    *,
    dispatch_mode: Optional[str] = None,
    gateway_profile: Optional[str] = None,
) -> Dict[str, Any]:
    """根据 provider/model 组合生成实际运行时配置。"""
    settings = get_settings()
    endpoint_state = endpoints.snapshot()
    enabled = endpoints.enabled_codes(_deployed_provider_codes(), endpoint_state)
    requested_code = (provider_code or get_default_provider_code()).strip().lower()
    code = validate_provider_code(requested_code)
    if code == "local_openai":
        raise ProviderConfigurationError("local_openai requires the controlled call-point policy")
    params = with_execution_concurrency_defaults(custom_parameters, settings=settings)

    if code not in enabled:
        raise ProviderConfigurationError("explicit LLM provider is not enabled")

    if code == "strata":
        from .luxian_0609.llm_role_routing import parse_role_models

        if any(provider != code for provider, _model in parse_role_models(getattr(settings, "LLM_ROLE_MODELS", None)).values()):
            raise ProviderConfigurationError("local_provider_role_override_mismatch")
        if not strata_is_explicitly_configured(settings):
            raise ProviderConfigurationError("Strata provider is not fully configured")
        endpoint = str(settings.STRATA_API_ENDPOINT or "").strip()
        api_key = str(settings.STRATA_API_KEY or "").strip() or None
        model = str(model_code or settings.STRATA_MODEL or "").strip()
        if not model:
            raise ProviderConfigurationError("Strata model is not configured")
        provider_name = "本地 Strata"
    elif code == "deepseek":
        endpoint = str(
            settings.DEEPSEEK_API_ENDPOINT
            or (
                settings.LLM_API_ENDPOINT
                if str(settings.LLM_DEFAULT_PROVIDER or "").strip().lower() == "deepseek"
                else ""
            )
            or ""
        ).strip()
        api_key = str(
            settings.DEEPSEEK_API_KEY
            or (
                settings.LLM_API_KEY
                if str(settings.LLM_DEFAULT_PROVIDER or "").strip().lower() == "deepseek"
                else None
            )
            or ""
        ).strip() or None
        default_model = (
            settings.LLM_MODEL
            if str(settings.LLM_DEFAULT_PROVIDER or "").strip().lower() == "deepseek"
            else "deepseek-v4-flash"
        )
        model = str(model_code or default_model or "deepseek-v4-flash").strip()
        provider_name = "DeepSeek"
    elif code == "siliconflow":
        endpoint = str(settings.SILICONFLOW_API_ENDPOINT or "").strip()
        api_key = str(settings.SILICONFLOW_API_KEY or "").strip() or None
        model = str(model_code or settings.LLM_MODEL or "Qwen/Qwen3.5-27B").strip()
        provider_name = "SiliconFlow"
    elif code == "ollama":
        endpoint = str(settings.OLLAMA_API_ENDPOINT or "").strip()
        api_key = str(settings.OLLAMA_API_KEY or "").strip() or None
        model = str(model_code or settings.OLLAMA_MODEL or "qwen2.5:7b-instruct").strip()
        provider_name = "内部 Ollama"
    elif code == "alibaba":
        endpoint = str(
            settings.DASHSCOPE_BASE_URL
            or (
                settings.LLM_API_ENDPOINT
                if str(settings.LLM_DEFAULT_PROVIDER or "").strip().lower() == "alibaba"
                else ""
            )
            or ""
        ).strip()
        api_key = str(
            settings.DASHSCOPE_API_KEY
            or (
                settings.LLM_API_KEY
                if str(settings.LLM_DEFAULT_PROVIDER or "").strip().lower() == "alibaba"
                else None
            )
            or ""
        ).strip() or None
        model = str(model_code or settings.LLM_MODEL or "qwen3.5-35b-a3b").strip()
        provider_name = "阿里云百炼"
    else:
        # validate_provider_code 已拦截未知值；这里禁止未来新增值意外落到云端。
        raise ProviderConfigurationError("LLM provider adapter is unavailable")

    runtime = {
        "api_endpoint": endpoint or None,
        "api_key": api_key,
        "model": model,
        "provider_code": code,
        "provider_name": provider_name,
        "timeout_seconds": settings.LLM_TIMEOUT_SECONDS,
        "allow_mock_when_unconfigured": settings.LLM_ALLOW_MOCK_WHEN_UNCONFIGURED,
        "custom_parameters": params,
    }
    runtime.update(
        dispatch_runtime_fields(
            settings,
            provider_code=code,
            dispatch_mode=dispatch_mode,
            gateway_profile=gateway_profile,
            model_code=model,
        )
    )
    return endpoints.apply(runtime, endpoint_state)


@endpoints.pinned_runtime
def build_adjudicator_runtime_config(
    base_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """生成正式质控二审运行时配置。

    二审默认可通过 LLM_ADJUDICATOR_MODEL 指向更稳的裁决模型；未配置时回退一审模型，
    保持既有部署兼容。新保存的百炼后台配置显式让正式质控跟随所选模型，
    不被旧环境裁决模型静默覆盖；未重新保存的历史配置沿用原行为。
    """
    settings = get_settings()
    base = dict(base_config or build_provider_runtime_config(get_default_provider_code()))
    provider_code = str(base.get("provider_code") or get_default_provider_code()).strip().lower()
    selected_model_for_qc = (provider_code == "alibaba"
                             and (base.get("custom_parameters") or {}).get(QC_USE_SELECTED_MODEL_KEY) is True)
    # 本地模型不沿用历史云端裁决模型名；未单独配置时使用后台选定模型。
    if selected_model_for_qc:
        adjudicator_model = ""
    elif provider_code == "strata":
        adjudicator_model = str(getattr(settings, "STRATA_ADJUDICATOR_MODEL", None) or "").strip()
    elif provider_code == "ollama":
        adjudicator_model = ""
    else:
        adjudicator_model = str(settings.LLM_ADJUDICATOR_MODEL or "").strip()
    model_code = adjudicator_model or str(base.get("model") or settings.LLM_MODEL or "qwen3.5-35b-a3b").strip()
    runtime = build_provider_runtime_config(
        provider_code=provider_code,
        model_code=model_code,
        custom_parameters=base.get("custom_parameters", {}) or {},
        dispatch_mode=base.get("dispatch_mode"),
        gateway_profile=base.get("gateway_profile") if model_code == base.get("model") else None,
    )
    source = ("backend_selected_model" if selected_model_for_qc else
              "env_adjudicator_model" if adjudicator_model else "fallback_first_pass_model")
    runtime.update(
        {
            "source": source,
            "config_name": "adjudicator",
            "model_role": "adjudicator",
            "adjudicator_model_source": source,
            "first_pass_model": str(base.get("model") or ""),
        }
    )
    return runtime


def build_local_model_runtime_config(
    provider_code: str, model_code: str, custom_parameters=None,
) -> Dict[str, Any]:
    """本地选型共用的配置校验；不连接模型、不改变服务商启用状态。"""
    if provider_code not in {"strata", "ollama"}:
        raise ProviderConfigurationError("unsupported local provider")
    runtime = build_provider_runtime_config(
        provider_code, model_code=model_code, custom_parameters=custom_parameters,
    )
    if not runtime.get("api_endpoint") or not runtime.get("model"):
        raise ProviderConfigurationError("local provider configuration incomplete")
    if provider_code == "strata":
        if runtime.get("dispatch_mode") != "gateway":
            raise ProviderConfigurationError("strata_requires_gateway")
    build_adjudicator_runtime_config(runtime)
    if runtime.get("dispatch_mode") == "gateway":
        # 复用实际出口的纯配置校验，覆盖URL、令牌长度和profile身份；不发HTTP。
        from .llm_dispatch.client import GatewayDispatchClient, GatewayDispatchError

        settings = get_settings()
        root = str(settings.LLM_GATEWAY_URL or "").strip().rstrip("/")
        try:
            GatewayDispatchClient._connection_settings(
                expected_profile=runtime["gateway_profile"],
                expected_endpoint_sha256=hashlib.sha256(root.encode("utf-8")).hexdigest(),
                provider_code=provider_code, model_code=runtime["model"],
            )
        except GatewayDispatchError as exc:
            raise ProviderConfigurationError("local gateway configuration incomplete") from exc
    return runtime


class LLMConfigLoader:
    """LLM 配置加载器，支持数据库配置 + env 注入敏感参数。"""

    @staticmethod
    async def load_config(
        config_name: str = "default",
        user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        加载 LLM 配置

        优先级：
        1. 数据库中的用户/全局配置（provider/model/custom_parameters）
        2. .env 文件默认配置（阿里云）
        """
        from starlette.concurrency import run_in_threadpool

        supabase = await run_in_threadpool(get_supabase)

        global _USER_LLM_CONFIGS_TABLE_UNAVAILABLE
        if supabase is not None and not _USER_LLM_CONFIGS_TABLE_UNAVAILABLE:
            try:
                config = await LLMConfigLoader._load_from_database(supabase, config_name, user_id)
                if config:
                    logger.info(
                        "✅ 从数据库加载 LLM 配置成功: config_name=%s user_id=%s provider=%s model=%s",
                        config_name,
                        user_id,
                        config.get("provider_code"),
                        config.get("model"),
                    )
                    return config
            except Exception as exc:
                if isinstance(exc, ProviderConfigurationError):
                    raise
                message = str(exc)
                if (
                    "user_llm_configs" in message
                    and (
                        "UndefinedTable" in message
                        or "does not exist" in message
                        or "不存在" in message
                        or "关系" in message
                    )
                ):
                    _USER_LLM_CONFIGS_TABLE_UNAVAILABLE = True
                    logger.warning(
                        "user_llm_configs 表不可用，本进程后续跳过数据库 LLM 配置查询，直接回退 env"
                    )
                else:
                    logger.error("llm_config_database_load_failed fail_closed=true")
                    raise ProviderConfigurationError(
                        "database LLM configuration read failed"
                    ) from None

        memory_config = LLMConfigLoader._load_from_memory(config_name=config_name, user_id=user_id)
        if memory_config:
            logger.info(
                "✅ 从内存配置加载 LLM 配置成功: config_name=%s user_id=%s provider=%s model=%s",
                config_name,
                user_id,
                memory_config.get("provider_code"),
                memory_config.get("model"),
            )
            return memory_config

        config = await run_in_threadpool(LLMConfigLoader._load_from_env)
        logger.info(
            "✅ 从 .env 文件加载 LLM 配置: provider=%s model=%s",
            config.get("provider_code"),
            config.get("model"),
        )
        return config

    @staticmethod
    async def _load_from_database(
        supabase,
        config_name: str,
        user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """仍逐次读取持久配置，完整同步读取链不阻塞Web事件循环。"""
        from starlette.concurrency import run_in_threadpool

        return await run_in_threadpool(
            LLMConfigLoader._read_database_config, supabase, config_name, user_id,
        )

    @staticmethod
    def _read_database_config(supabase, config_name: str, user_id: Optional[str] = None):
        """从数据库加载 provider/model/custom_parameters，再由 env 注入敏感参数。"""
        try:
            q = (
                supabase.table("public.user_llm_configs")
                .select("*")
                .eq("config_name", config_name)
                .eq("is_active", True)
            )

            if user_id:
                q = q.eq("user_id", user_id)
            else:
                q = q.is_("user_id", None)  # type: ignore[attr-defined]

            resp = q.order("updated_at", desc=True).limit(1).execute()
            if not resp.data:
                logger.debug("数据库中未找到配置: config_name=%s user_id=%s", config_name, user_id)
                return None

            db_config = resp.data[0]
            provider_code = str(
                db_config.get("provider_code")
                or db_config.get("provider_id")
                or ""
            ).strip().lower()
            if not provider_code:
                raise ProviderConfigurationError(
                    "database LLM provider identity is missing"
                )
            if provider_code not in SUPPORTED_PROVIDER_CODES:
                raise ProviderConfigurationError(
                    "database LLM provider is unsupported"
                )

            runtime = build_provider_runtime_config(
                provider_code=provider_code,
                model_code=str(
                    db_config.get("model_code")
                    or db_config.get("model_id")
                    or ""
                ).strip() or None,
                custom_parameters=db_config.get("custom_parameters", {}) or {},
            )
            runtime.update(
                {
                    "source": "database+env",
                    "config_id": db_config.get("id"),
                    "config_name": config_name,
                }
            )
            return runtime
        except Exception:
            logger.error("llm_config_database_query_failed")
            raise

    @staticmethod
    def _load_from_memory(
        config_name: str,
        user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """在无 Supabase 或保存回退内存时，从内存配置加载运行时配置。"""
        matched: list[Dict[str, Any]] = []
        for item in llm_configs.values():
            if str(item.get("config_name") or "").strip() != config_name:
                continue
            item_user_id = item.get("user_id")
            if user_id is not None:
                if item_user_id != user_id:
                    continue
            elif item_user_id is not None:
                continue
            matched.append(item)

        if not matched:
            return None

        matched.sort(key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)
        memory_config = matched[0]
        provider_code = str(
            memory_config.get("provider_code")
            or memory_config.get("provider_id")
            or (
                memory_config.get("provider", {}).get("provider_code")
                if isinstance(memory_config.get("provider"), dict)
                else memory_config.get("provider")
            )
            or ""
        ).strip().lower()
        if not provider_code:
            raise ProviderConfigurationError("memory LLM provider identity is missing")
        if provider_code not in SUPPORTED_PROVIDER_CODES:
            raise ProviderConfigurationError("memory LLM provider is unsupported")

        model_code = str(
            memory_config.get("model_code")
            or memory_config.get("model_id")
            or (
                memory_config.get("model", {}).get("model_code")
                if isinstance(memory_config.get("model"), dict)
                else memory_config.get("model")
            )
            or ""
        ).strip() or None

        runtime = build_provider_runtime_config(
            provider_code=provider_code,
            model_code=model_code,
            custom_parameters=memory_config.get("custom_parameters", {}) or {},
        )
        runtime.update(
            {
                "source": "memory+env",
                "config_id": memory_config.get("id"),
                "config_name": config_name,
            }
        )
        return runtime

    @staticmethod
    def _load_from_env() -> Dict[str, Any]:
        """从 .env 文件加载默认配置。"""
        settings = get_settings()
        custom_parameters: Dict[str, Any] = {
            "enable_thinking": settings.LLM_ENABLE_THINKING,
        }
        if (
            settings.LLM_ENABLE_THINKING
            and settings.LLM_THINKING_BUDGET is not None
        ):
            custom_parameters["thinking_budget"] = settings.LLM_THINKING_BUDGET
        if getattr(settings, "LLM_SUPPORTS_STRICT_JSON_SCHEMA", None) is not None:
            custom_parameters["supports_strict_json_schema"] = bool(
                settings.LLM_SUPPORTS_STRICT_JSON_SCHEMA
            )
        if getattr(settings, "LLM_STRUCTURED_DISABLE_THINKING", None) is not None:
            custom_parameters["structured_disable_thinking"] = bool(
                settings.LLM_STRUCTURED_DISABLE_THINKING
            )
        custom_parameters = with_execution_concurrency_defaults(
            custom_parameters,
            settings=settings,
        )
        runtime = build_provider_runtime_config(
            get_default_provider_code(),
            custom_parameters=custom_parameters,
        )
        runtime.update(
            {
                "source": "env",
                "config_name": "env_default",
            }
        )
        return runtime

    @staticmethod
    async def reload_config_for_service(
        service,
        config_name: str = "default",
        user_id: Optional[str] = None,
    ) -> bool:
        """为服务重新加载配置。"""
        try:
            config = await LLMConfigLoader.load_config(config_name, user_id)
            if not config:
                logger.warning("无法加载配置: config_name=%s user_id=%s", config_name, user_id)
                return False

            if hasattr(service, "client"):
                from .qc_llm_client import SichuanQCLLMClient

                if isinstance(service.client, SichuanQCLLMClient):
                    # 先构造并校验双方，避免切换失败留下半更新的在用客户端。
                    candidate = SichuanQCLLMClient(config)
                    adjudicator = SichuanQCLLMClient(build_adjudicator_runtime_config(config))
                    with _CLIENT_RELOAD_LOCK:
                        service.client = candidate
                        if hasattr(service, "adjudicator_client"):
                            service.adjudicator_client = adjudicator
                    return True

                client = service.client
                custom_params = config.get("custom_parameters", {}) or {}
                execution_concurrency = concurrency_from_custom_parameters(custom_params)

                # 先计算并校验全部目标字段，再在互斥锁内原子替换，异常时整体回滚，消除无锁半更新竞态。
                updates: Dict[str, Any] = {
                    "api_endpoint": config.get("api_endpoint"),
                    "api_key": config.get("api_key"),
                    "model": config.get("model") or getattr(client, "model", None),
                    "timeout_seconds": int(config.get("timeout_seconds") or getattr(client, "timeout_seconds", 120)),
                    "allow_mock_when_unconfigured": bool(
                        config.get(
                            "allow_mock_when_unconfigured",
                            getattr(client, "allow_mock_when_unconfigured", False),
                        )
                    ),
                    "config_source": str(config.get("source") or "unknown"),
                    "max_parallel_records": execution_concurrency.max_parallel_records,
                    "family_max_concurrency": execution_concurrency.family_max_concurrency,
                    "http_max_concurrency": execution_concurrency.http_max_concurrency,
                }
                if hasattr(client, "provider_code"):
                    updates["provider_code"] = str(config.get("provider_code") or "").strip().lower()
                if hasattr(client, "dispatch_mode"):
                    updates["dispatch_mode"] = str(config.get("dispatch_mode") or "direct")
                if hasattr(client, "gateway_profile"):
                    updates["gateway_profile"] = config.get("gateway_profile")
                if hasattr(client, "temperature"):
                    updates["temperature"] = float(custom_params.get("temperature", 0.2))
                if hasattr(client, "top_p"):
                    updates["top_p"] = float(custom_params.get("top_p", 0.9))
                if hasattr(client, "max_tokens"):
                    updates["max_tokens"] = int(custom_params.get("max_tokens", 16384))
                if hasattr(client, "enable_thinking"):
                    updates["enable_thinking"] = bool(custom_params.get("enable_thinking", False))
                if hasattr(client, "thinking_budget"):
                    updates["thinking_budget"] = custom_params.get("thinking_budget")
                if hasattr(client, "reasoning_effort"):
                    updates["reasoning_effort"] = str(custom_params.get("reasoning_effort") or "").strip().lower()

                with _CLIENT_RELOAD_LOCK:
                    sentinel = object()
                    previous = {attr: getattr(client, attr, sentinel) for attr in updates}
                    try:
                        for attr, value in updates.items():
                            setattr(client, attr, value)
                        if hasattr(client, "refresh_dispatch_identity"):
                            client.refresh_dispatch_identity()
                    except Exception:
                        for attr, old_value in previous.items():
                            if old_value is sentinel:
                                try:
                                    delattr(client, attr)
                                except Exception:
                                    pass
                            else:
                                try:
                                    setattr(client, attr, old_value)
                                except Exception:
                                    pass
                        raise

                logger.info(
                    "✅ 成功为服务重新加载配置: provider=%s model=%s source=%s",
                    config.get("provider_code"),
                    client.model,
                    client.config_source,
                )
                return True

            return False
        except ProviderConfigurationError:
            raise
        except Exception:
            logger.error("llm_config_reload_failed")
            return False
