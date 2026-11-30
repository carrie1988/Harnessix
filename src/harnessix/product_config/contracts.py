"""产品配置：定义版本化数据合同及其跨字段一致性校验。"""

from __future__ import annotations

from datetime import datetime
from typing import Final, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from harnessix.domain.models import ContractModel
from harnessix.execution.contracts import canonical_digest
from harnessix.models.config import (
    LOOPBACK_HOSTS,
    LoopbackProxyUrl,
    ModelHTTPConfig,
    is_private_network_host,
    with_validated_base_url,
)
from harnessix.product_config import profile_options as options
from harnessix.product_config.runtime_options import ServiceFailureRetries, WorkspaceReadTimeout
from harnessix.tools.contracts import Revision

# 模型服务端点的协议种类：`openai_chat`是OpenAI Chat Completions及兼容端点（DashScope、
# DeepSeek、vLLM等），`anthropic`是Anthropic Messages端点。
ProviderKind = Literal["openai_chat", "anthropic"]
# 端点已求证的思考开关格式：DashScope发送enable_thinking，DeepSeek发送thinking.type，
# vLLM发送chat_template_kwargs.enable_thinking（交给Qwen3系对话模板）。
ThinkingProtocol = Literal[
    "dashscope_enable_thinking", "deepseek_thinking_type", "vllm_chat_template"
]
# Provider的计价声明：`unknown`表示不宣称费用；`free`表示本地端点按 0 元计，只有本机回环地址
# 或声明了`self_hosted`的内网地址可以声明（见`ProviderDefinition.provider_options`）。
ProviderPricing = Literal["unknown", "free"]
# tool_steps只在提供工具的请求思考（摘要与收尾回复不思考）；every_step每个请求都思考。
ThinkingMode = Literal["tool_steps", "every_step", "off"]
# 会思考的Profile的`max_output_tokens`下限，单位是Provider的输出Token。推理计入输出上限：
# SWE-bench v40实测单步推理可达1.35万Token，低于该值时推理易用满输出而截断。
THINKING_MIN_OUTPUT_TOKENS = 16_384
# 请求封装在模型上下文窗口中的固定预留，单位与`context_window_tokens`相同（模型的真实Token）。
# `context_budget`用 窗口 − 输出上限 − 本预留 换算Context输入上限。另有一处按数值使用：
# `ProductContextBudget.context_limits`把它加进合成的`ContextLimits`窗口（UTF-8字节输入上限 +
# 输出Token + 本值），只为与`ContextLimits`两项默认开销之和（512 + 1024）抵消，不表示字节数。
CONTEXT_OVERHEAD_TOKENS: Final = 1536
ContextCompaction = Literal["half_window", "third_window"]  # 声明窗口时的压缩点，见context_budget
# 配置审计事件的种类：loaded是某份配置快照第一次存入状态库，activated是活动配置或活动Profile
# 发生切换，migrated是一次v1到v2的迁移被记录。
ConfigAuditOperation = Literal["loaded", "activated", "migrated"]
# 一项配置诊断检查的结论：`passed`表示通过，`failed`表示未通过。
DiagnosticStatus = Literal["passed", "failed"]
# 一项配置诊断检查的对象种类；与subject_id、code一起构成检查在报告里的排序键。
DiagnosticScope = Literal["config", "profile", "provider", "secret", "dependency"]

# Provider标识与Profile标识的格式：小写字母开头，由小写字母、数字、`_`、`-`组成，共 1 到 64 个字符。
_IDENTIFIER = r"^[a-z][a-z0-9_-]{0,63}$"
# 凭据名称的格式：字母开头，由字母、数字、`_`、`.`、`-`组成，共 1 到 128 个字符。
_SECRET_NAME = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"
# 回退链的上限：一条链展开后最多 6 个Profile（`ProfileSelection`的三个链元组也最多 6 项），
# 链上各Profile的`max_attempts`合计最多 32 次。v1与v2的配置校验使用同一组上限。
_MAX_CHAIN_PROFILE_COUNT = 6
_MAX_CHAIN_ATTEMPT_COUNT = 32  # 一条回退链上各Profile的`max_attempts`合计上限，单位是次
# 实际会思考的Profile，其`max_response_bytes`不得小于`max_output_tokens`× 128 字节：
# 推理输出约 60 字节/Token，按 128 字节/Token 计算留出余量。
_THINKING_RESPONSE_BYTES_PER_TOKEN = 128


# 本包全部配置合同的基类：拒绝未知字段、实例不可变、严格类型（不做隐式类型转换）、
# 浮点数不接受NaN与无穷。配置文件、状态库里的快照与审计事件都按这一组规则解析。
class ProductConfigContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


def _single_line(value: str) -> str:
    """确认配置里的一段文本是非空的单行文本，原样返回。

    Args:
        value: 待检查的文本。

    Returns:
        原样的`value`。

    Raises:
        ValueError: `value`只含空白，或含有NUL、回车、换行字符；消息为“配置文本必须是非空单行”。
    """
    if not value.strip() or "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError("配置文本必须是非空单行")
    return value


# 对一份凭据的引用：名称加版本，不含凭据的值。Provider用它声明使用哪份凭据，Secret来源用它
# 声明提供哪份凭据；ProductConfigV2要求两边的名称和版本完全相同。
class SecretReference(ProductConfigContract):
    # 凭据的逻辑名称，格式见`_SECRET_NAME`；v1迁移生成的名称是`<provider_id>-api-key`。
    name: str = Field(pattern=_SECRET_NAME)
    # 凭据版本，1 到 128 个字符的非空单行文本；v1迁移生成的版本是`env-v1`。
    version: str = Field(min_length=1, max_length=128)

    @field_validator("version")
    @classmethod
    def valid_version(cls, value: str) -> str:
        """版本必须是非空的单行文本。"""
        return _single_line(value)


