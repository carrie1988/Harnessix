"""验证Profile选择、解析Environment Secret并装配Provider与审计约束的安全Fallback。"""

from __future__ import annotations

import importlib.util
import os
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Literal, Self, cast

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.domain.usage import ModelAttemptFinished, ModelAttemptStarted, ModelUsageObserved
from harnessix.models._provider_io import validate_key
from harnessix.models.config import AnthropicConfig, ChatCapabilities, OpenAIChatConfig
from harnessix.models.contracts import (
    ModelProvider,
    ModelRequest,
    ProviderEvent,
    ResponseFailed,
)
from harnessix.models.proxy import (
    anthropic_proxy_transport,
    model_request_proxy,
    openai_proxy_transport,
)
from harnessix.product_config.contracts import (
    ConfigurationDiagnostic,
    ConfigurationDiagnosticReport,
    DiagnosticScope,
    ModelProfile,
    ProductConfigSnapshot,
    ProductConfigV2,
    ProfileSelection,
    ProviderDefinition,
    SecretReference,
    build_profile_selection,
    diagnostic_report_digest,
    effective_thinking,
)
from harnessix.product_config.default_thinking import with_default_thinking_effort
from harnessix.product_config.profile_options import effort_wire_value
from harnessix.product_config.reasoning_models import effective_timeouts
from harnessix.product_config.runtime_options import request_attempts
from harnessix.product_config.store import SQLiteProductConfigStore
from harnessix.secrets.provider import (
    EnvironmentSecretProvider,
    EnvironmentSecretSource,
    SecretProvider,
)

# 可以触发改用回退候选的失败种类；还须失败可重试，且尚未向调用方暴露任何响应内容。
_FALLBACK_CODES = frozenset({"transport", "rate_limit", "provider_internal"})
# 只记入尝试与用量账本、不向调用方暴露响应内容的事件种类。一个候选只产生过这些事件就失败时
# 仍可改用回退候选；其他任何事件（包括今后新增的种类）都关闭Fallback窗口。
_SAFE_FALLBACK_METADATA_EVENTS = (
    ModelAttemptStarted,
    ModelUsageObserved,
    ModelAttemptFinished,
)


# 由（端点定义，Profile，API Key明文）构造模型Provider；测试用它换掉真实的SDK。
ProviderFactory = Callable[[ProviderDefinition, ModelProfile, str], ModelProvider]
# 按模块名查找依赖是否已安装，签名同importlib.util.find_spec；找不到时返回None。
DependencyFinder = Callable[[str], object | None]


@dataclass(frozen=True, slots=True)
class ProviderCandidate:
    """回退链上的一个候选：配置里的Profile与端点定义，以及已拿到凭据的模型Provider实例。"""

    profile: ModelProfile  # 配置里的原始Profile（`max_attempts`未按重试设置换算）
    definition: ProviderDefinition  # 该Profile引用的端点定义
    provider: ModelProvider  # 已用凭据构造好的Provider实例，由`SafeFallbackProvider`拥有并关闭


def _verify_selection(snapshot: ProductConfigSnapshot, selection: ProfileSelection) -> None:
    """确认Profile选择出自这份快照：摘要对应，且与从快照重新推导的结果完全相同。

    不符时报`product_config_selection_mismatch`；防止拿另一份配置的选择来装配Provider。

    Args:
        snapshot: 配置快照。
        selection: 待确认的Profile选择。

    Raises:
        KernelError: `product_config_selection_mismatch`，摘要不对应、所选Profile在快照中无法
            展开，或重新推导的选择与`selection`不同。
    """
    if snapshot.config_sha256 != selection.config_sha256:
        raise KernelError("product_config_selection_mismatch", "Profile选择与配置快照不匹配")
    try:
        expected = build_profile_selection(
            snapshot.config,
            snapshot.config_sha256,
            selection.selected_profile,
        )
    except ValueError:
        raise KernelError(
            "product_config_selection_mismatch", "Profile选择不属于配置快照"
        ) from None
    if expected != selection:
        raise KernelError("product_config_selection_mismatch", "Profile选择内容与配置快照不一致")


