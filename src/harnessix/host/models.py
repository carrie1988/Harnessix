"""由产品配置创建模型。"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import httpx2
from langchain_core.language_models.chat_models import BaseChatModel

from harnessix.models.proxy import model_request_proxy
from harnessix.models.silence import AttentiveTransport
from harnessix.product_config.contracts import (
    ModelProfile,
    ProviderDefinition,
    effective_thinking,
)
from harnessix.product_config.profile_options import effort_wire_value

if TYPE_CHECKING:
    from harnessix.coding.compatible_chat import ThinkingFormat

# 用户没有配置重试次数时，服务故障至少尝试几次。
_ATTEMPTS = 6
# 配置中的思考协议与请求参数格式的对应关系。
_THINKING_FORMATS: dict[str, ThinkingFormat] = {
    "dashscope_enable_thinking": "enable_thinking",
    "deepseek_thinking_type": "thinking_type",
    "vllm_chat_template": "chat_template_kwargs",
}


def chat_model(
    provider: ProviderDefinition, profile: ModelProfile, api_key: str, *, retries: int | None = None
) -> BaseChatModel:
    """创建一个模型。

    Args:
        provider: 模型服务。
        profile: 模型与它的参数。
        api_key: 密钥。
        retries: 服务故障时最多重试几次；None 表示用户没有配置。

    Returns:
        模型。
    """
    attempts = max(profile.max_attempts, _ATTEMPTS) if retries is None else retries + 1
    common: dict[str, Any] = {
        "model": profile.model,
        "base_url": provider.base_url,
        "api_key": api_key,
        "http_async_client": _client(provider, profile),
        # 重试由本项目负责，这样界面能显示进度；关闭 SDK 自带的重试。
        "max_retries": 0,
        "attempts": attempts,
        "retry_delay_s": profile.retry_delay_seconds,
        "attempt_timeout_s": profile.timeout_seconds,
        # 静默由传输层按字节限制，见 `_client`。
        "stream_chunk_timeout": None,
        "stream_usage": True,
        "repair_arguments": provider.repair_tool_arguments,
        "unquote_arguments": provider.normalize_tool_arguments,
        "profile": {"max_input_tokens": profile.context_window_tokens}
        if profile.context_window_tokens
        else None,
    }
    # 只加载用到的 SDK，启动能快约 0.2 秒。
    if provider.kind == "anthropic":
        from harnessix.coding.claude_chat import ClaudeChat

        return ClaudeChat(max_tokens_to_sample=profile.max_output_tokens, **common)
    from harnessix.coding.compatible_chat import CompatibleChat

    return CompatibleChat(**common, **_compatible_options(provider, profile))


def _compatible_options(provider: ProviderDefinition, profile: ModelProfile) -> dict[str, Any]:
    """得出兼容 OpenAI 的服务特有的参数。

    Args:
        provider: 模型服务。
        profile: 模型与它的参数。

    Returns:
        `CompatibleChat` 的参数。
    """
    protocol, mode = provider.thinking_protocol, effective_thinking(profile, provider)
    options: dict[str, Any] = {}
    if profile.thinking_budget_tokens is not None:
        options["thinking_budget"] = profile.thinking_budget_tokens
    elif effort := effort_wire_value(protocol, profile.thinking_effort):
        options["reasoning_effort"] = effort
    limit = profile.max_output_tokens
    named = provider.output_token_parameter == "max_tokens"
    return {
        # 同步客户端用不到，但创建时会读取代理的环境变量，不支持其中的地址时报错，否则输出警告。
        "http_client": httpx2.Client(trust_env=False),
        "http_socket_options": (),
        # LangChain 会把 max_tokens 改名为 max_completion_tokens，有的服务只认旧名称。
        **({"extra_body": {"max_tokens": limit}} if named else {"max_completion_tokens": limit}),
        "thinking_format": _THINKING_FORMATS.get(protocol or ""),
        "thinks": mode != "off",
        "thinks_with_tools_only": mode == "tool_steps",
        "thinking_options": options,
        "omit_tool_choice": provider.omit_tool_choice,
    }


def _client(provider: ProviderDefinition, profile: ModelProfile) -> httpx2.AsyncClient:
    """创建 HTTP 客户端。代理按用户配置或环境变量决定，自行部署的服务不经过代理。

    Args:
        provider: 模型服务。
        profile: 模型与它的参数。

    Returns:
        客户端，随模型一起使用到进程结束。
    """
    proxy = model_request_proxy(
        provider.base_url, os.environ, configured=provider.proxy_url, direct=provider.self_hosted
    )
    # 建立连接与等待首个字节也受静默时限约束。LangChain 会覆盖客户端自己的超时，因此不设置。
    transport = AttentiveTransport(connection(proxy), profile.io_timeout_seconds)
    return httpx2.AsyncClient(transport=transport, trust_env=False)


def connection(proxy: str | None) -> httpx2.AsyncBaseTransport:
    """创建与模型服务的连接。

    Args:
        proxy: 代理地址；None 表示直连。

    Returns:
        传输层，不读取环境变量中的代理。
    """
    return httpx2.AsyncHTTPTransport(proxy=proxy, trust_env=False)