# 一份凭据从哪个环境变量读取。配置文件只保存变量名；值在运行时由
# runtime.environment_secret_provider从进程环境读出，不进入配置文件和配置快照。
class EnvironmentSecretSourceConfig(ProductConfigContract):
    # 这条来源提供的凭据（名称与版本）。
    secret: SecretReference
    # 保存凭据值的环境变量名：大写字母或`_`开头，由大写字母、数字、`_`组成，共 1 到 128 个字符。
    environment_variable: str = Field(pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")


# 一个模型服务端点：协议种类、地址、凭据引用，以及该端点在请求格式上的特殊约定（见各字段）。
# 由配置向导（wizard.build_product_config）或v1迁移生成；运行时由
# runtime.default_provider_factory按它和ModelProfile构造模型Provider。
# 校验保证：base_url是HTTPS或本机回环HTTP，声明self_hosted时才接受内网明文地址；
# Anthropic端点不带OpenAI专属选项；声明思考协议时输出Token参数必须是max_tokens；
# 只有本机回环或已声明的内网端点可以标为自托管或免费。
class ProviderDefinition(ProductConfigContract):
    # Provider标识，格式见`_IDENTIFIER`；`ModelProfile.provider_id`用它引用本端点。
    provider_id: str = Field(pattern=_IDENTIFIER)
    # 端点的协议种类，决定运行时构造OpenAI Chat还是Anthropic的Provider。
    kind: ProviderKind
    # 端点地址，最长 2048 个字符；校验与规范化见`valid_base_url`。
    base_url: str = Field(max_length=2048)
    # 本端点使用的API Key凭据；必须与`ProductConfigV2.secret_sources`里同名来源的版本相同。
    credential: SecretReference
    # OpenAI Chat请求里承载输出上限的参数名；None时运行时使用`max_completion_tokens`。
    # 只能用于`openai_chat`端点。
    output_token_parameter: Literal["max_completion_tokens", "max_tokens"] | None = None
    # 未声明时不发送任何思考参数（沿用端点默认）；声明后Profile默认只在工具步骤思考。
    thinking_protocol: ThinkingProtocol | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # 端点的强制工具选择不可靠时不发送tool_choice（如百炼DeepSeek约束解码语法编译间歇超时）。
    omit_tool_choice: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 端点可能把数组/对象参数编码成JSON字符串（如vLLM上的Qwen系）：按工具Schema还原后再校验。
    normalize_tool_arguments: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 工具参数JSON畸形时先修复转义与控制字符；仍非法则只拒绝该次调用（无效果），回合继续，
    # 而不是整回合以协议失败结束（本地模型偶发输出非法JSON）。
    repair_tool_arguments: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 自动前缀缓存端点：开头只放固定指令，逐请求说明放到末尾user消息，前缀跨请求保持不变；
    # 也满足只接受开头一条system消息的对话模板（如vLLM上的Qwen系）。
    stable_prompt_prefix: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 搜索、读取与命令结果以紧凑文本发给模型（行号:内容、每文件一次摘要、原始源码），
    # 其余结果及持久历史不变；仅OpenAI Chat（Anthropic映射要求JSON结果正文）。
    compact_tool_results: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 计价声明，默认`unknown`；默认值不写入配置文件。
    pricing: ProviderPricing = Field(default="unknown", exclude_if=lambda value: value == "unknown")
    # 用户显式声明的内网自托管端点（局域网GPU服务器等）；本机回环端点无需声明。
    self_hosted: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 显式的本机回环HTTP代理（如`http://127.0.0.1:7890`）；None时运行时按进程环境的代理变量选择，
    # 本机回环与自托管端点直连（`models.proxy.model_request_proxy`）。
    proxy_url: LoopbackProxyUrl = None

    @model_validator(mode="before")
    @classmethod
    def valid_base_url(cls, data: object) -> object:
        """校验并规范化base_url；是否接受内网明文地址取决于同一对象上的self_hosted。"""
        return with_validated_base_url(data, private_network_field="self_hosted")

    @model_validator(mode="after")
    def provider_options(self) -> Self:
        """各选项与协议种类、端点位置相容：OpenAI专属选项、思考协议的输出参数、自托管与免费声明。"""
        if self.kind == "anthropic" and _has_openai_only_options(self):
            raise ValueError(
                "Anthropic不能配置OpenAI输出Token、思考协议、工具选择或紧凑工具结果参数"
            )
        if self.thinking_protocol is not None and self.output_token_parameter != "max_tokens":
            # 已求证端点的推理与回答共用max_tokens。
            raise ValueError("思考协议要求输出Token参数为max_tokens")
        host = urlsplit(self.base_url).hostname
        # 本机回环地址总是本地端点；内网地址只有在用户显式声明`self_hosted`时才算本地端点。
        # 只有本地端点可以声明`self_hosted`或`pricing="free"`。
        is_declared_private = self.self_hosted and is_private_network_host(host)
        is_local_endpoint = is_declared_private or host in LOOPBACK_HOSTS
        if self.self_hosted and not is_local_endpoint:
            raise ValueError("只有本机回环或内网地址可以声明为自托管端点")
        if self.pricing == "free" and not is_local_endpoint:
            # 防止把付费云端误标为免费：只有本机或已声明的内网自托管端点可声明0元。
            raise ValueError("只有本机回环或已声明的内网自托管端点可以声明免费计价")
        return self


def _has_openai_only_options(provider: ProviderDefinition) -> bool:
    """判断Provider是否设置了只对OpenAI Chat协议有意义的四个选项中的任意一个。

    四个选项是`output_token_parameter`、`thinking_protocol`、`omit_tool_choice`与
    `compact_tool_results`；Anthropic端点设置其中任意一个都会被拒绝。

    Args:
        provider: 待检查的端点定义。

    Returns:
        四个选项中至少一个不是默认值（None或False）时为真，否则为假。
    """
    return (
        provider.output_token_parameter is not None
        or provider.thinking_protocol is not None
        or provider.omit_tool_choice
        or provider.compact_tool_results
    )


# 一个模型在工具调用上的能力声明。在ModelProfile里出现两次：capabilities是模型具备的能力，
# required_capabilities是这个Profile的使用方式要求的能力；回退链上每个候选都必须满足首选
# Profile的要求。streaming_usage只能为True。
class ModelCapabilities(ProductConfigContract):
    # 模型能否调用工具；默认为真。
    tool_calls: bool = True
    # 模型能否在一次回复中发出多个工具调用；为真时`tool_calls`也必须为真。默认为真。
    parallel_tool_calls: bool = True
    # 流式响应会报告用量；只能为True，产品不支持不报告用量的端点。
    streaming_usage: Literal[True] = True

    @model_validator(mode="after")
    def valid_tools(self) -> Self:
        """并行工具调用以工具调用为前提。"""
        if self.parallel_tool_calls and not self.tool_calls:
            raise ValueError("并行工具能力要求工具调用能力")
        return self

    def satisfies(self, required: ModelCapabilities) -> bool:
        """判断本能力声明是否覆盖`required`要求的每一项能力。

        Args:
            required: 要求的能力；值为假的项表示不要求。

        Returns:
            `required`为真的每一项在本声明中也为真，且本声明的`streaming_usage`为真时返回真。
        """
        return (
            (not required.tool_calls or self.tool_calls)
            and (not required.parallel_tool_calls or self.parallel_tool_calls)
            and self.streaming_usage
        )


# 一种使用模型的方式：某个Provider上的某个模型，加上这次使用的输出、超时、重试与传输上限，
# 以及主模型不可用时依次尝试的回退Profile。用户通过active_profile或命令行选择一个Profile。
# 校验保证：不回退到自身、回退标识不重复；声明的能力满足自身要求；声明上下文窗口时窗口大于
# 两倍的（输出上限加协议开销）。跨Profile的引用与回退图由ProductConfigV2校验。
class ModelProfile(ProductConfigContract):
    # Profile标识，格式见`_IDENTIFIER`；`active_profile`、回退列表与命令行选项用它引用本Profile。
    profile_id: str = Field(pattern=_IDENTIFIER)
    # 本Profile使用的端点，必须是`ProductConfigV2.providers`里已有的`provider_id`。
    provider_id: str = Field(pattern=_IDENTIFIER)
    # 发给端点的模型名，1 到 256 个字符，只含字母、数字与`_.:/-`。
    model: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_.:/-]+$")
    # 模型具备的能力；默认全部具备。
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    # 本Profile的使用方式要求的能力；默认不要求工具调用与并行工具调用。回退链上每个候选的
    # `capabilities`都必须满足首选Profile的这一项。
    required_capabilities: ModelCapabilities = Field(
        default_factory=lambda: ModelCapabilities(
            tool_calls=False,
            parallel_tool_calls=False,
        )
    )
    # 本Profile失败时依次改用的Profile；切换条件见runtime.SafeFallbackProvider。
    fallback_profiles: tuple[str, ...] = Field(default=(), max_length=5)
    # 单次请求的输出上限，单位是Provider的输出Token，范围 1 到 1000000，默认 4096。
    max_output_tokens: int = Field(default=4096, ge=1, le=1_000_000)
    # 模型上下文窗口，单位是模型的真实Token；None表示未声明，Context上限沿用固定值（见
    # `profile_options.ContextWindowTokens`与`context_budget`）。
    context_window_tokens: options.ContextWindowTokens = None
    # 单次请求的总时限，单位是秒，取值 (0, 3600]，默认 120。
    timeout_seconds: float = Field(default=120, gt=0, le=3600)
    # 流中两次数据之间的空闲读取时限（含等待首字节），单位是秒，取值 (0, 300]，默认 30。
    io_timeout_seconds: float = Field(default=30, gt=0, le=300)
    # 一次模型请求在这个Profile上最多尝试几次；配置了service_failure_retries时以后者为准。
    max_attempts: int = Field(default=2, ge=1, le=6)
    # 重试等待的基数，单位是秒，取值 0 到 10，默认 0.5。第`n`次尝试（从 0 计）失败后等待
    # max(基数 × 2^n, 服务端`Retry-After`秒数，后者最多 60)（`models._provider_io`）。
    retry_delay_seconds: float = Field(default=0.5, ge=0, le=10)
    # 以下四项是单次请求的传输上限：请求体、响应体、单个SSE帧的字节数，SSE帧（和网络分块）的个数。
    # 默认值：请求体与响应体各 2 MiB，单个SSE帧 256 KiB，帧（分块）10000 个。
    max_request_bytes: int = Field(default=2_097_152, ge=1024, le=16_777_216)
    max_response_bytes: int = Field(default=2_097_152, ge=1024, le=16_777_216)  # 1 KiB～16 MiB
    max_frame_bytes: int = Field(default=262_144, ge=128, le=1_048_576)  # 128 字节～1 MiB
    max_chunks: int = Field(default=10_000, ge=1, le=100_000)  # 1～100000 个
    # None随Provider：声明思考协议时为tool_steps，否则不思考。
    thinking: ThinkingMode | None = Field(default=None, exclude_if=lambda value: value is None)
    # 思考强度档位`low`/`medium`/`high`；None表示不发送档位（沿用服务端默认）。
    thinking_effort: options.ThinkingEffortOption = None
    # 思考Token上限，单位是Provider的Token，范围 256 到 262144，必须低于`max_output_tokens`；
    # None表示不设上限。与`thinking_effort`只能设置一个。
    thinking_budget_tokens: options.ThinkingBudgetTokens = None

    @field_validator("fallback_profiles")
    @classmethod
    def canonical_fallbacks(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """回退Profile标识不重复，且每个都是1到64个字符。"""
        if len(set(value)) != len(value) or any(not item or len(item) > 64 for item in value):
            raise ValueError("Fallback Profile必须唯一且有效")
        return value

    @model_validator(mode="after")
    def valid_profile(self) -> Self:
        """Profile自洽：不回退到自身，声明能力满足自身要求，上下文窗口容得下输出上限。"""
        if self.profile_id in self.fallback_profiles:
            raise ValueError("Profile不能Fallback到自身")
        if not self.capabilities.satisfies(self.required_capabilities):
            raise ValueError("Profile声明能力不能满足自身要求")
        if self.context_window_tokens is not None and self.context_window_tokens <= 2 * (
            self.max_output_tokens + CONTEXT_OVERHEAD_TOKENS
        ):
            raise ValueError("模型上下文窗口须大于两倍输出上限与协议开销之和")
        return self


def effective_thinking(profile: ModelProfile, provider: ProviderDefinition) -> ThinkingMode:
    """计算Profile在给定端点上实际生效的思考模式。

    Args:
        profile: 要使用的Profile；`thinking`为None表示随Provider默认。
        provider: `profile`引用的端点定义。

    Returns:
        端点没有声明思考协议时为`off`；否则为`profile.thinking`，它为None时为`tool_steps`。
    """
    if provider.thinking_protocol is None:
        return "off"
    return profile.thinking or "tool_steps"


# 用户配置文件的当前版本：凭据来源、Provider、Profile三张表，加活动Profile与少数宿主运行选项。
# 由配置向导写出或由v1迁移得到；读入后包成ProductConfigSnapshot，运行时与诊断都以快照为准。
# 校验保证整张引用图自洽：三张表各按标识排序且唯一，一个环境变量只对应一份凭据；活动Profile
# 存在；Provider的凭据引用与来源的名称和版本一致；Profile引用的Provider与回退Profile都存在；
# 回退链无环、不超过6个Profile且尝试次数合计不超过32，链上每个候选满足首选Profile要求的能力；
# 实际会思考的Profile其输出上限与传输上限足以容纳推理输出。
class ProductConfigV2(ProductConfigContract):
    # 合同版本标识，固定为`harnessix.product-config/v2`；解码器据此区分v1与v2。
    spec_version: Literal["harnessix.product-config/v2"] = "harnessix.product-config/v2"
    # 未在命令行指定Profile时使用的Profile，必须是`profiles`里已有的标识。
    active_profile: str = Field(pattern=_IDENTIFIER)
    # 凭据来源表，1 到 32 条，按凭据名称升序且不重复。
    secret_sources: tuple[EnvironmentSecretSourceConfig, ...] = Field(min_length=1, max_length=32)
    # 端点表，1 到 16 个，按`provider_id`升序且不重复。
    providers: tuple[ProviderDefinition, ...] = Field(min_length=1, max_length=16)
    # Profile表，1 到 32 个，按`profile_id`升序且不重复。
    profiles: tuple[ModelProfile, ...] = Field(min_length=1, max_length=32)
    # 读工具单次时限，单位是秒，1 到 60；None时沿用 5 秒（`runtime_options.WorkspaceReadTimeout`）。
    workspace_read_timeout_seconds: WorkspaceReadTimeout = None
    # 无人值守任务：不像完成的纯文本回复（不是答复、宣布了下一步，或尚未改过代码）不结束Turn，
    # 由宿主补发继续提示，次数有硬上限（agent/completion_guard.py）。交互使用保持关闭。
    completion_guard: bool = Field(
        default=False, strict=True, exclude_if=lambda value: value is False
    )
    # 声明上下文窗口时的压缩点策略，默认`half_window`；默认值不写入配置文件。
    compaction: ContextCompaction = Field(default="half_window", exclude_if="half_window".__eq__)
    # 服务失败后最多自动重试的次数，0 到 20；None时尝试次数沿用各Profile的`max_attempts`
    # （见`runtime_options.ServiceFailureRetries`）。
    service_failure_retries: ServiceFailureRetries = None

    @model_validator(mode="after")
    def valid_graph(self) -> Self:
        """核对凭据来源、Provider、Profile之间的引用，以及每条回退链的长度、能力与思考上限。

        检查按以下顺序进行；配置同时违反多条约束时，抛出的`ValueError`对应顺序中最先失败的一项：
        1. 三张表各自的排序与唯一性、环境变量不重复、活动Profile存在（`_validate_table_order`）；
        2. 每个Provider的凭据引用与凭据来源一致（`_validate_provider_credentials`）；
        3. 按`profiles`的顺序逐个检查Profile：引用的Provider存在、思考设置与上限、回退链。
        """
        _validate_table_order(self)
        _validate_provider_credentials(self)
        providers = {item.provider_id: item for item in self.providers}
        profiles = {item.profile_id: item for item in self.profiles}
        for profile in self.profiles:
            provider = _require_profile_provider(profile, providers)
            _validate_thinking_limits(profile, provider)
            _validate_fallback_chain(self, profile, profiles)
        return self

    def chain_pricing(self, profile_id: str | None = None) -> ProviderPricing:
        """判断从一个Profile出发的整条回退链的计价。

        Args:
            profile_id: 起点Profile；None表示活动Profile。

        Returns:
            链上每个Profile引用的端点都声明了`free`时为`free`，否则为`unknown`。

        Raises:
            ValueError: 起点Profile不存在或回退关系无效（由`profile_chain`抛出）。
        """

        pricing = {provider.provider_id: provider.pricing for provider in self.providers}
        chain = self.profile_chain(profile_id)
        return "free" if all(pricing[item.provider_id] == "free" for item in chain) else "unknown"

    def profile_chain(self, profile_id: str | None = None) -> tuple[ModelProfile, ...]:
        """从一个Profile出发、按深度优先展开回退关系得到的尝试顺序；第一项是所选Profile本身。

        Args:
            profile_id: 起点Profile；None或空字符串表示活动Profile。

        Returns:
            按尝试顺序排列的Profile：先是起点，然后对它的每个`fallback_profiles`依次递归展开。

        Raises:
            ValueError: Profile不存在，回退关系有环，或同一Profile在展开后出现两次。
        """
        profiles = {item.profile_id: item for item in self.profiles}
        selected = profile_id or self.active_profile
        if selected not in profiles:
            raise ValueError("Profile不存在")
        ordered: list[ModelProfile] = []
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(identity: str) -> None:
            """把`identity`追加到`ordered`，再按顺序递归展开它的回退Profile。

            Args:
                identity: 要展开的Profile标识；调用方保证它在`profiles`里。

            Raises:
                ValueError: `identity`正在展开中（有环）或已展开过（重复）。
            """
            if identity in visiting:
                raise ValueError("Fallback Profile存在环")
            if identity in visited:
                raise ValueError("Fallback Profile展开后重复")
            visiting.add(identity)
            profile = profiles[identity]
            ordered.append(profile)
            for fallback in profile.fallback_profiles:
                visit(fallback)
            visiting.remove(identity)
            visited.add(identity)

        visit(selected)
        return tuple(ordered)


def _is_sorted_unique(values: list[str]) -> bool:
    """判断`values`是否已按升序排列且不含重复项。

    Args:
        values: 一张表里各项的标识，按表中顺序排列。

    Returns:
        已按字符串升序排列且没有重复项时为真；空列表也为真。
    """
    return values == sorted(values) and len(set(values)) == len(values)


def _validate_table_order(config: ProductConfigV2) -> None:
    """校验三张表的顺序与唯一性，以及活动Profile存在。

    依次检查：凭据来源按凭据名称升序且不重复；同一个环境变量只出现在一条凭据来源里；Provider按
    `provider_id`升序且不重复；Profile按`profile_id`升序且不重复；`active_profile`是已有的Profile。

    Args:
        config: 字段级校验已通过的配置。

    Raises:
        ValueError: 上述检查中第一项不成立的那一项，消息说明是哪张表或哪个字段。
    """
    source_names = [item.secret.name for item in config.secret_sources]
    environment_variables = [item.environment_variable for item in config.secret_sources]
    provider_ids = [item.provider_id for item in config.providers]
    profile_ids = [item.profile_id for item in config.profiles]
    if not _is_sorted_unique(source_names):
        raise ValueError("Secret Source必须按名称排序且唯一")
    if len(set(environment_variables)) != len(environment_variables):
        raise ValueError("环境变量只能定位一个Secret引用")
    if not _is_sorted_unique(provider_ids):
        raise ValueError("Provider必须按ID排序且唯一")
    if not _is_sorted_unique(profile_ids):
        raise ValueError("Profile必须按ID排序且唯一")
    if config.active_profile not in profile_ids:
        raise ValueError("活动Profile不存在")


def _validate_provider_credentials(config: ProductConfigV2) -> None:
    """校验每个Provider引用的凭据都有一条同名的凭据来源，且两边的版本相同。

    Args:
        config: 字段级校验已通过的配置。

    Raises:
        ValueError: 某个Provider引用的凭据名称没有来源，或版本与来源声明的不同。
    """
    sources = {item.secret.name: item.secret for item in config.secret_sources}
    for provider in config.providers:
        if sources.get(provider.credential.name) != provider.credential:
            raise ValueError("Provider Secret引用不存在或版本不一致")


def _require_profile_provider(
    profile: ModelProfile, providers: dict[str, ProviderDefinition]
) -> ProviderDefinition:
    """返回`profile`引用的Provider。

    Args:
        profile: 待检查的Profile。
        providers: 配置里全部端点，键是`provider_id`。

    Returns:
        `profile.provider_id`对应的端点定义。

    Raises:
        ValueError: `profile.provider_id`不在`providers`里。
    """
    if profile.provider_id not in providers:
        raise ValueError("Profile Provider引用不存在")
    return providers[profile.provider_id]


def _validate_thinking_limits(profile: ModelProfile, provider: ProviderDefinition) -> None:
    """校验Profile的思考设置与Provider的思考协议相容，以及会思考时各项上限足够大。

    只有实际思考模式（`effective_thinking`）不是`off`时才检查上限：`max_output_tokens`不小于
    `THINKING_MIN_OUTPUT_TOKENS`；`max_chunks`不小于`max_output_tokens`；`max_response_bytes`
    不小于`max_output_tokens`×`_THINKING_RESPONSE_BYTES_PER_TOKEN`。

    Args:
        profile: 待检查的Profile。
        provider: `profile`引用的端点定义，提供思考协议。

    Raises:
        ValueError: 思考设置与协议不相容（由`options.validate_profile_thinking`抛出），或上述某项
            上限不足。
    """
    options.validate_profile_thinking(profile, provider.thinking_protocol)
    if effective_thinking(profile, provider) == "off":
        return
    if profile.max_output_tokens < THINKING_MIN_OUTPUT_TOKENS:
        raise ValueError("思考模式的推理计入输出上限，Profile输出上限至少16384")
    # 推理输出约每个Token一个SSE帧、约 60 字节。帧数或字节上限小于用满输出所需时，一次正常的
    # 长推理会在中途被误判为传输失败。
    has_too_few_frames = profile.max_chunks < profile.max_output_tokens
    min_response_bytes = _THINKING_RESPONSE_BYTES_PER_TOKEN * profile.max_output_tokens
    has_too_few_bytes = profile.max_response_bytes < min_response_bytes
    if has_too_few_frames or has_too_few_bytes:
        raise ValueError("思考模式的SSE帧数与响应字节上限不足以容纳输出上限")


def _validate_fallback_chain(
    config: ProductConfigV2, profile: ModelProfile, profiles: dict[str, ModelProfile]
) -> None:
    """校验`profile`的回退链：引用存在、展开后不超过上限、每个候选具备所要求的能力。

    依次检查：`fallback_profiles`里的每个标识都是已有的Profile；按`profile_chain`展开后的链
    不超过`_MAX_CHAIN_PROFILE_COUNT`个Profile，且各Profile的`max_attempts`合计不超过
    `_MAX_CHAIN_ATTEMPT_COUNT`；链上每个候选（含`profile`自身）的`capabilities`都满足
    `profile.required_capabilities`。

    Args:
        config: 字段级校验已通过的配置，用来展开回退链。
        profile: 作为链首的Profile。
        profiles: 配置里全部Profile，键是`profile_id`。

    Raises:
        ValueError: 回退引用不存在；回退关系有环或展开后重复（由`profile_chain`抛出）；链超过
            上限；或某个候选的能力不满足要求。
    """
    if any(item not in profiles for item in profile.fallback_profiles):
        raise ValueError("Fallback Profile引用不存在")
    chain = config.profile_chain(profile.profile_id)
    attempt_count = sum(item.max_attempts for item in chain)
    if len(chain) > _MAX_CHAIN_PROFILE_COUNT or attempt_count > _MAX_CHAIN_ATTEMPT_COUNT:
        raise ValueError("Fallback链超过Profile或尝试账本上限")
    required_capabilities = profile.required_capabilities
    if not all(candidate.capabilities.satisfies(required_capabilities) for candidate in chain):
        raise ValueError("Fallback候选不能满足首选Profile要求能力")


# v1配置里的Provider：直接写API Key的环境变量名，没有凭据引用。只在读取旧配置和迁移时使用，
# migration.migrate_v1把它转成ProviderDefinition加一条凭据来源。
class LegacyProviderDefinition(ProductConfigContract):
    provider_id: str = Field(pattern=_IDENTIFIER)  # Provider标识，格式见`_IDENTIFIER`
    kind: ProviderKind  # 端点的协议种类
    # 端点地址，最长 2048 个字符，只接受HTTPS或本机回环HTTP（v1没有内网明文端点）。
    base_url: str = Field(max_length=2048)
    # 保存API Key的环境变量名；迁移时变成一条凭据来源。
    api_key_env: str = Field(pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")
    # OpenAI Chat请求里承载输出上限的参数名；Anthropic端点必须为None。
    output_token_parameter: Literal["max_completion_tokens", "max_tokens"] | None = None

    @field_validator("base_url")
    @classmethod
    def valid_base_url(cls, value: str) -> str:
        """地址必须是HTTPS或本机回环HTTP；v1不接受内网明文端点。"""
        return ModelHTTPConfig.validate_url(value)

    @model_validator(mode="after")
    def provider_options(self) -> Self:
        """Anthropic端点不能带OpenAI的输出Token参数。"""
        if self.kind == "anthropic" and self.output_token_parameter is not None:
            raise ValueError("Anthropic不能配置OpenAI输出Token参数")
        return self


# 旧版用户配置文件，只读：解码器在allow_legacy时接受它，唯一的用途是迁移到v2。
# 校验保证Provider与Profile各按标识排序且唯一、活动Profile与各引用存在、回退链无环且不超过上限；
# 不检查回退候选的能力与思考上限，这两项在迁移成v2时才校验。
class ProductConfigV1(ProductConfigContract):
    # 合同版本标识，固定为`harnessix.product-config/v1`。
    spec_version: Literal["harnessix.product-config/v1"] = "harnessix.product-config/v1"
    # 活动Profile，必须是`profiles`里已有的标识。
    active_profile: str = Field(pattern=_IDENTIFIER)
    # 端点表，1 到 16 个，按`provider_id`升序且不重复。
    providers: tuple[LegacyProviderDefinition, ...] = Field(min_length=1, max_length=16)
    # Profile表，1 到 32 个，按`profile_id`升序且不重复；与v2使用同一个Profile合同。
    profiles: tuple[ModelProfile, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def valid_references(self) -> Self:
        """核对v1的排序、唯一性、引用与回退链；凭据在迁移时才补齐，这里不检查。"""
        provider_ids = [item.provider_id for item in self.providers]
        profile_ids = [item.profile_id for item in self.profiles]
        has_valid_references = (
            _is_sorted_unique(provider_ids)
            and _is_sorted_unique(profile_ids)
            and self.active_profile in profile_ids
            and all(item.provider_id in provider_ids for item in self.profiles)
        )
        if not has_valid_references:
            raise ValueError("v1 Provider/Profile引用或顺序无效")
        # 复用v2图检查，Secret在迁移后补齐。
        profiles = {item.profile_id: item for item in self.profiles}
        for profile in self.profiles:
            if any(item not in profiles for item in profile.fallback_profiles):
                raise ValueError("v1 Fallback Profile引用不存在")
            _legacy_chain(profile.profile_id, profiles)
        return self


def _legacy_chain(profile_id: str, profiles: dict[str, ModelProfile]) -> tuple[ModelProfile, ...]:
    """按v2相同的规则展开v1的回退链，并套用同样的长度与尝试次数上限。

    Args:
        profile_id: 链首Profile；调用方保证它在`profiles`里。
        profiles: v1配置里全部Profile，键是`profile_id`；调用方已确认回退引用都存在。

    Returns:
        按尝试顺序排列的Profile，第一项是`profile_id`对应的Profile。

    Raises:
        ValueError: 回退关系有环或展开后重复，或链超过`_MAX_CHAIN_PROFILE_COUNT`个Profile，
            或`max_attempts`合计超过`_MAX_CHAIN_ATTEMPT_COUNT`。
    """
    ordered: list[ModelProfile] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(identity: str) -> None:
        """把`identity`追加到`ordered`，再递归展开它的回退Profile。

        Args:
            identity: 要展开的Profile标识。

        Raises:
            ValueError: `identity`正在展开中或已展开过。
        """
        if identity in visiting or identity in visited:
            raise ValueError("v1 Fallback Profile存在环或重复")
        visiting.add(identity)
        profile = profiles[identity]
        ordered.append(profile)
        for fallback in profile.fallback_profiles:
            visit(fallback)
        visiting.remove(identity)
        visited.add(identity)

    visit(profile_id)
    attempt_count = sum(item.max_attempts for item in ordered)
    if len(ordered) > _MAX_CHAIN_PROFILE_COUNT or attempt_count > _MAX_CHAIN_ATTEMPT_COUNT:
        raise ValueError("v1 Fallback链超过上限")
    return tuple(ordered)


def product_config_digest(config: ProductConfigV2) -> str:
    """计算配置内容的规范摘要：与文件的排版、键序无关，内容相同的配置摘要相同。

    Args:
        config: 已通过校验的配置；不写入文件的默认值不参与摘要。

    Returns:
        64 个小写十六进制字符的SHA-256摘要（`canonical_digest`的编码规则）。
    """
    return canonical_digest(config.model_dump(mode="json", warnings="error"))


# 一次读入的配置及其两个摘要：source_sha256是配置文件原始字节的SHA-256，config_sha256是解析后
# 内容的规范摘要。由codec.load_product_config生成；状态库按config_sha256保存它，Profile选择、
# 诊断报告和审计事件都用config_sha256指向它。校验保证config_sha256与config相符。
class ProductConfigSnapshot(ProductConfigContract):
    # 合同版本标识，固定为`harnessix.product-config-snapshot/v1`。
    spec_version: Literal["harnessix.product-config-snapshot/v1"] = (
        "harnessix.product-config-snapshot/v1"
    )
    source_sha256: Revision  # 配置文件原始字节的SHA-256，64 个小写十六进制字符
    config_sha256: Revision  # `product_config_digest(config)`
    loaded_at: AwareDatetime  # 读入配置文件的时间（带时区，UTC）
    config: ProductConfigV2  # 解析后的v2配置；v1文件不能生成快照，须先迁移

    @model_validator(mode="after")
    def valid_digest(self) -> Self:
        """config_sha256必须等于config的规范摘要。"""
        if self.config_sha256 != product_config_digest(self.config):
            raise ValueError("产品配置摘要不一致")
        return self


# 对一份配置快照选定Profile后冻结下来的尝试顺序：回退链上各Profile及其Provider、模型，三个
# 元组按位置一一对应。由runtime.select_profile生成；诊断与Provider装配在使用前都会重新从快照
# 推导一遍并要求完全相同。校验保证selected_profile是链首、三个元组等长、Profile不重复、摘要相符。
class ProfileSelection(ProductConfigContract):
    # 合同版本标识，固定为`harnessix.profile-selection/v1`。
    spec_version: Literal["harnessix.profile-selection/v1"] = "harnessix.profile-selection/v1"
    config_sha256: Revision  # 所依据的配置快照的`config_sha256`
    selected_profile: str = Field(pattern=_IDENTIFIER)  # 选定的Profile，即链首
    # 按尝试顺序排列的Profile标识，1 到 6 项。
    profile_chain: tuple[str, ...] = Field(min_length=1, max_length=6)
    # `profile_chain`每一项引用的`provider_id`，位置一一对应。
    provider_chain: tuple[str, ...] = Field(min_length=1, max_length=6)
    # `profile_chain`每一项的模型名，位置一一对应。
    model_chain: tuple[str, ...] = Field(min_length=1, max_length=6)
    selection_sha256: Revision  # 除本字段外全部内容的规范摘要（`profile_selection_digest`）

    @model_validator(mode="after")
    def valid_selection(self) -> Self:
        """链首是所选Profile，三条链等长，Profile不重复，摘要与内容相符。"""
        if (
            self.selected_profile != self.profile_chain[0]
            or not (len(self.profile_chain) == len(self.provider_chain) == len(self.model_chain))
            or len(set(self.profile_chain)) != len(self.profile_chain)
            or self.selection_sha256 != profile_selection_digest(self)
        ):
            raise ValueError("Profile选择快照不规范")
        return self


def profile_selection_digest(selection: ProfileSelection) -> str:
    """计算Profile选择除`selection_sha256`外全部内容的规范摘要。

    Args:
        selection: Profile选择；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        64 个小写十六进制字符的SHA-256摘要。
    """
    return canonical_digest(
        selection.model_dump(mode="json", exclude={"selection_sha256"}, warnings="error")
    )


# 配置诊断里的一项检查结果：对哪个对象（scope加subject_id）做了哪项检查（code），是否通过。
# 只有结论，不含凭据值、异常原文或路径。
class ConfigurationDiagnostic(ProductConfigContract):
    scope: DiagnosticScope  # 检查对象的种类
    # 检查对象的标识，1 到 128 个字符：`product`、Profile标识、Provider标识或凭据名称。
    subject_id: str = Field(min_length=1, max_length=128)
    # 检查项代码，以`config_`开头，例如`config_secret_version_available`。
    code: str = Field(pattern=r"^config_[a-z0-9_]{1,119}$")
    status: DiagnosticStatus  # 检查结论


# 针对一份配置快照和一次Profile选择的离线诊断结果：依赖是否安装、凭据是否可用等，不发起网络
# 请求。由runtime.diagnose_configuration生成；`harnessix config diagnose`直接输出它，产品预检
# 把它嵌入ProductPreflightReport。校验保证检查按（scope, subject_id, code）排序且唯一、
# ready当且仅当全部通过、摘要相符。
class ConfigurationDiagnosticReport(ProductConfigContract):
    # 合同版本标识，固定为`harnessix.configuration-diagnostic/v1`。
    spec_version: Literal["harnessix.configuration-diagnostic/v1"] = (
        "harnessix.configuration-diagnostic/v1"
    )
    config_sha256: Revision  # 被诊断的配置快照的`config_sha256`
    selection_sha256: Revision  # 被诊断的Profile选择的`selection_sha256`
    selected_profile: str = Field(pattern=_IDENTIFIER)  # 被诊断的Profile选择的链首
    ready: bool  # 全部检查都是`passed`时为真
    # 检查结果，1 到 256 项，按（`scope`, `subject_id`, `code`）升序且不重复。
    checks: tuple[ConfigurationDiagnostic, ...] = Field(min_length=1, max_length=256)
    generated_at: AwareDatetime  # 生成报告的时间（带时区，UTC）
    report_sha256: Revision  # 除本字段外全部内容的规范摘要（`diagnostic_report_digest`）

    @model_validator(mode="after")
    def valid_report(self) -> Self:
        """检查项排序且唯一，ready等于“全部通过”，摘要与内容相符。"""
        keys = [(item.scope, item.subject_id, item.code) for item in self.checks]
        if (
            keys != sorted(keys)
            or len(set(keys)) != len(keys)
            or self.ready != all(item.status == "passed" for item in self.checks)
            or self.report_sha256 != diagnostic_report_digest(self)
        ):
            raise ValueError("配置诊断报告不规范")
        return self


def diagnostic_report_digest(report: ConfigurationDiagnosticReport) -> str:
    """计算诊断报告除`report_sha256`外全部内容的规范摘要。

    Args:
        report: 诊断报告；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        64 个小写十六进制字符的SHA-256摘要。
    """
    return canonical_digest(
        report.model_dump(mode="json", exclude={"report_sha256"}, warnings="error")
    )


# 一次配置文件迁移的结果凭证，三个摘要都是文件字节的SHA-256：迁移前的文件、迁移后的文件、
# 备份文件。由migration.migrate_product_config_file生成，`harnessix config migrate`输出它，
# 并可记入状态库的配置审计链。校验保证：v1来源一定改了文件并留下与来源字节相同的备份；
# 已是v2的来源什么都没改、没有备份、目标摘要等于来源摘要。
class ConfigMigrationReceipt(ProductConfigContract):
    # 合同版本标识，固定为`harnessix.config-migration-receipt/v1`。
    spec_version: Literal["harnessix.config-migration-receipt/v1"] = (
        "harnessix.config-migration-receipt/v1"
    )
    from_version: Literal["v1", "v2"]  # 迁移前配置文件的版本
    to_version: Literal["v2"] = "v2"  # 迁移后的版本，固定为`v2`
    source_sha256: Revision  # 迁移前文件字节的SHA-256
    target_sha256: Revision  # 迁移后文件字节的SHA-256；来源已是v2时等于`source_sha256`
    # 备份文件字节的SHA-256，等于`source_sha256`；None表示没有写备份（来源已是v2）。
    backup_sha256: Revision | None = None
    changed: bool  # 是否改写了配置文件；当且仅当`from_version`为`v1`时为真
    occurred_at: AwareDatetime  # 完成迁移的时间（带时区）
    receipt_sha256: Revision  # 除本字段外全部内容的规范摘要（`migration_receipt_digest`）

    @model_validator(mode="after")
    def valid_receipt(self) -> Self:
        """changed、备份摘要、目标摘要三者与来源版本相互一致，摘要与内容相符。"""
        if (
            self.changed != (self.from_version == "v1")
            or self.changed != (self.backup_sha256 is not None)
            or (
                self.from_version == "v1"
                and (
                    self.backup_sha256 != self.source_sha256
                    or self.target_sha256 == self.source_sha256
                )
            )
            or (self.from_version == "v2" and self.target_sha256 != self.source_sha256)
            or self.receipt_sha256 != migration_receipt_digest(self)
        ):
            raise ValueError("配置迁移收据不一致")
        return self


def migration_receipt_digest(receipt: ConfigMigrationReceipt) -> str:
    """计算迁移收据除`receipt_sha256`外全部内容的规范摘要。

    Args:
        receipt: 迁移收据；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        64 个小写十六进制字符的SHA-256摘要。
    """
    return canonical_digest(
        receipt.model_dump(mode="json", exclude={"receipt_sha256"}, warnings="error")
    )


# 状态库里配置审计链的一环：某份配置被保存、被激活或完成迁移。只由SQLiteProductConfigStore
# 在写事务里追加；sequence从1连续递增，每个事件记下前一个事件的摘要，读取时整条链重新核对。
# 校验保证：第一个事件没有前驱摘要、其余都有；只有activated带Profile与切换前的活动配置
# （首次激活时为空）；只有migrated带迁移收据摘要；摘要与内容相符。
class ConfigAuditEvent(ProductConfigContract):
    # 合同版本标识，固定为`harnessix.config-audit-event/v1`。
    spec_version: Literal["harnessix.config-audit-event/v1"] = "harnessix.config-audit-event/v1"
    sequence: int = Field(ge=1)  # 在审计链中的序号，从 1 开始连续递增
    operation: ConfigAuditOperation  # 事件种类
    config_sha256: Revision  # 事件涉及的配置快照的`config_sha256`
    # 被激活的Profile；只有`activated`事件带它，其余为None。
    profile_id: str | None = Field(default=None, pattern=_IDENTIFIER)
    # 切换前活动配置的`config_sha256`；只有`activated`事件可以带，首次激活时为None。
    previous_active_sha256: Revision | None = None
    # 切换前的活动Profile；与`previous_active_sha256`同时为None或同时有值。
    previous_active_profile: str | None = Field(default=None, pattern=_IDENTIFIER)
    # 迁移收据的`receipt_sha256`；只有`migrated`事件带它，其余为None。
    migration_receipt_sha256: Revision | None = None
    # 链上前一个事件的digest；第一个事件为None。
    previous_digest: Revision | None = None
    occurred_at: AwareDatetime  # 事件发生的时间（带时区）
    digest: Revision  # 除本字段外全部内容的规范摘要（`config_audit_event_digest`）

    @model_validator(mode="after")
    def valid_event(self) -> Self:
        """各可选字段只在对应的操作种类上出现，链位置与前驱摘要一致，摘要与内容相符。"""
        previous_complete = (self.previous_active_sha256 is None) == (
            self.previous_active_profile is None
        )
        if (
            (self.sequence == 1) != (self.previous_digest is None)
            or (self.operation == "activated") != (self.profile_id is not None)
            or (self.operation == "migrated") != (self.migration_receipt_sha256 is not None)
            or not previous_complete
            or (self.operation != "activated" and self.previous_active_sha256 is not None)
            or self.digest != config_audit_event_digest(self)
        ):
            raise ValueError("配置审计事件不一致")
        return self


def config_audit_event_digest(event: ConfigAuditEvent) -> str:
    """计算配置审计事件除`digest`外全部内容的规范摘要。

    Args:
        event: 审计事件；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        64 个小写十六进制字符的SHA-256摘要。
    """
    return canonical_digest(event.model_dump(mode="json", exclude={"digest"}, warnings="error"))


# 一次从主Profile改用回退Profile的决定，是状态库里另一条独立Hash链（Fallback链）的一环。
# 由SafeFallbackProvider在切换前经SQLiteProductConfigStore.record_fallback写入：写入失败就不切换。
# 两个exposed字段固定为False，表示切换发生时没有任何响应内容或工具调用到达过调用方。
# 校验保证：来源与目标Profile不同，链位置与前驱摘要一致，摘要与内容相符。
class ProviderFallbackDecision(ProductConfigContract):
    # 合同版本标识，固定为`harnessix.provider-fallback-decision/v1`。
    spec_version: Literal["harnessix.provider-fallback-decision/v1"] = (
        "harnessix.provider-fallback-decision/v1"
    )
    sequence: int = Field(ge=1)  # 在Fallback链中的序号，从 1 开始连续递增
    config_sha256: Revision  # 切换时使用的配置快照的`config_sha256`
    thread_id: UUID  # 发生切换的模型请求所属的Thread
    turn_id: UUID  # 发生切换的模型请求所属的Turn
    step: int = Field(ge=1)  # 发生切换的模型请求的`ModelRequest.step`，从 1 开始
    from_profile: str = Field(pattern=_IDENTIFIER)  # 失败的Profile
    from_provider: str = Field(pattern=_IDENTIFIER)  # 失败Profile引用的端点
    to_profile: str = Field(pattern=_IDENTIFIER)  # 改用的回退Profile
    to_provider: str = Field(pattern=_IDENTIFIER)  # 回退Profile引用的端点
    # 触发切换的失败分类：`transport`传输失败，`rate_limit`限流，`provider_internal`服务端内部错误。
    failure_code: Literal["transport", "rate_limit", "provider_internal"]
    response_exposed: Literal[False] = False  # 固定为False，含义见类注释
    tool_call_exposed: Literal[False] = False  # 固定为False，含义见类注释
    previous_digest: Revision | None = None  # 链上前一个决策的`digest`；第一个决策为None
    occurred_at: AwareDatetime  # 作出决策的时间（带时区）
    digest: Revision  # 除本字段外全部内容的规范摘要（`provider_fallback_decision_digest`）

    @model_validator(mode="after")
    def valid_decision(self) -> Self:
        """来源与目标Profile不同，链位置与前驱摘要一致，摘要与内容相符。"""
        if (
            self.from_profile == self.to_profile
            or (self.sequence == 1) != (self.previous_digest is None)
            or self.digest != provider_fallback_decision_digest(self)
        ):
            raise ValueError("Provider Fallback决策不一致")
        return self


def provider_fallback_decision_digest(decision: ProviderFallbackDecision) -> str:
    """计算Fallback决策除`digest`外全部内容的规范摘要。

    Args:
        decision: Fallback决策；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        64 个小写十六进制字符的SHA-256摘要。
    """
    return canonical_digest(decision.model_dump(mode="json", exclude={"digest"}, warnings="error"))


def build_profile_selection(
    config: ProductConfigV2, config_sha256: str, profile_id: str | None = None
) -> ProfileSelection:
    """展开所选Profile的回退链，生成带摘要的Profile选择。

    Args:
        config: 已通过校验的配置。
        config_sha256: 该配置的规范摘要，原样写入结果；本函数不重新计算。
        profile_id: 要选的Profile；None或空字符串表示活动Profile。

    Returns:
        已通过校验、`selection_sha256`与内容相符的Profile选择。

    Raises:
        ValueError: Profile不存在或回退关系无效。
    """
    chain = config.profile_chain(profile_id)
    candidate = ProfileSelection.model_construct(
        _fields_set=None,
        config_sha256=config_sha256,
        selected_profile=chain[0].profile_id,
        profile_chain=tuple(item.profile_id for item in chain),
        provider_chain=tuple(item.provider_id for item in chain),
        model_chain=tuple(item.model for item in chain),
        selection_sha256="0" * 64,
    )
    return ProfileSelection(
        **candidate.model_dump(exclude={"selection_sha256"}),
        selection_sha256=profile_selection_digest(candidate),
    )


def build_migration_receipt(
    *,
    from_version: Literal["v1", "v2"],
    source_sha256: str,
    target_sha256: str,
    backup_sha256: str | None,
    occurred_at: datetime,
) -> ConfigMigrationReceipt:
    """按给定事实生成带摘要的迁移收据；`changed`由来源版本推出。

    流程：先用`model_construct`构造不经校验的候选对象并计算摘要，再用完整校验构造最终收据。

    Args:
        from_version: 迁移前配置文件的版本，`v1`或`v2`。
        source_sha256: 迁移前文件字节的SHA-256。
        target_sha256: 迁移后文件字节的SHA-256；来源已是v2时必须等于`source_sha256`。
        backup_sha256: 备份文件字节的SHA-256；来源是v1时必须等于`source_sha256`，是v2时为None。
        occurred_at: 完成迁移的时间，必须带时区。

    Returns:
        已通过校验的迁移收据。

    Raises:
        pydantic.ValidationError: 各摘要与来源版本不相容（见`ConfigMigrationReceipt`的约束）。
    """
    candidate = ConfigMigrationReceipt.model_construct(
        _fields_set=None,
        from_version=from_version,
        source_sha256=source_sha256,
        target_sha256=target_sha256,
        backup_sha256=backup_sha256,
        changed=from_version == "v1",
        occurred_at=occurred_at,
        receipt_sha256="0" * 64,
    )
    return ConfigMigrationReceipt(
        **candidate.model_dump(exclude={"receipt_sha256"}),
        receipt_sha256=migration_receipt_digest(candidate),
    )