def environment_secret_provider(
    config: ProductConfigV2,
    *,
    environment: Mapping[str, str] | None = None,
) -> EnvironmentSecretProvider:
    """按配置里声明的凭据来源，建立从环境变量读取凭据的Secret Provider。

    只登记配置里列出的变量名，读取发生在之后每次`resolve`时。

    Args:
        config: 提供每份凭据的名称、版本和环境变量名。
        environment: 读取用的环境；None表示进程环境。

    Returns:
        只认识配置里列出的凭据名称的Secret Provider。

    Raises:
        KernelError: `secret_provider_invalid`，凭据来源的名称、版本或变量名不合规。
    """
    return EnvironmentSecretProvider(
        tuple(
            EnvironmentSecretSource(
                name=item.secret.name,
                version=item.secret.version,
                environment_variable=item.environment_variable,
            )
            for item in config.secret_sources
        ),
        environment=environment,
    )


def _provider_api_key(definition: ProviderDefinition, value: bytearray) -> str:
    """把凭据字节转成可用的API Key，不合格时报`secret_unavailable`。

    Key必须是不超长的ASCII可见字符（码位 33 到 126）；进程环境里设置了对应SDK的自定义Header
    变量（`OPENAI_CUSTOM_HEADERS`或`ANTHROPIC_CUSTOM_HEADERS`）时也拒绝，避免那些Header被带到
    这个端点。

    Args:
        definition: 端点定义，按`kind`决定检查哪个自定义Header变量。
        value: 凭据字节；本函数不清零它，由调用方清零。

    Returns:
        可交给Provider的API Key明文。

    Raises:
        KernelError: `secret_unavailable`，凭据不是ASCII、为空、超长、含不可见字符，或设置了
            自定义Header变量。
    """
    try:
        key = bytes(value).decode("ascii", errors="strict")
        return validate_key(
            key,
            headers_env=(
                "OPENAI_CUSTOM_HEADERS"
                if definition.kind == "openai_chat"
                else "ANTHROPIC_CUSTOM_HEADERS"
            ),
        )
    except (UnicodeError, ValueError):
        raise KernelError("secret_unavailable", "Provider Secret格式无效") from None


def diagnose_configuration(
    snapshot: ProductConfigSnapshot,
    selection: ProfileSelection,
    secrets: SecretProvider,
    *,
    dependency_finder: DependencyFinder = importlib.util.find_spec,
) -> ConfigurationDiagnosticReport:
    """对一份配置快照和一次Profile选择做离线诊断：不发起网络请求，报告不含凭据值。

    对回退链上的每个Profile检查四项：能力满足所选Profile的要求、协议对应的SDK已安装、
    凭据可以解析且名称版本与配置一致、凭据格式可用作API Key。读出的凭据用完即清零。

    Args:
        snapshot: 配置快照。
        selection: 从该快照得到的Profile选择。
        secrets: 解析凭据的Secret Provider。
        dependency_finder: 查找SDK模块的函数，测试时替换。

    Returns:
        带摘要的诊断报告；`ready`为True当且仅当全部检查通过。单项检查失败不抛出。

    Raises:
        KernelError: `product_config_selection_mismatch`，选择不出自这份快照。
    """
    _verify_selection(snapshot, selection)
    config = snapshot.config
    profiles = {item.profile_id: item for item in config.profiles}
    providers = {item.provider_id: item for item in config.providers}
    checks: dict[tuple[str, str, str], ConfigurationDiagnostic] = {}

    def record(scope: DiagnosticScope, subject: str, code: str, passed: bool) -> None:
        """登记一项检查结果；同一（对象种类，对象，检查项）再次登记时覆盖先前的结果。

        Args:
            scope: 检查对象的种类。
            subject: 检查对象的标识。
            code: 检查项代码。
            passed: 检查是否通过。
        """
        check = ConfigurationDiagnostic(
            scope=scope,
            subject_id=subject,
            code=code,
            status="passed" if passed else "failed",
        )
        checks[(check.scope, check.subject_id, check.code)] = check

    # 快照已通过合同校验，这一项总是通过；其余各项按回退链逐个Profile检查。
    record("config", "product", "config_contract_valid", True)
    selected = profiles[selection.selected_profile]
    for profile_id in selection.profile_chain:
        profile = profiles[profile_id]
        provider = providers[profile.provider_id]
        record(
            "profile",
            profile.profile_id,
            "config_capabilities_satisfied",
            profile.capabilities.satisfies(selected.required_capabilities),
        )
        present = _is_sdk_installed(provider, dependency_finder)
        record("dependency", provider.provider_id, "config_dependency_available", present)
        available, usable = _check_provider_secret(provider, secrets)
        record("secret", provider.credential.name, "config_secret_version_available", available)
        record("provider", provider.provider_id, "config_provider_auth_usable", usable)
    # 按（对象种类，对象，检查项）排序后封装成报告。
    ordered = tuple(checks[key] for key in sorted(checks))
    return _build_diagnostic_report(snapshot, selection, ordered)


