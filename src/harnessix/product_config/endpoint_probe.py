"""显式启用的模型端点在线探测：可达、模型存在、工具调用参数可解析。

只用于`harnessix code doctor --probe-model`；启动预检保持离线。探测请求很小（一次模型列表、
一次带单个工具的补全），不携带工作区内容；API Key只放在请求头，不进入结果。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from harnessix.models.proxy import model_request_proxy, unsupported_proxy_notice

if TYPE_CHECKING:
    from harnessix.product_config.contracts import ProviderDefinition

# warning：端点可用，但需要调整配置或环境才能正常工作（如开启工具参数还原、换掉不支持的代理）。
ProbeStatus = Literal["passed", "warning", "failed"]

# 补全探测请求里唯一的工具（OpenAI Chat工具格式）：参数`items`是字符串数组。探测据此判断
# 端点交回的工具参数是真正的JSON数组，还是被编码成了字符串。
_TOOL = {
    "type": "function",
    "function": {
        "name": "record_items",
        "description": "Record the requested items.",
        "parameters": {
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "string"}}},
            "required": ["items"],
            "additionalProperties": False,
        },
    },
}
# 补全探测的用户消息：要求模型以两个固定字符串调用`record_items`，不要用文本回答。
_PROMPT = 'Call record_items with items ["alpha", "beta"]. Do not answer in text.'


@dataclass(frozen=True)
class EndpointProbe:
    """一步在线探测的结果，由`harnessix code doctor --probe-model`逐条展示。

    Attributes:
        check: 探测的是什么：`proxy`、`endpoint`（模型列表请求失败）、`model`或`tool_call`。
        status: 结论。
        detail: 给用户看的说明；请求失败时只有异常类型名，不含响应正文与凭据。
        seconds: 这一步耗时（秒）。
    """

    check: str
    status: ProbeStatus
    detail: str
    seconds: float


def _request(
    url: str,
    api_key: str,
    body: dict[str, Any] | None,
    timeout_seconds: float,
    proxy_url: str | None,
) -> Any:
    """发一次带Bearer凭据的请求（body为None时是GET，否则是POST JSON），返回解析后的JSON。

    Args:
        url: 完整的请求地址。
        api_key: API Key明文，只放进`Authorization`请求头。
        body: POST的JSON请求体；`None`表示发GET请求。
        timeout_seconds: 连接与读取的时限，单位秒。
        proxy_url: 请求所经的HTTP(S)代理地址；`None`表示直连，两种情况都不读取系统代理。

    Returns:
        响应正文按JSON解析出的值，形状不做检查。

    Raises:
        urllib.error.URLError: 连接失败或HTTP错误状态（`HTTPError`是它的子类）。
        OSError: 超时等网络错误。
        ValueError: 响应正文不是合法JSON。
    """
    # 只经调用方选定的代理（与实际模型请求同一规则），不读取系统代理，避免探测通过而任务连不上。
    proxies = {} if proxy_url is None else {"http": proxy_url, "https": proxy_url}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    request = urllib.request.Request(
        url,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with opener.open(request, timeout=timeout_seconds) as response:
        return json.loads(response.read())


def probe_chat_endpoint(
    base_url: str,
    model: str,
    api_key: str,
    *,
    extra_body: dict[str, Any] | None = None,
    timeout_seconds: float = 300.0,
    proxy_url: str | None = None,
) -> list[EndpointProbe]:
    """依次探测模型列表与工具调用；前一步失败时不再继续。

    会向端点发出真实请求：一次`/models`，模型在列表里时再发一次带单个工具的`/chat/completions`
    （可能计费）。网络与解析失败不抛出，记为失败的探测结果。

    Args:
        base_url: OpenAI兼容端点的地址。
        model: 要探测的模型名。
        api_key: API Key明文，只放进请求头。
        extra_body: 并入补全请求体的额外字段（如思考开关），可覆盖默认字段。
        timeout_seconds: 每次请求的时限，单位秒。
        proxy_url: 请求所经的代理；None表示直连，不读取系统代理。

    Returns:
        按探测顺序排列的结果，一到两项。
    """

    base = base_url.rstrip("/")
    results: list[EndpointProbe] = []
    # 第一步：模型列表。`started`是本步开始的单调时钟读数，单位秒，用来算耗时。
    started = time.monotonic()
    try:
        listed = _request(f"{base}/models", api_key, None, timeout_seconds, proxy_url)
        names = {item.get("id") for item in listed.get("data", []) if isinstance(item, dict)}
    except (OSError, ValueError, AttributeError, TypeError, urllib.error.URLError) as error:
        # AttributeError、TypeError：响应不是预期形状（列表不是对象、data为null、id不可哈希）。
        results.append(
            EndpointProbe("endpoint", "failed", type(error).__name__, time.monotonic() - started)
        )
        return results
    found = model in names
    results.append(
        EndpointProbe(
            "model",
            "passed" if found else "failed",
            "已列出" if found else f"端点未列出该模型（共{len(names)}个）",
            time.monotonic() - started,
        )
    )
    if not found:
        return results

    # 第二步：带单个工具的补全请求；`max_tokens`是输出上限，单位是Provider报告的
    # Token数。
    started = time.monotonic()
    body = {
        "model": model,
        "messages": [{"role": "user", "content": _PROMPT}],
        "tools": [_TOOL],
        "max_tokens": 256,
        "temperature": 0,
        **(extra_body or {}),
    }
    try:
        reply = _request(f"{base}/chat/completions", api_key, body, timeout_seconds, proxy_url)
        calls = reply["choices"][0]["message"].get("tool_calls") or []
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
        urllib.error.URLError,
    ) as error:
        results.append(
            EndpointProbe("tool_call", "failed", type(error).__name__, time.monotonic() - started)
        )
        return results
    # 第三步：检查第一个工具调用的参数；只看第一个调用。
    seconds = time.monotonic() - started
    if not calls:
        results.append(EndpointProbe("tool_call", "failed", "模型未发起工具调用", seconds))
        return results
    try:
        arguments = json.loads(calls[0]["function"]["arguments"])
    except (KeyError, TypeError, ValueError):
        results.append(EndpointProbe("tool_call", "failed", "工具参数不是合法JSON", seconds))
        return results
    items = arguments.get("items") if isinstance(arguments, dict) else None
    if isinstance(items, list):
        results.append(EndpointProbe("tool_call", "passed", "数组参数类型正确", seconds))
    elif isinstance(items, str):
        # 端点把数组编码成JSON字符串：需要Provider开启normalize_tool_arguments。
        results.append(
            EndpointProbe(
                "tool_call", "warning", "数组参数被编码成字符串，需开启工具参数还原", seconds
            )
        )
    else:
        results.append(EndpointProbe("tool_call", "failed", "工具参数缺少items", seconds))
    return results


def probe_provider_endpoint(
    provider: ProviderDefinition,
    model: str,
    api_key: str,
    environ: Mapping[str, str],
    *,
    extra_body: dict[str, Any] | None = None,
) -> list[EndpointProbe]:
    """按与实际模型请求相同的规则选代理后探测；只有SOCKS等不支持的代理时先给出警告。

    Args:
        provider: 端点定义：地址、显式代理与自托管声明。
        model: 要探测的模型名。
        api_key: API Key明文。
        environ: 选代理所用的环境。
        extra_body: 并入补全请求体的额外字段；`None`表示不加。

    Returns:
        环境里有不支持的代理时，第一项是`proxy`警告；其后是`probe_chat_endpoint`的一到两项
        结果。网络与解析失败不抛出。
    """

    proxy = model_request_proxy(
        provider.base_url, environ, configured=provider.proxy_url, direct=provider.self_hosted
    )
    notice = unsupported_proxy_notice(environ)
    warnings = [] if notice is None else [EndpointProbe("proxy", "warning", notice, 0.0)]
    return warnings + probe_chat_endpoint(
        provider.base_url, model, api_key, extra_body=extra_body, proxy_url=proxy
    )
