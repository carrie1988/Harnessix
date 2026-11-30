"""从受控路径装配产品stdio运行时，并在平台或依赖不满足时于开放协议前失败关闭。

`run_product_stdio`是`harnessix agent-server`的运行主体：先做启动预检与配置离线诊断，核对配置
在预检后没有变化、产品配置与状态目录都不与Workspace重叠，再独占产品状态目录，依次打开Session
存储、Provider、读工具、受控Action与AgentRuntime；全部就绪后才切换活动配置指针并开放stdio协议。
任何一步失败都在开放协议之前以`KernelError`结束，不留下半启动的服务。

本模块只负责装配顺序与组件之间的连接；各组件的行为、配置格式与协议本身分别见其所在模块。
"""

from __future__ import annotations

import asyncio
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.turn_budget_compaction import UnknownUsagePolicy
from harnessix.app_server.artifacts import ScopedProtocolArtifactReader
from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.service import AgentApplicationService
from harnessix.app_server.stdio import run_stdio
from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.context.contracts import ContextFragment
from harnessix.domain.errors import KernelError
from harnessix.product_config.action_codec import (
    load_product_action_config,
    product_action_config_snapshot,
)
from harnessix.product_config.action_contracts import (
    ProductActionConfigSnapshot,
    ProductActionConfigV1,
    ProductNativeProcessProfile,
)
from harnessix.product_config.action_runtime import (
    ProductActionRuntimeOwner,
    open_default_product_action_runtime,
)
from harnessix.product_config.action_store import SQLiteProductRuntimeConfigStore
from harnessix.product_config.agent_context import ProductAgentContext, build_product_agent_context
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.coding_tool_view import CodingWorkflowToolView
from harnessix.product_config.command_ledger import command_ledger_notices
from harnessix.product_config.contracts import (
    ModelProfile,
    ProductConfigSnapshot,
    ProfileSelection,
    ProviderDefinition,
)
from harnessix.product_config.extension_composition import product_extension_sources
from harnessix.product_config.model_identity import model_identity_fragment
from harnessix.product_config.native_process import native_tool_name
from harnessix.product_config.preflight.runner import ProductPreflightRequest, run_product_preflight
from harnessix.product_config.product_contracts import ProductPreflightReport
from harnessix.product_config.read_time_limit import workspace_read_timeout
from harnessix.product_config.runtime import (
    SafeFallbackProvider,
    build_provider_bundle,
    diagnose_configuration,
    environment_secret_provider,
    provider_secret_references,
    select_profile,
)
from harnessix.product_config.session_key.binding import open_product_session_binding
from harnessix.product_config.skill_composition import (
    ProductSkills,
    skill_context_fragments,
)
from harnessix.product_config.state_owner.owner import ProductStateOwner, product_state_owner
from harnessix.product_config.wrap_up import WrapUpToolView
from harnessix.protocol.requests import SQLiteProtocolRequestStore
from harnessix.sandbox.contracts import DEFAULT_CONTAINER_WORKSPACE
from harnessix.secrets.provider import SecretProvider
from harnessix.secrets.publication import SecretPublicationScope
from harnessix.session.maintenance_io import MaintenanceIOControl, run_maintenance_io
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.tools.runtime import CodingToolRuntime

# 付费交互模式下，网络中断、限流、服务端错误之后最多连续自动重试次数的默认值；
# 配置里的service_failure_retries可以改。超过后停止并交给用户决定是否继续（ADR 0144）。
SERVICE_FAILURE_RETRIES = 5


@dataclass(frozen=True, slots=True)
class _ProductRuntimeStartup:
    """保存预检完成后进入托管生命周期所需的固定启动事实。"""

    config: ProductConfigSnapshot
    profile: ProfileSelection
    actions: ProductActionConfigSnapshot
    workspace_root: Path
    state_root: Path
    git_path: Path | None
    secrets: SecretProvider
    root_owner: ProductStateOwner
    # 无人值守运行或配置开启时为真：用完整的完成守卫，否则只用交互式守卫。
    completion_guard: bool = False
    # 无人值守运行：Turn开头告知模型时限与调用上限，预算关口说明落为历史（ADR 0180）。
    limits_notice: bool = False
    # 用量未知时仍继续（无人值守或免费端点）；否则只在服务方故障后有限次自动重试。
    continue_after_unknown_usage: bool = False
    service_failure_retries: int = SERVICE_FAILURE_RETRIES