def _is_sdk_installed(provider: ProviderDefinition, dependency_finder: DependencyFinder) -> bool:
    """判断Provider协议对应的SDK（`openai`或`anthropic`）是否已安装；查找本身出错时视为未安装。

    Args:
        provider: 端点定义，按`kind`决定查找哪个模块。
        dependency_finder: 查找模块的函数，签名同`importlib.util.find_spec`。

    Returns:
        找到模块时为真；找不到或查找抛出`ImportError`、`AttributeError`、`ValueError`时为假。
    """
    dependency = "openai" if provider.kind == "openai_chat" else "anthropic"
    try:
        return dependency_finder(dependency) is not None
    except (ImportError, AttributeError, ValueError):
        return False


def _check_provider_secret(
    provider: ProviderDefinition, secrets: SecretProvider
) -> tuple[bool, bool]:
    """解析Provider的凭据，检查它是否可用；读出的凭据在返回前清零。

    Args:
        provider: 端点定义，提供凭据引用。
        secrets: 解析凭据的Secret Provider。

    Returns:
        二元组：凭据可以解析且名称、版本与配置一致、值非空；凭据格式可以用作API Key。
        解析或格式检查抛出`KernelError`、`ValueError`或`TypeError`时，对应的一项为假。
    """
    material = None
    available = False
    usable = False
    try:
        material = secrets.resolve(provider.credential.name)
        available = (
            material.name == provider.credential.name
            and material.version == provider.credential.version
            and bool(material.value)
        )
        if available:
            _provider_api_key(provider, material.value)
            usable = True
    except (KernelError, ValueError, TypeError):
        pass
    finally:
        if material is not None:
            material.clear()
    return available, usable


def _build_diagnostic_report(
    snapshot: ProductConfigSnapshot,
    selection: ProfileSelection,
    ordered: tuple[ConfigurationDiagnostic, ...],
) -> ConfigurationDiagnosticReport:
    """把已排序的检查结果封装成带摘要的诊断报告；全部检查通过时`ready`为真。

    Args:
        snapshot: 被诊断的配置快照。
        selection: 被诊断的Profile选择。
        ordered: 按（对象种类，对象，检查项）升序排列的检查结果。

    Returns:
        已通过校验、生成时间为当前UTC时间的诊断报告。
    """
    candidate = ConfigurationDiagnosticReport.model_construct(
        _fields_set=None,
        config_sha256=snapshot.config_sha256,
        selection_sha256=selection.selection_sha256,
        selected_profile=selection.selected_profile,
        ready=all(item.status == "passed" for item in ordered),
        checks=ordered,
        generated_at=utc_now(),
        report_sha256="0" * 64,
    )
    return ConfigurationDiagnosticReport(
        **candidate.model_dump(exclude={"report_sha256"}),
        report_sha256=diagnostic_report_digest(candidate),
    )


# 产品思考协议到线上格式；DashScope沿用顶层enable_thinking（格式为None）。
_WIRE_THINKING_FORMAT: dict[str, Literal["thinking_type", "chat_template_kwargs"]] = {
    "deepseek_thinking_type": "thinking_type",
    "vllm_chat_template": "chat_template_kwargs",
}


