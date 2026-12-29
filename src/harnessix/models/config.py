"""模型服务端点的规则：地址与本机代理的校验，以及每种接口协议的固定特征。

配置合同、诊断、配置向导与命令行都按特征判断，不比较协议种类的名称。

不负责：按环境变量选择代理（`models.proxy`）；创建模型（`host.models`）。
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Final, Literal
from urllib.parse import SplitResult, urlsplit

from pydantic import Field

# 允许明文HTTP的本机回环主机名（urlsplit去掉IPv6方括号后的形式）。
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# 用户显式声明自托管时可用的内网范围：RFC1918、CGNAT（Tailscale等）与IPv6 ULA。
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
)
# 按惯例只在局域网或内网解析的域名后缀（mDNS的`.local`、RFC 8375的`.home.arpa`等），比较前主机名
# 转为小写并去掉末尾的点。
_PRIVATE_NAME_SUFFIXES = (".local", ".lan", ".internal", ".intranet", ".home.arpa")


def is_private_network_host(hostname: str | None) -> bool:
    """回环之外的内网主机：私网IP、单段主机名或内网专用后缀；公网IP和公网域名一律为否。

    判断顺序：
    1. 空值或本机回环（`LOOPBACK_HOSTS`）为否；
    2. 能解析为IP地址时，落在`_PRIVATE_NETWORKS`任一网段内为是；
    3. 否则按主机名处理：转小写、去掉末尾的点后，不含点（单段名）或以`_PRIVATE_NAME_SUFFIXES`
       之一结尾为是。

    Args:
        hostname: `urlsplit`给出的主机名（IPv6不带方括号）；None表示URL没有主机名。

    Returns:
        是内网主机时为真；回环、公网IP、公网域名与None为假。
    """

    if not hostname or hostname in LOOPBACK_HOSTS:
        return False
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        name = hostname.lower().rstrip(".")
        return bool(name) and ("." not in name or name.endswith(_PRIVATE_NAME_SUFFIXES))
    return any(address in network for network in _PRIVATE_NETWORKS)


def validate_endpoint_url(value: str, *, private_network: bool = False) -> str:
    """校验并规范模型端点；明文HTTP只限本机回环，或已显式声明的内网自托管端点。

    端点必须是HTTPS（本机回环，或`private_network`为真时的内网主机也可以是HTTP），有主机名，端口
    合法，且不带用户信息、查询串、fragment或任何空白字符。

    Args:
        value: 配置里的端点URL。
        private_network: 端点是否已声明为内网自托管端点；为真时内网主机允许明文HTTP。

    Returns:
        去掉末尾`/`后的URL。

    Raises:
        ValueError: 端口不合法（由标准库抛出），或端点不满足上述要求。
    """

    url = urlsplit(value)
    # 访问 port 触发标准库对非数字和越界端口的验证。
    _ = url.port
    is_plain_http_allowed = url.hostname in LOOPBACK_HOSTS or (
        private_network and is_private_network_host(url.hostname)
    )
    is_allowed_scheme = url.scheme == "https" or (url.scheme == "http" and is_plain_http_allowed)
    if not is_allowed_scheme or _has_forbidden_url_parts(url, value):
        raise ValueError(
            "端点必须是无用户信息、查询串或 fragment 的 HTTPS URL"
            "（本机回环或已声明的内网自托管端点可用 HTTP）"
        )
    return value.rstrip("/")


def _has_forbidden_url_parts(url: SplitResult, value: str) -> bool:
    """端点URL是否缺少主机名，或带有用户名、密码、查询串、fragment或空白字符。

    Args:
        url: `value`的拆分结果。
        value: 原始URL文本，用于检查空白字符。

    Returns:
        有任一不允许的部分时为真。
    """
    return (
        not url.hostname
        or url.username is not None
        or url.password is not None
        or bool(url.query)
        or bool(url.fragment)
        or any(character.isspace() for character in value)
    )


def with_validated_base_url(data: object) -> object:
    """校验端点并换成规范形式，供配置合同在逐字段校验之前使用。

    Args:
        data: 原始输入。`self_hosted`为`True`时接受内网的明文HTTP。

    Returns:
        `base_url`去掉末尾`/`的新映射；输入不是映射或没有地址时原样返回，由字段校验报错。

    Raises:
        ValueError: 端点不满足`validate_endpoint_url`的要求。
    """
    if not isinstance(data, Mapping) or not isinstance(data.get("base_url"), str):
        return data
    private_network = data.get("self_hosted") is True
    return {
        **data,
        "base_url": validate_endpoint_url(data["base_url"], private_network=private_network),
    }


# 显式本机HTTP代理（如http://127.0.0.1:7890），不允许凭据或远程代理；产品另按环境变量选代理（models/proxy.py）。
LoopbackProxyUrl = Annotated[
    str | None,
    Field(
        pattern=r"^http://(127\.0\.0\.1|localhost|\[::1\]):[1-9][0-9]{0,4}$",
        exclude_if=lambda value: value is None,
    ),
]


# 模型服务端点的协议种类：`openai_chat`是OpenAI Chat Completions及兼容端点（DashScope、DeepSeek、
# vLLM等），`anthropic`是Anthropic Messages端点。产品配置（`product_config.contracts`）、冒烟验收
# 配置（`smoke.contracts`）与命令行共用这一份定义。新增一种协议时，在这里登记特征，并在
# `host.models`中创建对应的模型。
ProviderKind = Literal["openai_chat", "anthropic"]


@dataclass(frozen=True, slots=True)
class ProviderKindTraits:
    """一种Provider协议的静态特征。

    配置合同、配置诊断、配置向导与命令行按这里的特征判断，不比较协议种类的字面量，因此新增一种协议时
    这些调用方不需要改动。本类只保存数据，不导入任何SDK。

    Attributes:
        display_name: 这种协议在校验错误消息里的称呼，例如`Anthropic`。
        sdk_module: 这种协议依赖的SDK的顶层模块名；配置诊断用它判断SDK是否已经安装。
        custom_headers_env: 这种协议的SDK读取自定义HTTP Header的环境变量名；进程环境里设置了这个
            变量时，凭据检查拒绝把API Key交给这个端点。
        chat_completions: 这种协议是否就是OpenAI Chat Completions线上协议。为真时，端点接受Chat专属
            选项（输出Token参数名、思考协议、省略`tool_choice`、紧凑工具结果），并适用服务商预设、
            已知上下文窗口表与`doctor`的端点探测；为假时，这些选项在配置校验中被拒绝，这些功能被跳过。
    """

    display_name: str
    sdk_module: str
    custom_headers_env: str
    chat_completions: bool


# 每种协议的静态特征。只读；键的顺序与`ProviderKind`的取值顺序相同。
PROVIDER_KIND_TRAITS: Final[Mapping[ProviderKind, ProviderKindTraits]] = MappingProxyType(
    {
        "openai_chat": ProviderKindTraits(
            display_name="OpenAI Chat",
            sdk_module="openai",
            custom_headers_env="OPENAI_CUSTOM_HEADERS",
            chat_completions=True,
        ),
        "anthropic": ProviderKindTraits(
            display_name="Anthropic",
            sdk_module="anthropic",
            custom_headers_env="ANTHROPIC_CUSTOM_HEADERS",
            chat_completions=False,
        ),
    }
)
# 全部协议种类；顺序就是命令行`--provider-kind`的可选值顺序，也是交互提示里列出的顺序。
PROVIDER_KINDS: Final[tuple[ProviderKind, ...]] = tuple(PROVIDER_KIND_TRAITS)


def provider_kind_traits(kind: ProviderKind) -> ProviderKindTraits:
    """查出一种协议的静态特征。

    Args:
        kind: 已通过合同校验的协议种类。

    Returns:
        `PROVIDER_KIND_TRAITS`中登记的那一条特征。

    Raises:
        KeyError: `kind`没有登记在`PROVIDER_KIND_TRAITS`中（调用方传入了未经合同校验的值）。
    """
    return PROVIDER_KIND_TRAITS[kind]