def _is_link_or_junction(path: Path) -> bool:
    """路径本身是否是符号链接或Windows Junction（不跟随）。"""
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _private_root(path: str | Path) -> Path:
    """准备产品状态目录并返回其解析后的路径；不存在时以0700创建。

    POSIX上要求目录不是链接、属于当前用户、组与其他用户没有任何权限，再把权限收为0700；
    Windows上交给`private_state_directory`建立私有目录。

    Raises:
        KernelError: `product_state_invalid`，路径不是目录、是链接、所有者或权限不符，或无法创建。
    """
    candidate = Path(path).absolute()
    try:
        if os.name == "nt":
            from harnessix.workspace.windows_private_directory import private_state_directory

            private_state_directory(candidate, parents=True, exist_ok=True)
            return candidate.resolve(strict=True)
        if candidate.exists() or _is_link_or_junction(candidate):
            info = candidate.lstat()
            if not stat.S_ISDIR(info.st_mode) or _is_link_or_junction(candidate):
                raise OSError
        else:
            candidate.mkdir(parents=True, mode=0o700)
        root = candidate.resolve(strict=True)
        if os.name == "posix":
            info = root.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise OSError
            root.chmod(0o700)
        return root
    except (OSError, RuntimeError, KernelError):
        raise KernelError("product_state_invalid", "产品状态目录权限或身份无效") from None


def _workspace_root(path: str | Path) -> Path:
    """解析Workspace根（跟随链接）并要求它是已存在的目录；否则报`product_workspace_invalid`。"""
    try:
        root = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError("product_workspace_invalid", "产品Workspace不可用") from None
    if not root.is_dir():
        raise KernelError("product_workspace_invalid", "产品Workspace不是目录")
    return root


def _configuration_file(path: str | Path) -> Path:
    """解析配置文件路径；文件已不存在时报`product_config_changed`（预检时它还在）。"""
    try:
        return Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError("product_config_changed", "产品配置路径在启动期间发生变化") from None


def _absolute_path(path: str | Path) -> Path:
    """只做词法上的绝对化，不访问文件系统、不解析链接。"""
    return Path(os.path.abspath(path))


def _git_path(path: str | Path) -> Path:
    """校验并解析Git可执行文件路径；POSIX上要求是已存在的普通文件，否则报`product_git_invalid`。"""
    if os.name == "nt":
        from harnessix.workspace.git_windows_binding import validate_windows_git_executable

        return validate_windows_git_executable(Path(path))
    try:
        executable = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError("product_git_invalid", "Git可执行文件不可用") from None
    if not executable.is_file():
        raise KernelError("product_git_invalid", "Git可执行文件不是普通文件")
    return executable


def _preflight_request(
    *,
    config_path: str | Path,
    action_config_path: str | Path | None,
    profile_id: str | None,
    workspace: str | Path,
    state_directory: str | Path,
    git_executable: str | Path | None,
    zero_config_actions: bool = False,
) -> ProductPreflightRequest:
    """构造启动模式的预检请求；零配置Action只在没有给出Action配置文件时生效。"""
    return ProductPreflightRequest(
        mode="startup",
        config_path=Path(config_path).absolute(),
        action_config_path=(
            Path(action_config_path).absolute() if action_config_path is not None else None
        ),
        profile_id=profile_id,
        workspace=Path(workspace).absolute(),
        state_directory=Path(state_directory).absolute(),
        git_executable=Path(git_executable) if git_executable is not None else None,
        require_tui=False,
        zero_config_actions=zero_config_actions and action_config_path is None,
    )