def default_provider_factory(
    definition: ProviderDefinition,
    profile: ModelProfile,
    api_key: str,
) -> ModelProvider:
    """按端点定义与Profile构造真正的模型Provider（OpenAI Chat或Anthropic）。

    代理的选择顺序：配置里的显式代理，否则按进程环境的代理变量；本机回环与自托管端点直连。
    OpenAI Chat端点另有两项只在运行时生效、不改配置文件的调整：旧配置在已核实的模型上补上
    默认思考强度；默认思考的云端模型把旧向导写下的默认等待时间放宽（自托管端点不调整）。

    Args:
        definition: 端点定义。
        profile: 模型与各项上限；`max_attempts`应已按重试设置换算好。
        api_key: API Key明文，只交给Provider实例。

    Returns:
        `openai_chat`端点为`OpenAIChatProvider`，`anthropic`端点为`AnthropicProvider`。
    """
    capabilities = ChatCapabilities(**profile.capabilities.model_dump())
    # 代理：显式配置优先，否则看进程环境；本机回环与自托管端点直连。
    proxy = model_request_proxy(
        definition.base_url,
        os.environ,
        configured=definition.proxy_url,
        direct=definition.self_hosted,
    )
    # OpenAI Chat端点另有思考与等待时间的运行时调整，见`_openai_chat_provider`。
    if definition.kind == "openai_chat":
        return _openai_chat_provider(definition, profile, api_key, capabilities, proxy)
    from harnessix.models.anthropic import AnthropicProvider

    return AnthropicProvider(
        AnthropicConfig(
            base_url=definition.base_url,
            model=profile.model,
            api_key_env="HARNESSIX_MANAGED_PROVIDER_SECRET",
            capabilities=capabilities,
            max_output_tokens=profile.max_output_tokens,
            timeout_seconds=profile.timeout_seconds,
            io_timeout_seconds=profile.io_timeout_seconds,
            max_attempts=profile.max_attempts,
            retry_delay_seconds=profile.retry_delay_seconds,
            max_request_bytes=profile.max_request_bytes,
            max_response_bytes=profile.max_response_bytes,
            max_frame_bytes=profile.max_frame_bytes,
            max_chunks=profile.max_chunks,
            private_network_endpoint=definition.self_hosted,
            proxy_url=definition.proxy_url,
        ),
        api_key=api_key,
        transport=anthropic_proxy_transport(proxy),
    )


def _openai_chat_provider(
    definition: ProviderDefinition,
    profile: ModelProfile,
    api_key: str,
    capabilities: ChatCapabilities,
    proxy: str | None,
) -> ModelProvider:
    """构造OpenAI Chat Provider：先补默认思考强度、放宽默认等待时间，再换算思考相关的请求字段。

    思考字段的换算：声明了思考协议时显式发送开关（实际思考模式不是`off`即开启）；思考时若设置了
    思考Token上限则发上限、不发强度档位，否则发强度档位在该协议下的取值。

    Args:
        definition: `openai_chat`端点定义。
        profile: 模型与各项上限。
        api_key: API Key明文。
        capabilities: 由Profile能力声明转换来的Provider能力。
        proxy: 选定的代理地址；None表示直连。

    Returns:
        OpenAI Chat Provider实例。
    """
    from harnessix.models.openai_chat import OpenAIChatProvider

    definition, profile = with_default_thinking_effort(definition, profile)

    protocol = definition.thinking_protocol
    thinking = effective_thinking(profile, definition)
    io_timeout_seconds, timeout_seconds = (
        (profile.io_timeout_seconds, profile.timeout_seconds)
        if definition.self_hosted
        else effective_timeouts(
            definition.base_url,
            profile.model,
            profile.io_timeout_seconds,
            profile.timeout_seconds,
        )
    )
    return OpenAIChatProvider(
        OpenAIChatConfig(
            base_url=definition.base_url,
            model=profile.model,
            # Key经api_key显式传入；这个变量名只为满足配置合同，不会被读取。
            api_key_env="HARNESSIX_MANAGED_PROVIDER_SECRET",
            capabilities=capabilities,
            max_output_tokens=profile.max_output_tokens,
            timeout_seconds=timeout_seconds,
            io_timeout_seconds=io_timeout_seconds,
            max_attempts=profile.max_attempts,
            retry_delay_seconds=profile.retry_delay_seconds,
            max_request_bytes=profile.max_request_bytes,
            max_response_bytes=profile.max_response_bytes,
            max_frame_bytes=profile.max_frame_bytes,
            max_chunks=profile.max_chunks,
            private_network_endpoint=definition.self_hosted,
            output_token_parameter=(definition.output_token_parameter or "max_completion_tokens"),
            # 声明思考协议的端点显式发送开关（如百炼DeepSeek默认开启思考，关闭须显式false）。
            enable_thinking=None if protocol is None else thinking != "off",
            # 显式给出思考Token上限时发上限，否则发强度档位（协议不支持或该档不发送时为None）。
            thinking_budget=profile.thinking_budget_tokens if thinking != "off" else None,
            reasoning_effort=(
                effort_wire_value(protocol, profile.thinking_effort)
                if thinking != "off" and profile.thinking_budget_tokens is None
                else None
            ),
            thinking_format=_WIRE_THINKING_FORMAT.get(protocol) if protocol else None,
            thinking_tool_steps_only=thinking == "tool_steps",
            omit_tool_choice=definition.omit_tool_choice,
            repair_tool_arguments=definition.repair_tool_arguments,
            prompt_cache="stable_tail" if definition.stable_prompt_prefix else None,
            tool_result_format="text" if definition.compact_tool_results else "json",
            proxy_url=definition.proxy_url,
        ),
        api_key=api_key,
        transport=openai_proxy_transport(proxy),
    )


