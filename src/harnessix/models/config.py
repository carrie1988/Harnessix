"""模型Provider的连接配置：端点、凭据来源、期限与重试、HTTP大小限制，以及OpenAI-compatible端点的扩展开关。

Provider构造时深拷贝并重新校验配置；导出的Schema冻结在`spec/openai-chat-config-v1.schema.json`与
`spec/anthropic-config-v1.schema.json`。多数扩展字段取默认值时不进入序列化，已有配置的序列化与恢复
指纹因此不变。配置只记录API Key所在的环境变量名，不保存凭据。

文件末尾是协议种类的唯一定义（`ProviderKind`）与每种协议的静态特征表（`PROVIDER_KIND_TRAITS`）：配置合同、
配置诊断、配置向导与命令行按特征判断，不比较协议种类的字面量。

不负责：按环境选择代理（`models.proxy`）；按协议种类构造Provider（`models.provider_registry`）。
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Final, Literal, Self
from urllib.parse import SplitResult, urlsplit

from pydantic import Field, model_validator

from harnessix.domain.models import ContractModel


class ChatCapabilities(ContractModel):
    """约束模型单响应能力；多调用接收不等于并发执行，后者由Runtime控制。"""

    # 端点是否支持工具调用；为假时请求不能带工具，历史里也不能有工具调用、目录拒绝或工具结果
    # （`_history.require_tool_support`，违反时请求以`invalid_request`失败）。
    tool_calls: bool = True
    # 一次响应能否包含多个工具调用：Chat请求体发送同名字段，Anthropic发送
    # `disable_parallel_tool_use`取反；为假时流里出现第二个调用即按协议错误失败。
    parallel_tool_calls: bool = True
    # 流式响应是否在末尾报告用量；只允许为真：Chat请求总带`stream_options.include_usage`，没有用量的
    # 流按`completion_incomplete`失败。
    streaming_usage: Literal[True] = True

    @model_validator(mode="after")
    def validate_tools(self) -> Self:
        """并行工具调用要求开启工具调用；不满足时校验失败，消息为“并行工具能力要求工具调用能力”。"""
        if self.parallel_tool_calls and not self.tool_calls:
            raise ValueError("并行工具能力要求工具调用能力")
        return self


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


def with_validated_base_url(data: object, *, private_network_field: str) -> object:
    """供model_validator(mode="before")使用：按同一对象上的显式内网声明校验base_url。

    输入不是映射、或`base_url`不是字符串时原样返回，交给字段校验报错；否则只有
    `private_network_field`指向的值恰好是`True`时才按内网端点放宽明文HTTP。

    Args:
        data: 模型校验前的原始输入。
        private_network_field: 同一输入里表示“已声明为内网自托管端点”的字段名
            （`ModelHTTPConfig`用`private_network_endpoint`，产品端点定义用`self_hosted`）。

    Returns:
        `base_url`换成规范化结果（去掉末尾`/`）的新映射；无法处理时为`data`本身。

    Raises:
        ValueError: `base_url`不满足`validate_endpoint_url`的要求。
    """

    if not isinstance(data, Mapping) or not isinstance(data.get("base_url"), str):
        return data
    private_network = data.get(private_network_field) is True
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


# 两种Provider共用的HTTP配置。timeout_seconds是一次请求（含全部重试）的总期限；io_timeout_seconds是
# 连接、写入与流式读取静默的期限；max_attempts含首次尝试。max_request_bytes限制出站请求体，
# max_response_bytes、max_frame_bytes与max_chunks限制响应流（models._bounded_http）。base_url必须是
# HTTPS；明文HTTP只限本机回环，或private_network_endpoint显式声明的内网自托管端点。
class ModelHTTPConfig(ContractModel):
    # 端点URL，最多 2048 个字符；校验规则见`validate_endpoint_url`，保存的是去掉末尾`/`的形式。
    base_url: str = Field(max_length=2048)
    # 请求体里的`model`，1 到 256 个字符，只允许字母、数字与`_.:/-`。
    model: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_.:/-]+$")
    # 保存API Key的环境变量名（大写字母、数字与下划线，最多 128 个字符）；Provider构造时没有注入
    # 凭据才从这个变量读取。配置里不保存Key本身。
    api_key_env: str = Field(pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")
    # 端点的工具调用能力，见`ChatCapabilities`。
    capabilities: ChatCapabilities = Field(default_factory=ChatCapabilities)
    # 端点允许的单次输出上限，Provider的Token数，1 到 1,000,000，默认 1024；请求实际发送
    # min(本值, `ModelRequest.remaining_tokens`)。
    max_output_tokens: int = Field(default=1024, ge=1, le=1_000_000)
    # 一次`stream`调用（含全部重试与退避等待）的总期限，单位秒，大于 0 且不超过 3600，默认 60。
    timeout_seconds: float = Field(default=60, gt=0, le=3600, allow_inf_nan=False)
    # 单次I/O的期限，单位秒，大于 0 且不超过 300，默认 30：用作HTTP连接、写入与连接池超时，工具调用
    # 开始之前的流式静默上限（`StreamSilence`），以及关闭响应流的等待上限（取它与 5 秒的较小值）。
    io_timeout_seconds: float = Field(default=30, gt=0, le=300, allow_inf_nan=False)
    # 一次`stream`调用最多的尝试次数，含首次尝试，1 到 6，默认 2。
    max_attempts: int = Field(default=2, ge=1, le=6)
    # 退避基数，单位秒，0 到 10，默认 0.5；第n次重试（n从 1 起）前等待
    # max(本值 × 2^(n−1), 服务端Retry-After)，Retry-After最多采纳 60 秒。
    retry_delay_seconds: float = Field(default=0.5, ge=0, le=10, allow_inf_nan=False)
    # 请求体紧凑JSON的UTF-8字节数上限，1 KiB 到 16 MiB，默认 2 MiB；超过时请求以`invalid_request`
    # 失败，不发出。
    max_request_bytes: int = Field(default=2_097_152, ge=1024, le=16_777_216)
    # 一次响应的总字节数上限，1 KiB 到 16 MiB，默认 2 MiB；超过时该尝试以`invalid_provider_output`
    # 失败。
    max_response_bytes: int = Field(default=2_097_152, ge=1024, le=16_777_216)
    # 单个SSE帧的字节数上限（含行结束符），128 字节到 1 MiB，默认 256 KiB；超过时同上。
    max_frame_bytes: int = Field(default=262_144, ge=128, le=1_048_576)
    # 一次响应收到的字节块个数上限，同时也是SSE帧个数上限，1 到 100,000，默认 10,000；超过时同上。
    max_chunks: int = Field(default=10_000, ge=1, le=100_000)
    # 用户显式声明的内网自托管端点才可用明文HTTP；默认值不进入序列化与恢复指纹。
    private_network_endpoint: bool = Field(default=False, exclude_if=lambda value: value is False)

    @classmethod
    def validate_url(cls, value: str) -> str:
        """严格校验：HTTPS或本机回环HTTP，不接受内网明文端点。

        不是字段校验器；冒烟报告合同（`smoke.contracts`）复用它校验端点。

        Args:
            value: 端点URL。

        Returns:
            去掉末尾`/`后的URL。

        Raises:
            ValueError: 端点不满足`validate_endpoint_url`在`private_network=False`时的要求。
        """

        return validate_endpoint_url(value)

    @model_validator(mode="before")
    @classmethod
    def validated_base_url(cls, data: object) -> object:
        """按同一对象上的private_network_endpoint声明校验并规范base_url。"""
        return with_validated_base_url(data, private_network_field="private_network_endpoint")


# OpenAI Chat Completions及兼容端点（DashScope、DeepSeek、vLLM等）的配置。思考、前缀缓存、工具选择与
# 结果格式等扩展开关各有说明，组合约束由下方两个校验器保证。
class OpenAIChatConfig(ModelHTTPConfig):
    # 默认端点为OpenAI官方API；兼容端点在配置里给出自己的地址。
    base_url: str = Field(default="https://api.openai.com/v1", max_length=2048)
    # 默认从`OPENAI_API_KEY`读取API Key。
    api_key_env: str = Field(default="OPENAI_API_KEY", pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")
    # 请求体里输出上限字段的名字：`max_completion_tokens`（默认），或只认`max_tokens`的兼容端点
    # 使用`max_tokens`。
    output_token_parameter: Literal["max_completion_tokens", "max_tokens"] = "max_completion_tokens"
    # 是否开启思考。None表示请求不带任何思考开关（沿用端点默认行为），也不改变既有序列化和恢复指纹；
    # 显式布尔值按`thinking_format`的格式发送（`_chat_mapping._thinking_extra_body`）。
    enable_thinking: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    # 思考Token上限（Provider的Token数），1 到 262,144；只用于顶层`enable_thinking`格式，随开启
    # 思考的请求发送为`thinking_budget` = min(本值, 本次输出上限 − 1)。None表示不发送。
    thinking_budget: int | None = Field(
        default=None,
        ge=1,
        le=262_144,
        exclude_if=lambda value: value is None,
        description="显式思考Token上限；到达后模型停止思考并作答（按端点与模型核实后使用）",
    )
    # 思考强度档位（如DashScope的reasoning_effort）：随开启思考的请求原样发送；
    # 与思考Token上限二选一。
    reasoning_effort: str | None = Field(
        default=None, pattern=r"^[a-z]{1,16}$", exclude_if=lambda value: value is None
    )
    # 仅在TCP连接或TLS握手失败时重连（请求字节尚未发出，不产生计费或新的模型尝试）。
    connect_retries: int = Field(default=0, ge=0, le=5, exclude_if=lambda value: value == 0)
    # 显式本机HTTP代理；没有注入传输时交给`httpx.AsyncHTTPTransport(proxy=…)`。None表示直连。
    proxy_url: LoopbackProxyUrl = None
    # 工具参数严格解析失败时只修复字符串内原始控制字符与非法反斜杠转义；其他畸形仍为协议失败。
    repair_tool_arguments: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 工具结果线上正文：json发送规范JSON；text把搜索、读取与命令结果渲染为紧凑文本
    # （models/tool_result_text.py），其余结果仍为JSON。默认值不进入序列化与恢复指纹。
    tool_result_format: Literal["json", "text"] = Field(
        default="json", exclude_if=lambda value: value == "json"
    )
    # 思考开关线上格式：默认DashScope的enable_thinking；thinking_type发送thinking.type。
    thinking_format: Literal["thinking_type", "chat_template_kwargs"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    # 前缀缓存布局：稳定前缀（指令＋历史）在前，逐请求变化的预算/目录说明移到末尾；
    # explicit_tail另在前缀末端打缓存标记，stable_tail供服务端自动前缀缓存、不打标记。
    prompt_cache: Literal["explicit_tail", "stable_tail"] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    # 自动前缀缓存只报告命中数（如DashScope隐式缓存）：缓存创建无附加费，未命中输入全部按未缓存计。
    implicit_cache_usage: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 端点的强制工具选择不可靠（如百炼DeepSeek的约束解码语法编译间歇超时并返回400）时
    # 不发送tool_choice；required与指定工具仍由可执行集收窄、目录说明与Runtime校验约束。
    omit_tool_choice: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 只在提供工具的步骤开启思考：摘要与收尾回复等无工具请求的输出预算小，推理会耗尽而无正文。
    thinking_tool_steps_only: bool = Field(default=False, exclude_if=lambda value: value is False)

    @model_validator(mode="after")
    def validate_implicit_cache_usage(self) -> Self:
        """隐式缓存用量口径只能配合stable_tail；按工具步骤开启思考要求显式开启思考。

        拒绝时的错误消息：`implicit_cache_usage`为真而`prompt_cache`不是`stable_tail`时为“隐式缓存
        用量口径只用于不打缓存标记的自动前缀缓存”；`thinking_tool_steps_only`为真而
        `enable_thinking`不是真时为“按工具步骤开启思考要求显式开启思考”。
        """
        if self.implicit_cache_usage and self.prompt_cache != "stable_tail":
            raise ValueError("隐式缓存用量口径只用于不打缓存标记的自动前缀缓存")
        if self.thinking_tool_steps_only and self.enable_thinking is not True:
            raise ValueError("按工具步骤开启思考要求显式开启思考")
        return self

    @model_validator(mode="after")
    def validate_thinking_budget(self) -> Self:
        """校验思考参数的组合，任一不满足即校验失败。

        思考预算要求开启思考且低于输出上限；显式思考格式要求显式开关，且不能与预算或强度档位同用；
        强度档位要求开启思考，且不能与预算同用。三条规则依次对应的错误消息为“思考预算要求显式开启
        思考，且低于输出上限”“显式思考格式要求显式思考开关，且不支持思考预算与强度档位”“思考强度
        档位要求显式开启思考，且不能与思考预算同时设置”。
        """
        if self.thinking_budget is not None and (
            self.enable_thinking is not True or self.thinking_budget >= self.max_output_tokens
        ):
            raise ValueError("思考预算要求显式开启思考，且低于输出上限")
        bounded = self.thinking_budget is not None or self.reasoning_effort is not None
        if self.thinking_format is not None and (self.enable_thinking is None or bounded):
            raise ValueError("显式思考格式要求显式思考开关，且不支持思考预算与强度档位")
        if self.reasoning_effort is not None and (
            self.enable_thinking is not True or self.thinking_budget is not None
        ):
            raise ValueError("思考强度档位要求显式开启思考，且不能与思考预算同时设置")
        return self


# Anthropic Messages API的配置：在ModelHTTPConfig之上只加默认端点、凭据变量与本机代理；请求固定关闭
# thinking（models._anthropic_mapping）。
class AnthropicConfig(ModelHTTPConfig):
    # 默认端点为Anthropic官方API。
    base_url: str = Field(default="https://api.anthropic.com", max_length=2048)
    # 默认从`ANTHROPIC_API_KEY`读取API Key。
    api_key_env: str = Field(default="ANTHROPIC_API_KEY", pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")
    # 显式本机HTTP代理；没有注入传输时交给`httpx2.AsyncHTTPTransport(proxy=…)`。None表示直连。
    proxy_url: LoopbackProxyUrl = None


# 模型服务端点的协议种类：`openai_chat`是OpenAI Chat Completions及兼容端点（DashScope、DeepSeek、
# vLLM等），`anthropic`是Anthropic Messages端点。产品配置（`product_config.contracts`）、冒烟验收
# 配置（`smoke.contracts`）与命令行共用这一份定义。新增一种协议的登记点全部在`harnessix.models`
# 包内，步骤见`models.provider_registry`的模块说明。
ProviderKind = Literal["openai_chat", "anthropic"]


@dataclass(frozen=True, slots=True)
class ProviderKindTraits:
    """一种Provider协议的静态特征。

    配置合同、配置诊断、配置向导与命令行按这里的特征判断，不比较协议种类的字面量，因此新增一种协议时
    这些调用方不需要改动。本类只保存数据，不导入任何SDK。

    Attributes:
        display_name: 这种协议在校验错误消息里的称呼，例如`Anthropic`。
        config_model: 这种协议的连接配置类，是`ModelHTTPConfig`的子类，并且必须像两个内置配置类一样
            声明`proxy_url`字段：产品装配把显式配置的本机代理写进这个字段。
        sdk_module: 这种协议依赖的SDK的顶层模块名；配置诊断用它判断SDK是否已经安装。
        custom_headers_env: 这种协议的SDK读取自定义HTTP Header的环境变量名；进程环境里设置了这个
            变量时，凭据检查拒绝把API Key交给这个端点。
        chat_completions: 这种协议是否就是OpenAI Chat Completions线上协议。为真时，端点接受Chat专属
            选项（输出Token参数名、思考协议、省略`tool_choice`、紧凑工具结果），并适用服务商预设、
            已知上下文窗口表与`doctor`的端点探测；为假时，这些选项在配置校验中被拒绝，这些功能被跳过。
    """

    display_name: str
    config_model: type[ModelHTTPConfig]
    sdk_module: str
    custom_headers_env: str
    chat_completions: bool


# 每种协议的静态特征。只读；键的顺序与`ProviderKind`的取值顺序相同。
PROVIDER_KIND_TRAITS: Final[Mapping[ProviderKind, ProviderKindTraits]] = MappingProxyType(
    {
        "openai_chat": ProviderKindTraits(
            display_name="OpenAI Chat",
            config_model=OpenAIChatConfig,
            sdk_module="openai",
            custom_headers_env="OPENAI_CUSTOM_HEADERS",
            chat_completions=True,
        ),
        "anthropic": ProviderKindTraits(
            display_name="Anthropic",
            config_model=AnthropicConfig,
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