async def _require_startup_preflight(request: ProductPreflightRequest) -> ProductPreflightReport:
    """在线程中运行启动预检并返回报告；未就绪时以第一个未通过的必需检查项的错误码失败。"""
    preflight = await asyncio.to_thread(run_product_preflight, request)
    if preflight.ready:
        return preflight
    blocker = next(
        item
        for item in preflight.checks
        if item.requirement == "required" and item.status != "passed"
    )
    raise KernelError(blocker.code, "产品启动预检未通过")


async def _validated_workspace(
    *,
    config_path: str | Path,
    action_config_path: str | Path | None,
    workspace: str | Path,
) -> Path:
    """解析固定Workspace，并拒绝把产品配置置于其内部。"""

    workspace_root = await asyncio.to_thread(_workspace_root, workspace)
    config_file = await asyncio.to_thread(_configuration_file, config_path)
    if config_file.is_relative_to(workspace_root):
        raise KernelError("product_config_overlap", "产品配置文件不能位于Workspace内")
    if action_config_path is not None:
        try:
            action_file = await asyncio.to_thread(
                lambda: Path(action_config_path).resolve(strict=True)
            )
        except (OSError, RuntimeError):
            raise KernelError(
                "product_action_config_changed", "Product Action配置路径在启动期间发生变化"
            ) from None
        if action_file.is_relative_to(workspace_root):
            raise KernelError(
                "product_action_config_overlap", "Product Action配置文件不能位于Workspace内"
            )
    return workspace_root


async def _validated_runtime_paths(
    *,
    workspace_root: Path,
    state_directory: str | Path,
    git_executable: str | Path | None,
) -> tuple[Path, Path | None]:
    """解析产品根并在创建私有状态前后拒绝Workspace重叠。"""

    state_candidate = await asyncio.to_thread(_absolute_path, state_directory)
    if state_candidate.is_relative_to(workspace_root) or workspace_root.is_relative_to(
        state_candidate
    ):
        raise KernelError("product_state_overlap", "产品状态目录不能与Workspace互相包含")
    state_root = await run_maintenance_io(
        lambda control: _prepare_state_root(state_directory, control), budget_seconds=5.0
    )
    if state_root.is_relative_to(workspace_root) or workspace_root.is_relative_to(state_root):
        raise KernelError("product_state_overlap", "产品状态目录不能与Workspace互相包含")
    git_path = (
        await asyncio.to_thread(_git_path, git_executable) if git_executable is not None else None
    )
    return state_root, git_path


def _prepare_state_root(path: str | Path, control: MaintenanceIOControl) -> Path:
    """只派发一次目录准备；父取消先结算原写入线程，随后才允许产品Owner释放。"""
    control.checkpoint()
    root = _private_root(path)
    control.checkpoint()
    return root


def _check_state_overlap(state_directory: str | Path, workspace_root: Path) -> None:
    """只读核对根地址及已存在的父目录别名，不向Workspace创建外部锁锚点。"""
    try:
        candidate = Path(state_directory).absolute().resolve(strict=False)
    except (OSError, RuntimeError):
        raise KernelError("product_state_invalid", "产品状态目录地址无效") from None
    if candidate.is_relative_to(workspace_root) or workspace_root.is_relative_to(candidate):
        raise KernelError("product_state_overlap", "产品状态目录不能与Workspace互相包含")


def _container_workspace_paths(actions: ProductActionConfigV1) -> tuple[str, ...]:
    """命令容器内工作区挂载点：读工具据此换算模型误用的容器绝对路径。"""
    return tuple(
        sorted(
            {
                profile.workspace_path or DEFAULT_CONTAINER_WORKSPACE
                for profile in actions.process_profiles
            }
        )
    )