def _resolve_provider(
    definition: ProviderDefinition,
    profile: ModelProfile,
    secrets: SecretProvider,
    factory: ProviderFactory,
) -> ModelProvider:
    """解析凭据并构造一个候选的Provider；凭据字节无论成败都在返回前清零。

    解析出的凭据必须仍是配置声明的那个名称和版本，否则报`secret_version_changed`。

    Args:
        definition: 端点定义，提供凭据引用。
        profile: 已按重试设置换算过`max_attempts`的Profile。
        secrets: 解析凭据的Secret Provider。
        factory: 构造Provider的函数。

    Returns:
        `factory`构造的Provider。

    Raises:
        KernelError: `secret_version_changed`，名称或版本不符；`secret_unavailable`，凭据读不到
            或格式不能用作API Key。
    """
    material = secrets.resolve(definition.credential.name)
    try:
        if (
            material.name != definition.credential.name
            or material.version != definition.credential.version
        ):
            raise KernelError("secret_version_changed", "Provider Secret版本已经变化")
        key = _provider_api_key(definition, material.value)
        return factory(definition, profile, key)
    finally:
        material.clear()


# 一次请求跨全部候选最多开始的尝试次数；超过时以`invalid_request`结束。
_MAX_ATTEMPTS_PER_REQUEST = 32


class SafeFallbackProvider:
    """统一尝试序号；只有零响应暴露且审计成功后才切换候选。

    对调用方表现为一个模型Provider，内部按回退链顺序持有若干候选。一次请求先用第一个候选；
    它以可重试的传输、限流或服务端内部错误失败，并且此前只产生过尝试与用量账本事件时，
    先把切换决策写入状态库的Fallback链，写成功才改用下一个候选。已有任何响应内容到达过
    调用方、或决策写不进去时，原样交出失败，不切换。

    实例拥有全部候选Provider：`aclose`（或`async with`退出）关闭它们。审计用的状态库由
    调用方持有和关闭，且须在本实例使用期间保持打开。
    """

    def __init__(
        self,
        *,
        config_sha256: str,
        candidates: tuple[ProviderCandidate, ...],
        audit: SQLiteProductConfigStore | None,
    ) -> None:
        """接管一组已构造好的候选。

        Args:
            config_sha256: 候选所依据的配置快照摘要，写入每条Fallback决策。
            candidates: 按回退顺序排列的候选，不能为空。
            audit: 记录Fallback决策的状态库；为None时永不切换到回退候选。

        Raises:
            KernelError: `product_provider_unavailable`，候选为空。
        """
        if not candidates:
            raise KernelError("product_provider_unavailable", "Provider候选为空")
        self.config_sha256 = config_sha256
        self.candidates = candidates
        self.audit = audit
        self._closed = False

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncGenerator[ProviderEvent, None]:
        """实现`ModelProvider.stream`：依次尝试候选，把各候选的事件合成一条连续的事件流。

        各候选的“尝试开始”事件改写成跨候选连续的序号，并标上实际处理请求的Provider标识；
        一次请求跨全部候选最多32次尝试。失败不抛出，以`ResponseFailed`事件结束：实例已关闭
        或尝试次数超限时是`invalid_request`，其余是候选自己报告的失败。

        流程：
        1. 依次打开候选的事件流，把事件转交调用方；
        2. 候选报告失败时，用`_fallback_target`判断能否切换，能切换且`_record_switch`写入成功
           就关闭当前流、改用下一个候选；否则交出这次失败并结束；
        3. 某个事件不属于`_SAFE_FALLBACK_METADATA_EVENTS`时，记为响应已暴露，此后不再切换。

        Args:
            request: 模型请求，原样交给每个候选。
            cancel: 取消令牌；每处理一个事件检查一次，取消时由它抛出。

        Yields:
            各候选产生的Provider事件（尝试开始事件已改写序号与Provider标识）；请求失败时
            最后一个事件是`ResponseFailed`。
        """
        if self._closed:
            yield ResponseFailed(code="invalid_request")
            return
        global_index = 0  # 跨候选连续的尝试序号，从 1 开始
        exposed = False  # 是否已有响应内容到达调用方；为真后不再切换候选
        for position, candidate in enumerate(self.candidates):
            switched = False
            async with aclosing(candidate.provider.stream(request, cancel)) as stream:
                async for event in stream:
                    cancel.checkpoint()
                    if isinstance(event, ModelAttemptStarted):
                        global_index += 1
                        if global_index > _MAX_ATTEMPTS_PER_REQUEST:
                            yield ResponseFailed(code="invalid_request")
                            return
                        yield event.model_copy(
                            update={
                                "index": global_index,
                                "provider": candidate.definition.provider_id,
                            }
                        )
                        continue
                    if isinstance(event, ResponseFailed):
                        following = _fallback_target(self, position, event, exposed=exposed)
                        if following is not None and _record_switch(
                            self, request, candidate, following, event
                        ):
                            switched = True
                            break
                        # 不能切换，或切换决策没有写进状态库：原样交出这次失败。
                        yield event
                        return
                    # 只把已冻结的尝试/用量账本事件视为零暴露元数据；未来新增事件默认
                    # 关闭Fallback窗口，避免新类型被错误当作不可见事件。
                    if not isinstance(event, _SAFE_FALLBACK_METADATA_EVENTS):
                        exposed = True
                    yield event
            if not switched:
                return

    async def aclose(self) -> None:
        """按与构造相反的顺序关闭全部候选Provider；可重复调用。

        某个候选关闭失败不影响其余候选的关闭，全部尝试之后抛出第一个错误。
        """
        if self._closed:
            return
        self._closed = True
        failure: BaseException | None = None
        for candidate in reversed(self.candidates):
            close = getattr(candidate.provider, "aclose", None)
            if close is not None:
                try:
                    await close()
                except BaseException as error:
                    failure = failure or error
        if failure is not None:
            raise failure

    async def __aenter__(self) -> Self:
        """进入上下文，返回本实例。

        Raises:
            KernelError: `product_provider_closed`，实例已经关闭。
        """
        if self._closed:
            raise KernelError("product_provider_closed", "Provider Bundle已经关闭")
        return self

    async def __aexit__(self, *_: object) -> None:
        """退出上下文时关闭全部候选Provider，不吞掉异常。"""
        await self.aclose()


