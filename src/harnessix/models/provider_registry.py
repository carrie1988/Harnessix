"""Provider种类注册表：从协议种类到“构造这种协议的Provider”的函数。

产品装配（`product_runtime.provider_bundle`）、冒烟验收（`smoke.runner`）都经`create_provider`构造Provider，
不按协议种类写分支；`tests/governance/test_provider_kind_registry.py`检查`harnessix.models`包之外没有
协议种类的字面量，也没有对具体适配器或具体配置类的导入。

新增一种模型协议的登记点全部在`harnessix.models`包内：

1. `models.config`：`ProviderKind`加一个取值；新增这种协议的连接配置类（`ModelHTTPConfig`的子类，
   声明`proxy_url`字段）；`PROVIDER_KIND_TRAITS`加一条静态特征；
2. 新增这种协议的适配器模块：实现`ModelProvider`，并支持`async with`（退出时关闭自己的HTTP客户端）；
3. 本模块：新增一个构造函数，在`PROVIDER_CONSTRUCTORS`加一条。

适配器模块与代理传输都在构造函数内部导入：进程只加载实际用到的那一种协议的SDK；没有安装对应SDK时，
`ImportError`在调用`create_provider`时抛出，而不是在导入本模块时抛出。

不负责：把产品配置换算成连接配置（`product_runtime.provider_bundle`）；选择代理地址（`models.proxy`）。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType, TracebackType
from typing import Final, Protocol, Self

from harnessix.models.config import (
    AnthropicConfig,
    ModelHTTPConfig,
    OpenAIChatConfig,
    ProviderKind,
)
from harnessix.models.contracts import ModelProvider


class ManagedModelProvider(ModelProvider, Protocol):
    """注册表构造出的Provider：实现模型端口，并拥有自己的HTTP客户端。

    调用方用完必须关闭它：用`async with`，或调用实例自己的`aclose`。两个内置适配器
    （`OpenAIChatProvider`、`AnthropicProvider`）都满足本协议。
    """

    async def __aenter__(self) -> Self:
        """进入`async with`，返回Provider自身。

        Returns:
            Provider自身。
        """
        ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出`async with`时关闭HTTP客户端，不吞掉异常。

        Args:
            exc_type: `async with`块内抛出的异常类型；没有异常时为None。
            exc: `async with`块内抛出的异常；没有异常时为None。
            traceback: 该异常的回溯；没有异常时为None。
        """
        ...


# 一种协议的构造函数：参数依次是连接配置、宿主注入的API Key（None表示从配置指定的环境变量读取）、
# 代理地址（None表示直连）。
ProviderConstructor = Callable[[ModelHTTPConfig, str | None, str | None], ManagedModelProvider]


def _expect_config[ConfigT: ModelHTTPConfig](
    config: ModelHTTPConfig, expected: type[ConfigT]
) -> ConfigT:
    """确认连接配置属于某种协议自己的配置类。

    Args:
        config: 调用方交来的连接配置。
        expected: 这种协议的配置类。

    Returns:
        原配置对象，类型收窄为`expected`。

    Raises:
        TypeError: 配置不是`expected`的实例（调用方把一种协议的配置交给了另一种协议）。
    """
    if not isinstance(config, expected):
        raise TypeError(f"Provider配置必须是{expected.__name__}")
    return config


def _create_openai_chat(
    config: ModelHTTPConfig, api_key: str | None, proxy: str | None
) -> ManagedModelProvider:
    """构造OpenAI Chat Completions及兼容端点的Provider。

    Args:
        config: 连接配置，必须是`OpenAIChatConfig`。
        api_key: 宿主注入的API Key；None表示从`config.api_key_env`指定的环境变量读取。
        proxy: 代理地址；None表示直连，沿用Provider默认的传输。

    Returns:
        尚未进入`async with`的`OpenAIChatProvider`。

    Raises:
        ImportError: 没有安装`openai` SDK。
        TypeError: `config`不是`OpenAIChatConfig`。
        ValueError: API Key缺失或格式无效，或进程环境里设置了`OPENAI_CUSTOM_HEADERS`。
    """
    from harnessix.models.openai_chat import OpenAIChatProvider
    from harnessix.models.proxy import openai_proxy_transport

    return OpenAIChatProvider(
        _expect_config(config, OpenAIChatConfig),
        api_key=api_key,
        transport=openai_proxy_transport(proxy),
    )


def _create_anthropic(
    config: ModelHTTPConfig, api_key: str | None, proxy: str | None
) -> ManagedModelProvider:
    """构造Anthropic Messages端点的Provider。

    Args:
        config: 连接配置，必须是`AnthropicConfig`。
        api_key: 宿主注入的API Key；None表示从`config.api_key_env`指定的环境变量读取。
        proxy: 代理地址；None表示直连，沿用Provider默认的传输。

    Returns:
        尚未进入`async with`的`AnthropicProvider`。

    Raises:
        ImportError: 没有安装`anthropic` SDK。
        TypeError: `config`不是`AnthropicConfig`。
        ValueError: API Key缺失或格式无效，或进程环境里设置了`ANTHROPIC_CUSTOM_HEADERS`。
    """
    from harnessix.models.anthropic import AnthropicProvider
    from harnessix.models.proxy import anthropic_proxy_transport

    return AnthropicProvider(
        _expect_config(config, AnthropicConfig),
        api_key=api_key,
        transport=anthropic_proxy_transport(proxy),
    )


# 注册表：每种协议一条。只读；键集合必须与`ProviderKind`的取值、`PROVIDER_KIND_TRAITS`的键完全相同。
PROVIDER_CONSTRUCTORS: Final[Mapping[ProviderKind, ProviderConstructor]] = MappingProxyType(
    {
        "openai_chat": _create_openai_chat,
        "anthropic": _create_anthropic,
    }
)


def create_provider(
    kind: ProviderKind,
    config: ModelHTTPConfig,
    *,
    api_key: str | None = None,
    proxy: str | None = None,
) -> ManagedModelProvider:
    """按协议种类构造Provider；对应的SDK在这里才导入。

    Args:
        kind: 已通过合同校验的协议种类。
        config: 这种协议的连接配置，必须是`PROVIDER_KIND_TRAITS[kind].config_model`的实例。
        api_key: 宿主注入的API Key；None表示Provider从`config.api_key_env`指定的环境变量读取。
        proxy: `models.proxy.model_request_proxy`选出的代理地址；None表示直连。

    Returns:
        尚未进入`async with`的Provider；调用方负责关闭。

    Raises:
        KeyError: `kind`没有登记在`PROVIDER_CONSTRUCTORS`中。
        ImportError: 这种协议的SDK没有安装。
        TypeError: `config`不是这种协议的配置类。
        ValueError: API Key缺失或格式无效，或进程环境里设置了这种协议的自定义Header变量。
    """
    return PROVIDER_CONSTRUCTORS[kind](config, api_key, proxy)