async def _serve_product_stdio(
    startup: _ProductRuntimeStartup,
    *,
    input_stream: BinaryIO,
    output_stream: BinaryIO,
    expected_active_sha256: str | None,
    expected_active_profile: str | None,
    expected_active_action_sha256: str | None,
) -> None:
    """在单一产品进程内持有Provider、Tool、Action和Agent完整生命周期。"""

    with (
        SQLiteProductRuntimeConfigStore(startup.state_root / "product-config.db") as config_store,
        SecretPublicationScope(
            provider_secret_references(startup.config, startup.profile), startup.secrets
        ) as public_scope,
    ):
        config_store.save_snapshot(startup.config)
        config_store.save_action_snapshot(startup.actions)
        recovery_action = _recovery_action_config(config_store, startup)
        async with open_product_session_binding(startup.state_root, public_scope) as binding:
            # 原事实和稳定Key先验真；未知历史、丢失密钥不得构造Provider或开放协议。
            sessions = SQLiteSessionStore(startup.state_root / "sessions.db", publication=binding)
            await sessions.initialize()
            bundle = await build_provider_bundle(
                startup.config, startup.profile, public_scope, audit=config_store
            )
            async with bundle:
                requests = SQLiteProtocolRequestStore(sessions.path)
                artifacts = SQLiteArtifactStore(sessions, public_output_protection=public_scope)
                async with _coding_tool_runtime(startup, artifacts, public_scope) as tools:
                    async with open_default_product_action_runtime(
                        startup.state_root,
                        startup.workspace_root,
                        artifacts,
                        startup.secrets,
                        startup.actions.config,
                        artifact_workspace_scope=tools.workspace_scope,
                        recovery_config=recovery_action,
                        output_redaction=public_scope,
                        root_owner=startup.root_owner,
                        extensions=product_extension_sources(startup.workspace_root),
                    ) as action_owner:
                        config_store.save_action_recovery_scan(action_owner.recovery_scan)
                        config_store.save_action_recovery_report(action_owner.recovery)
                        if os.name == "nt":
                            from harnessix.processes.git_read_windows import (
                                reconcile_windows_git_reads,
                            )

                            await reconcile_windows_git_reads(startup.state_root)
                        resources = _ServingResources(
                            sessions, bundle, artifacts, public_scope, tools, action_owner
                        )
                        async with _agent_runtime(startup, resources) as runtime:
                            # 全部组件就绪后才原子发布Product与Action活动指针并开放stdio。
                            config_store.activate_runtime(
                                startup.config,
                                startup.profile.selected_profile,
                                startup.actions,
                                expected_active_sha256=expected_active_sha256,
                                expected_active_profile=expected_active_profile,
                                expected_active_action_sha256=expected_active_action_sha256,
                            )
                            service = AgentApplicationService(
                                runtime,
                                sessions,
                                requests,
                                ScopedProtocolArtifactReader(sessions, artifacts, tools),
                                workspace=startup.workspace_root,
                            )
                            await run_stdio(
                                AgentProtocolServer(service), input_stream, output_stream
                            )


def _recovery_action_config(
    config_store: SQLiteProductRuntimeConfigStore, startup: _ProductRuntimeStartup
) -> ProductActionConfigV1:
    """结算在途Route要用的Action配置：上一次活动的配置；从没有激活过时就是本次的配置。"""
    previous_action_sha256 = config_store.active_action()
    return (
        startup.actions.config
        if previous_action_sha256 is None
        else config_store.load_action_snapshot(previous_action_sha256).config
    )


def _coding_tool_runtime(
    startup: _ProductRuntimeStartup,
    artifacts: SQLiteArtifactStore,
    public_scope: SecretPublicationScope,
) -> CodingToolRuntime:
    """构造（尚未进入）产品的编码工具运行时：开启正则搜索，Git输出按公开保护遮蔽。"""
    return CodingToolRuntime(
        startup.workspace_root,
        artifacts=artifacts,
        git_executable=startup.git_path,
        git_state_directory=startup.state_root,
        git_output_redaction=public_scope,
        enable_regex_search=True,
        read_timeout_seconds=workspace_read_timeout(startup.config.config),
        container_workspace_paths=_container_workspace_paths(startup.actions.config),
    )