def _fallback_target(
    provider: SafeFallbackProvider, position: int, event: ResponseFailed, *, exposed: bool
) -> ProviderCandidate | None:
    """返回`provider`的第`position`个候选失败后可以改用的下一个候选；不能切换时返回None。

    只有同时满足以下条件才能切换：还没有任何响应内容到达过调用方（`exposed`为假）；失败可重试，
    且错误码属于`_FALLBACK_CODES`（传输、限流、服务端内部错误）；后面还有候选；有记录决策的
    状态库。

    Args:
        provider: 持有候选与状态库的Fallback Provider。
        position: 刚失败的候选在`provider.candidates`里的下标。
        event: 该候选报告的失败。
        exposed: 是否已有响应内容到达调用方。

    Returns:
        下一个候选；不能切换时为None。
    """
    can_switch = (
        not exposed
        and event.retryable
        and event.code in _FALLBACK_CODES
        and position + 1 < len(provider.candidates)
        and provider.audit is not None
    )
    return provider.candidates[position + 1] if can_switch else None


def _record_switch(
    provider: SafeFallbackProvider,
    request: ModelRequest,
    candidate: ProviderCandidate,
    following: ProviderCandidate,
    event: ResponseFailed,
) -> bool:
    """把“从`candidate`改用`following`”的决策写入状态库的Fallback链，返回是否写入成功。

    写入时抛出的任何`Exception`都视为写入失败（返回假），调用方据此不切换；`BaseException`
    （例如取消）照常向上抛出。

    Args:
        provider: 持有状态库与配置摘要的Fallback Provider；调用方已确认`audit`不为None。
        request: 发生失败的模型请求，提供Thread、Turn与步骤号。
        candidate: 失败的候选。
        following: 将要改用的候选。
        event: 触发切换的失败，错误码属于`_FALLBACK_CODES`。

    Returns:
        决策已写入Fallback链时为真，否则为假。
    """
    audit = provider.audit
    try:
        assert audit is not None
        audit.record_fallback(
            config_sha256=provider.config_sha256,
            thread_id=request.thread_id,
            turn_id=request.turn_id,
            step=request.step,
            from_profile=candidate.profile.profile_id,
            from_provider=candidate.definition.provider_id,
            to_profile=following.profile.profile_id,
            to_provider=following.definition.provider_id,
            failure_code=cast(
                Literal["transport", "rate_limit", "provider_internal"],
                event.code,
            ),
        )
    except Exception:
        return False
    return True