@dataclass(frozen=True, slots=True)
class _ServingResources:
    """一次产品服务期间已经打开的会话库、模型Provider、Artifact库、公开输出保护、编码工具与Action。"""

    sessions: SQLiteSessionStore
    bundle: SafeFallbackProvider
    artifacts: SQLiteArtifactStore
    public_scope: SecretPublicationScope
    tools: CodingToolRuntime
    action_owner: ProductActionRuntimeOwner


def _agent_runtime(startup: _ProductRuntimeStartup, resources: _ServingResources) -> AgentRuntime:
    """按本次启动实际验证通过的能力构造（尚未进入）Agent Runtime。

    步骤：
    1. 收集能力报告里状态为`verified`的能力标识；有`exec_command.*`或`host_command.*`时开启
       通用执行（只有实际探测通过的能力才切换指令与工具视图，配置本身不授予权限）；
    2. 按验证通过的原生命令后端选用执行指令，装配Context与压缩策略（`_product_agent_context`）；
    3. 构造Agent Runtime：工具视图、完成守卫、用量未知策略与命令台账都由启动事实决定。
    """
    action_owner = resources.action_owner
    verified = {
        capability.capability_id
        for capability in action_owner.report.capabilities
        if capability.status == "verified"
    }
    generic_execution = any(
        tool.startswith(("exec_command.", "host_command.")) for tool in verified
    )
    context = _product_agent_context(startup, resources, verified, generic_execution)
    return AgentRuntime(
        resources.sessions,
        resources.bundle,
        scoped_tools=resources.tools,
        artifacts=resources.artifacts,
        public_output_protection=resources.public_scope,
        trusted_actions=action_owner.agent_gateway,
        approval_responder=action_owner.approval_responder,
        async_context=context.context,
        compaction=context.compaction,
        compaction_window=context.compaction_window,
        summary_provider=resources.bundle,
        model_tool_view=_model_tool_view(generic_execution),
        enable_planning=True,
        normalize_stringified_arguments=any(
            provider.normalize_tool_arguments for provider in _active_providers(startup)
        ),
        # 无人值守用完整守卫；终端界面只在模型宣布下一步却没有动作时提示它继续。
        completion_guard="full" if startup.completion_guard else "interactive",
        unknown_usage=UnknownUsagePolicy(
            always=startup.continue_after_unknown_usage,
            service_failure_retries=startup.service_failure_retries,
        ),
        recover_truncated_replies=True,
        step_notices=command_ledger_notices(verified),
        session_baseline=resources.tools,
        history_notes=_append_only_requests(startup),
        limits_notice=startup.limits_notice,
    )


def _product_agent_context(
    startup: _ProductRuntimeStartup,
    resources: _ServingResources,
    verified: set[str],
    generic_execution: bool,
) -> ProductAgentContext:
    """装配产品Agent的Context与压缩策略。

    输出预留取回退链上各Profile输出上限的最大值，窗口取回退链的上下文窗口
    （`_chain_context_window`）。原生命令按后端选用如实描述其执行语义的指令；容器命令保持通用指令。
    """
    native_instructions = _native_instructions(
        verified, startup.actions.config.native_process_profiles
    )
    chain = _active_profiles(startup)
    return build_product_agent_context(
        resources.tools.workspace_root,
        max_output_tokens=max(profile.max_output_tokens for profile in chain),
        context_window_tokens=_chain_context_window(chain),
        context_compaction=startup.config.config.compaction,
        generic_execution=generic_execution,
        native_execution=native_instructions == "native",
        external_boundary_execution=native_instructions == "external_boundary",
        enable_planning=True,
        enable_regex_search=True,
        extra_fragments=_extra_fragments(
            startup, chain, resources.action_owner.skills, tools_visible=generic_execution
        ),
    )


def _native_instructions(
    verified: set[str], profiles: tuple[ProductNativeProcessProfile, ...]
) -> Literal["native", "external_boundary"] | None:
    """按实际验证通过的原生命令后端选择执行指令；未验证的Profile不参与，配置本身不授予权限。

    本机沙箱或沙箱外命令（ADR 0111、0113）用本机命令指令，与外部边界同时验证时仍以其为准，
    外部边界从不得到声称本机沙箱或host_command的指令；只有外部边界命令（ADR 0121）时用外部边界
    指令；没有原生命令时返回None，由调用方按容器命令沿用通用执行指令。
    """
    backends = {profile.backend for profile in profiles if native_tool_name(profile) in verified}
    if backends - {"external_boundary"}:
        return "native"
    return "external_boundary" if backends else None