def provider_secret_references(
    snapshot: ProductConfigSnapshot, selection: ProfileSelection
) -> tuple[SecretReference, ...]:
    """列出已冻结候选链实际使用的凭据引用，不枚举无关来源或创建Process target。

    Args:
        snapshot: 配置快照。
        selection: 从该快照得到的Profile选择。

    Returns:
        按`selection.profile_chain`顺序排列的凭据引用，链上每个Profile一项（可能重复）。

    Raises:
        KernelError: `product_config_selection_mismatch`，选择不出自这份快照。
    """
    _verify_selection(snapshot, selection)
    profiles = {p.profile_id: p for p in snapshot.config.profiles}
    providers = {p.provider_id: p for p in snapshot.config.providers}
    return tuple(providers[profiles[p].provider_id].credential for p in selection.profile_chain)


async def build_provider_bundle(
    snapshot: ProductConfigSnapshot,
    selection: ProfileSelection,
    secrets: SecretProvider,
    *,
    audit: SQLiteProductConfigStore | None,
    factory: ProviderFactory = default_provider_factory,
) -> SafeFallbackProvider:
    """为选定的回退链逐个解析凭据、构造Provider，并包成一个带安全Fallback的Provider。

    每个候选的最多尝试次数先按配置的`service_failure_retries`换算。任一候选构造失败时，
    已构造的候选全部关闭后抛出原错误。

    Args:
        snapshot: 配置快照。
        selection: 从该快照得到的Profile选择，决定候选及其顺序。
        secrets: 解析凭据的Secret Provider。
        audit: 记录Fallback决策的状态库；为None时永不切换到回退候选。
        factory: 构造Provider的函数，测试时替换。

    Returns:
        拥有全部候选的Provider；由调用方用`aclose`或`async with`关闭。

    Raises:
        KernelError: `product_config_selection_mismatch`，选择不出自这份快照；
            `secret_unavailable`，凭据读不到或格式不能用作API Key；
            `secret_version_changed`，解析出的凭据不是配置声明的名称和版本。
    """
    _verify_selection(snapshot, selection)
    providers = {item.provider_id: item for item in snapshot.config.providers}
    profiles = {item.profile_id: item for item in snapshot.config.profiles}
    retries = snapshot.config.service_failure_retries
    candidates: list[ProviderCandidate] = []
    try:
        for profile_id in selection.profile_chain:
            profile = profiles[profile_id]
            definition = providers[profile.provider_id]
            attempts = request_attempts(retries, profile.max_attempts)
            limited = profile.model_copy(update={"max_attempts": attempts})
            candidates.append(
                ProviderCandidate(
                    profile=profile,
                    definition=definition,
                    provider=_resolve_provider(definition, limited, secrets, factory),
                )
            )
    except BaseException:
        for candidate in reversed(candidates):
            close = getattr(candidate.provider, "aclose", None)
            if close is not None:
                try:
                    await close()
                except BaseException:
                    # 构造失败时保留原始错误，同时尽力关闭全部已构造候选。
                    pass
        raise
    return SafeFallbackProvider(
        config_sha256=snapshot.config_sha256,
        candidates=tuple(candidates),
        audit=audit,
    )


def select_profile(snapshot: ProductConfigSnapshot, profile_id: str | None) -> ProfileSelection:
    """在一份配置快照上选定Profile，并冻结它的回退链。

    Args:
        snapshot: 配置快照。
        profile_id: 要选的Profile；None表示配置里的活动Profile。

    Returns:
        带摘要的Profile选择。

    Raises:
        KernelError: `product_profile_not_found`，Profile不存在或回退关系无效。
    """
    try:
        return build_profile_selection(snapshot.config, snapshot.config_sha256, profile_id)
    except ValueError:
        raise KernelError("product_profile_not_found", "Profile不存在或Fallback图无效") from None