def _active_profiles(startup: _ProductRuntimeStartup) -> list[ModelProfile]:
    """当前Profile链（含Fallback）的Profile定义，按配置顺序；Context策略与Provider选项由此派生。"""
    chain = set(startup.profile.profile_chain)
    return [profile for profile in startup.config.config.profiles if profile.profile_id in chain]


def _model_tool_view(generic_execution: bool) -> WrapUpToolView:
    """收尾之后不再提供工具（Beta Issue #4）；通用执行之外仍按编码阶段视图选择工具。"""
    return WrapUpToolView(None if generic_execution else CodingWorkflowToolView())


def _extra_fragments(
    startup: _ProductRuntimeStartup,
    chain: list[ModelProfile],
    skills: ProductSkills | None,
    *,
    tools_visible: bool,
) -> tuple[ContextFragment, ...]:
    """模型身份说明在前（被问到身份时按配置回答，Beta Issue #17），Skill元数据在后。"""
    return (
        model_identity_fragment(chain, _active_providers(startup)),
        *skill_context_fragments(skills, tools_visible=tools_visible),
    )


def _active_providers(startup: _ProductRuntimeStartup) -> tuple[ProviderDefinition, ...]:
    """当前Profile链（含Fallback）实际使用的Provider定义。"""
    used = {profile.provider_id for profile in _active_profiles(startup)}
    return tuple(
        provider for provider in startup.config.config.providers if provider.provider_id in used
    )


def _append_only_requests(startup: _ProductRuntimeStartup) -> bool:
    """链上有稳定前缀的Provider（靠服务端前缀缓存）时，宿主说明落为历史Item，请求只追加。

    其余Provider在同一Session里沿用同一份历史，映射按请求标记不再逐请求附加说明。
    """
    return any(provider.stable_prompt_prefix for provider in _active_providers(startup))


def _chain_context_window(chain: list[ModelProfile]) -> int | None:
    """Profile链共用一个Context策略：任一Profile未声明窗口时沿用固定上限，否则取最小窗口。"""
    windows = [profile.context_window_tokens for profile in chain]
    if any(window is None for window in windows):
        return None
    return min(window for window in windows if window is not None)


async def run_product_stdio(
    *,
    config_path: str | Path,
    action_config_path: str | Path | None = None,
    profile_id: str | None,
    workspace: str | Path,
    state_directory: str | Path,
    input_stream: BinaryIO,
    output_stream: BinaryIO,
    expected_active_sha256: str | None = None,
    expected_active_profile: str | None = None,
    expected_active_action_sha256: str | None = None,
    git_executable: str | Path | None = None,
    action_config: ProductActionConfigV1 | None = None,
    zero_config_actions: bool = False,
    unattended: bool = False,
) -> None:
    """预检、装配并在给定的二进制流上运行产品Agent Server，直到协议连接结束。

    启动期间同一状态目录只允许一个进程持有；配置在预检之后发生变化即拒绝启动。活动配置指针以
    比较并交换的方式切换：给出的期望值与库中不符时启动失败，不覆盖别人刚激活的配置。

    Args:
        config_path: 产品配置文件（v2），不能位于Workspace内。
        action_config_path: Action配置文件；与`action_config`至多给出一个。
        profile_id: 要使用的模型Profile；None时用配置里的活动Profile。
        workspace: Workspace根目录。
        state_directory: 产品私有状态目录，不能与Workspace互相包含；不存在时创建。
        input_stream: 协议输入流。
        output_stream: 协议输出流。
        expected_active_sha256: 调用方认为的当前活动模型配置摘要。
        expected_active_profile: 调用方认为的当前活动Profile。
        expected_active_action_sha256: 调用方认为的当前活动Action配置摘要。
        git_executable: 受信的Git可执行文件；None时不提供Git只读工具。
        action_config: 内存中的Action配置，替代配置文件。
        zero_config_actions: 没有任何Action配置时按零配置探测可用的命令能力。
        unattended: 无人值守运行：启用完整完成守卫与时限说明，用量未知时继续。

    Raises:
        KernelError: `product_action_config_conflict`（同时给出两种Action配置，或活动指针与期望
            不符）、启动预检未通过项的错误码、`product_config_migration_required`、
            `product_config_changed`、`product_action_config_changed`、
            `product_config_diagnostic_failed`、`product_workspace_invalid`、
            `product_config_overlap`、`product_action_config_overlap`、`product_state_invalid`、
            `product_state_overlap`、`product_state_busy`、`product_git_invalid`、
            `product_profile_not_found`、`product_config_conflict`，以及各组件启动失败的错误码。
    """
    if action_config_path is not None and action_config is not None:
        raise KernelError("product_action_config_conflict", "不能同时传入Action配置文件和内存配置")
    request = _preflight_request(
        config_path=config_path,
        action_config_path=action_config_path,
        profile_id=profile_id,
        workspace=workspace,
        state_directory=state_directory,
        git_executable=git_executable,
        zero_config_actions=zero_config_actions and action_config is None,
    )
    preflight = await _require_startup_preflight(request)

    loaded = load_product_config(config_path, allow_legacy=True)
    if not isinstance(loaded, ProductConfigSnapshot):
        raise KernelError("product_config_migration_required", "产品配置必须先迁移到v2")
    if loaded.config_sha256 != preflight.config_sha256:
        raise KernelError("product_config_changed", "产品配置在预检后发生变化")
    selection = select_profile(loaded, profile_id)
    workspace_root = await _validated_workspace(
        config_path=config_path,
        action_config_path=action_config_path,
        workspace=workspace,
    )
    secrets = environment_secret_provider(loaded.config)
    action_snapshot = (
        product_action_config_snapshot(action_config)
        if action_config is not None
        else load_product_action_config(action_config_path, zero_config=True)
        if request.zero_config_actions
        else load_product_action_config(action_config_path)
    )
    if action_config is None and action_snapshot.config_sha256 != preflight.action_config_sha256:
        raise KernelError("product_action_config_changed", "Product Action配置在预检后发生变化")
    report = diagnose_configuration(loaded, selection, secrets)
    if not report.ready:
        raise KernelError("product_config_diagnostic_failed", "产品配置离线诊断未通过")
    # 只读路径预检先于创建根外锁，拒绝Workspace重叠时不向用户仓库写入锚点。
    await asyncio.to_thread(_check_state_overlap, state_directory, workspace_root)
    with product_state_owner(Path(state_directory)) as owner:
        owner.require_ready(owner.state_root)
        state_root, git_path = await _validated_runtime_paths(
            workspace_root=workspace_root,
            state_directory=owner.state_root,
            git_executable=git_executable,
        )
        owner.require(state_root)
        startup = _ProductRuntimeStartup(
            config=loaded,
            profile=selection,
            actions=action_snapshot,
            workspace_root=workspace_root,
            state_root=state_root,
            git_path=git_path,
            secrets=secrets,
            root_owner=owner,
            completion_guard=unattended or loaded.config.completion_guard,
            limits_notice=unattended,
            # 本地端点没有费用风险；付费交互模式下只对服务方故障自动重试有限次，其余停止并交给用户。
            continue_after_unknown_usage=(
                unattended or loaded.config.chain_pricing(selection.selected_profile) == "free"
            ),
            service_failure_retries=(
                SERVICE_FAILURE_RETRIES
                if loaded.config.service_failure_retries is None
                else loaded.config.service_failure_retries
            ),
        )
        await _serve_product_stdio(
            startup,
            input_stream=input_stream,
            output_stream=output_stream,
            expected_active_sha256=expected_active_sha256,
            expected_active_profile=expected_active_profile,
            expected_active_action_sha256=expected_active_action_sha256,
        )
