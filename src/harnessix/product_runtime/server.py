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
from typing import BinaryIO, Literal, TypedDict

from harnessix.agent.ports import DirectToolSource
from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.runtime_options import RuntimeOptions
from harnessix.agent.tool_gateway import CompositeDirectToolSource, ToolGateway
from harnessix.agent.turn_budget_compaction import UnknownUsagePolicy
from harnessix.app_server.artifacts import ScopedProtocolArtifactReader
from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.service import AgentApplicationService
from harnessix.app_server.stdio import run_stdio
from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.context.contracts import ContextFragment
from harnessix.domain.errors import KernelError
from harnessix.product_actions.action_runtime import (
    ProductActionRuntimeOwner,
    open_default_product_action_runtime,
)
from harnessix.product_actions.extension_composition import product_extension_sources
from harnessix.product_actions.native_process import native_tool_name
from harnessix.product_actions.skill_composition import (
    ProductSkills,
    skill_context_fragments,
)
from harnessix.product_config.action_codec import (
    load_product_action_config,
    product_action_config_snapshot,
)
from harnessix.product_config.action_contracts import (
    ProductActionConfigSnapshot,
    ProductActionConfigV1,
    ProductNativeProcessProfile,
)
from harnessix.product_config.action_store import SQLiteProductRuntimeConfigStore
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.contracts import (
    ModelProfile,
    ProductConfigSnapshot,
    ProfileSelection,
    ProviderDefinition,
)
from harnessix.product_config.product_contracts import ProductPreflightReport
from harnessix.product_config.read_time_limit import workspace_read_timeout
from harnessix.product_runtime.agent_context import ProductAgentContext, build_product_agent_context
from harnessix.product_runtime.coding_tool_view import CodingWorkflowToolView
from harnessix.product_runtime.command_ledger import command_ledger_notices
from harnessix.product_runtime.context_budget import product_context_budget
from harnessix.product_runtime.mcp_deferral import McpDeferral, plan_mcp_deferral
from harnessix.product_runtime.model_identity import model_identity_fragment
from harnessix.product_runtime.preflight.runner import (
    ProductPreflightRequest,
    run_product_preflight,
)
from harnessix.product_runtime.provider_bundle import (
    SafeFallbackProvider,
    build_provider_bundle,
    diagnose_configuration,
    environment_secret_provider,
    provider_secret_references,
    select_profile,
)
from harnessix.product_runtime.startup_termination import restore_default_terminate
from harnessix.product_runtime.wrap_up import WrapUpToolView
from harnessix.product_state.session_key.binding import open_product_session_binding
from harnessix.product_state.state_format.inspection import require_current_state_format
from harnessix.product_state.state_owner.owner import ProductStateOwner, product_state_owner
from harnessix.protocol.contracts import SkippedMcpTool, UnavailableMcpServer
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
    """保存预检完成后进入托管生命周期所需的固定启动事实。

    由`run_product_stdio`在取得产品状态目录的Owner之后一次构造，之后只读；
    `_serve_product_stdio`、`_agent_runtime`等装配步骤从它读取启动参数。
    实例只在一次`run_product_stdio`调用内有效，不跨进程、不持久化。

    Attributes:
        config: 预检后重新加载并核对过摘要的v2产品配置快照。
        profile: 本次选中的Profile及其回退链（`select_profile`的结果）。
        actions: 本次使用的Action配置快照（文件、内存配置或零配置探测的结果）。
        workspace_root: 已解析（跟随链接）且确认是目录的Workspace根。
        state_root: 已创建或核对为私有目录、且与Workspace互不包含的产品状态目录。
        git_path: 校验过的Git可执行文件；None表示调用方没有给出，编码工具运行时
            不提供`git_status`、`git_diff`与`git_review`。
        secrets: 从进程环境变量读取凭据的Secret Provider（`environment_secret_provider`）。
        root_owner: 本进程持有的产品状态目录Owner；Action运行时只借用它核对身份，不另取锁。
        completion_guard: 无人值守运行或配置开启时为真：用完整的完成守卫，否则只用交互式守卫。
        limits_notice: 无人值守运行时为真：Turn开头告知模型时限与调用上限，预算关口说明
            落为历史（ADR 0180）。
        continue_after_unknown_usage: 为真时用量未知仍继续（无人值守或免费端点）；
            为假时只在服务方故障后有限次自动重试。
        service_failure_retries: 付费交互模式下服务方故障后最多连续自动重试的次数；
            配置未给出时取`SERVICE_FAILURE_RETRIES`。
    """

    config: ProductConfigSnapshot
    profile: ProfileSelection
    actions: ProductActionConfigSnapshot
    workspace_root: Path
    state_root: Path
    git_path: Path | None
    secrets: SecretProvider
    root_owner: ProductStateOwner
    completion_guard: bool = False
    limits_notice: bool = False
    continue_after_unknown_usage: bool = False
    service_failure_retries: int = SERVICE_FAILURE_RETRIES


def _is_link_or_junction(path: Path) -> bool:
    """判断路径本身是否是符号链接或Windows Junction（只看最后一级，不跟随）。

    Args:
        path: 要检查的路径；不存在时两项判断都为假。

    Returns:
        是符号链接或Junction时为True；`Path`没有`is_junction`方法的Python版本上
        只判断符号链接。
    """
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _private_root(path: str | Path) -> Path:
    """准备产品状态目录并返回其解析后的路径；不存在时以0700创建。

    流程：
    1. Windows上交给`private_state_directory`建立或核对私有目录，然后严格解析返回；
    2. POSIX上若路径已存在（或是悬空链接），要求最后一级是目录且不是链接；不存在时连同
       父目录以0700创建；
    3. 严格解析后要求目录属于当前用户、组与其他用户没有任何权限，再把权限收为0700。
    任一步的`OSError`、`RuntimeError`或`KernelError`都统一转为`product_state_invalid`。

    Args:
        path: 产品状态目录，相对路径按当前工作目录绝对化。

    Returns:
        严格解析（跟随链接）后的状态目录绝对路径。

    Raises:
        KernelError: `product_state_invalid`，路径不是目录、是链接、所有者或权限不符，或无法创建。
    """
    candidate = Path(path).absolute()
    try:
        if os.name == "nt":
            from harnessix.workspace.windows_private_directory import private_state_directory

            private_state_directory(candidate, parents=True, exist_ok=True)
            return candidate.resolve(strict=True)
        # 已存在的路径（包括悬空链接）必须是真实目录，链接一律拒绝，防止状态被引到别处。
        if candidate.exists() or _is_link_or_junction(candidate):
            info = candidate.lstat()
            if not stat.S_ISDIR(info.st_mode) or _is_link_or_junction(candidate):
                raise OSError
        else:
            candidate.mkdir(parents=True, mode=0o700)
        root = candidate.resolve(strict=True)
        # 只接受当前用户独占的目录：组或其他用户有任何权限位时拒绝，而不是自动收紧。
        if os.name == "posix":
            info = root.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise OSError
            root.chmod(0o700)
        return root
    except (OSError, RuntimeError, KernelError):
        raise KernelError("product_state_invalid", "产品状态目录权限或身份无效") from None


def _workspace_root(path: str | Path) -> Path:
    """解析Workspace根（跟随链接）并要求它是已存在的目录。

    Args:
        path: 调用方给出的Workspace路径，相对路径按当前工作目录解析。

    Returns:
        严格解析后的Workspace根绝对路径。

    Raises:
        KernelError: `product_workspace_invalid`，路径不存在、无法解析（如链接循环）或不是目录。
    """
    try:
        root = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError("product_workspace_invalid", "产品Workspace不可用") from None
    if not root.is_dir():
        raise KernelError("product_workspace_invalid", "产品Workspace不是目录")
    return root


def _configuration_file(path: str | Path) -> Path:
    """严格解析产品配置文件路径，供Workspace重叠判断使用。

    只确认路径仍可解析，不重新读取文件、不比较内容；内容是否变化由调用方比较摘要判断。

    Args:
        path: 产品配置文件路径，即预检时读取的同一个路径。

    Returns:
        严格解析（跟随链接）后的配置文件绝对路径。

    Raises:
        KernelError: `product_config_changed`，文件已不存在或无法解析（预检时它还在）。
    """
    try:
        return Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise KernelError("product_config_changed", "产品配置路径在启动期间发生变化") from None


def _absolute_path(path: str | Path) -> Path:
    """只做词法上的绝对化，不访问文件系统、不解析链接。

    Args:
        path: 任意路径，相对路径按当前工作目录绝对化，`..`按词法折叠。

    Returns:
        绝对路径；目标是否存在、是否是链接都不检查。
    """
    return Path(os.path.abspath(path))


def _git_path(path: str | Path) -> Path:
    """校验并解析受信的Git可执行文件路径。

    Windows上交给`validate_windows_git_executable`校验；POSIX上严格解析（跟随链接）并要求
    结果是普通文件，不检查执行位、所有者或内容。

    Args:
        path: 调用方给出的Git可执行文件路径。

    Returns:
        校验通过的Git可执行文件路径（POSIX上是解析后的绝对路径）。

    Raises:
        KernelError: `product_git_invalid`，路径无法解析或不是普通文件；Windows上还可能是
            `validate_windows_git_executable`抛出的`product_git_platform_unsupported`。
    """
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
    """构造启动模式（`mode="startup"`）的预检请求。

    路径只做词法绝对化（Git路径保持原样），不访问文件系统；无头启动不要求TUI依赖。

    Args:
        config_path: 产品配置文件路径。
        action_config_path: Action配置文件路径；None表示没有给出文件。
        profile_id: 要使用的模型Profile；None时预检用配置里的活动Profile。
        workspace: Workspace目录。
        state_directory: 产品状态目录；预检只检查位置与权限，不创建。
        git_executable: Git可执行文件；None时预检跳过Git检查。
        zero_config_actions: 调用方是否请求零配置命令工具；只有`action_config_path`为None
            时才真正写入请求。

    Returns:
        `require_tui=False`的启动预检请求。
    """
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
    """在线程中运行启动预检并返回报告；未就绪时以第一个未通过的必需检查项的错误码失败。

    Args:
        request: `_preflight_request`构造的启动预检请求。

    Returns:
        `ready`为True的预检报告；调用方用其中的配置摘要核对配置在预检后没有变化。

    Raises:
        KernelError: 报告未就绪时抛出，错误码取`checks`中第一个`requirement`为`required`
            且`status`不是`passed`的检查项的`code`。
    """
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
    """解析固定Workspace，并拒绝把产品配置置于其内部。

    流程：
    1. 严格解析Workspace根，不是已存在的目录时失败；
    2. 严格解析产品配置文件，位于Workspace内时失败；
    3. 给出Action配置文件时同样严格解析，位于Workspace内时失败。
    文件系统访问都在线程里执行，不阻塞事件循环。

    Args:
        config_path: 产品配置文件路径。
        action_config_path: Action配置文件路径；None表示没有Action配置文件，跳过第3步。
        workspace: 调用方给出的Workspace路径。

    Returns:
        严格解析后的Workspace根。

    Raises:
        KernelError: `product_workspace_invalid`（第1步）；`product_config_changed`、
            `product_config_overlap`（第2步）；`product_action_config_changed`、
            `product_action_config_overlap`（第3步）。
    """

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
    """解析产品根并在创建私有状态前后拒绝Workspace重叠。

    流程：
    1. 词法绝对化状态目录，与Workspace互相包含时失败（此时还没有创建任何目录）；
    2. 在维护IO线程里创建或核对私有状态目录，总期限 5 秒；
    3. 用解析后的真实路径再核对一次重叠，拦住经父目录链接绕过第1步的情况；
    4. 给出Git路径时校验Git可执行文件。

    Args:
        workspace_root: `_validated_workspace`解析过的Workspace根。
        state_directory: 产品状态目录（调用方传入Owner固定的地址）。
        git_executable: Git可执行文件；None时跳过第4步。

    Returns:
        （解析后的私有状态目录，校验过的Git路径或None）。

    Raises:
        KernelError: `product_state_overlap`（第1、3步）；`product_state_invalid`（第2步）；
            第2步超过 5 秒或被取消时的`maintenance_io_timeout`、`maintenance_io_cancelled`；
            `product_git_invalid`（第4步）。
    """

    # 第1步：先按词法地址拒绝重叠；重叠时在创建目录之前就失败，不会在Workspace里建目录。
    state_candidate = await asyncio.to_thread(_absolute_path, state_directory)
    if state_candidate.is_relative_to(workspace_root) or workspace_root.is_relative_to(
        state_candidate
    ):
        raise KernelError("product_state_overlap", "产品状态目录不能与Workspace互相包含")
    # 第2步：目录准备在维护IO线程里只派发一次；父任务被取消时先等原线程结束再传播取消。
    state_root = await run_maintenance_io(
        lambda control: _prepare_state_root(state_directory, control), budget_seconds=5.0
    )
    # 第3步：按解析后的真实路径复核。
    if state_root.is_relative_to(workspace_root) or workspace_root.is_relative_to(state_root):
        raise KernelError("product_state_overlap", "产品状态目录不能与Workspace互相包含")
    git_path = (
        await asyncio.to_thread(_git_path, git_executable) if git_executable is not None else None
    )
    return state_root, git_path


async def _require_owned_current_state(owner: ProductStateOwner, state_root: Path) -> None:
    """复核状态目录仍由本进程独占，再只读确认其中没有旧版本写下的数据（ADR 0200）。

    在任何Store打开、任何启动恢复扫描读取之前调用：启动恢复会加载全部Route与执行计划，旧版本的
    记录在那里只会表现为损坏。检查只读，不改动任何文件；在线程里执行，不阻塞事件循环。

    Args:
        owner: 本次启动持有的产品状态Owner。
        state_root: `_validated_runtime_paths`解析出的私有状态目录。

    Raises:
        KernelError: `product_state_owner_invalid`，Owner已失效或身份变化（见
            `ProductStateOwner.require`）；`product_state_version_unsupported`，状态目录里有旧版本
            写下的数据，消息写明哪个Store以及导出、清理的做法。
    """
    owner.require(state_root)
    await asyncio.to_thread(require_current_state_format, state_root)


def _prepare_state_root(path: str | Path, control: MaintenanceIOControl) -> Path:
    """在维护IO线程里准备私有状态目录，前后各检查一次取消与期限。

    由`run_maintenance_io`只派发一次；父任务取消时`run_maintenance_io`先等本线程结束，
    随后才允许产品Owner释放，因此目录创建不会与Owner释放交错。

    Args:
        path: 产品状态目录。
        control: 维护IO控制；`checkpoint`在已取消或已超过期限时抛错。

    Returns:
        `_private_root`返回的已解析私有状态目录。

    Raises:
        KernelError: `maintenance_io_cancelled`或`maintenance_io_timeout`（`checkpoint`）；
            `product_state_invalid`（`_private_root`）。
    """
    control.checkpoint()
    root = _private_root(path)
    control.checkpoint()
    return root


def _check_state_overlap(state_directory: str | Path, workspace_root: Path) -> None:
    """在取得产品状态Owner之前只读核对状态目录与Workspace不互相包含。

    用非严格解析（`resolve(strict=False)`）展开已存在的父目录链接，因此经父目录别名指向
    Workspace的状态目录也会被拒绝；整个过程不创建任何文件，因而重叠时不会向Workspace
    写入Owner的锁锚点。

    Args:
        state_directory: 调用方给出的产品状态目录，可以尚不存在。
        workspace_root: 已解析的Workspace根。

    Raises:
        KernelError: `product_state_invalid`，路径无法解析（如链接循环）；
            `product_state_overlap`，状态目录与Workspace互相包含。
    """
    try:
        candidate = Path(state_directory).absolute().resolve(strict=False)
    except (OSError, RuntimeError):
        raise KernelError("product_state_invalid", "产品状态目录地址无效") from None
    if candidate.is_relative_to(workspace_root) or workspace_root.is_relative_to(candidate):
        raise KernelError("product_state_overlap", "产品状态目录不能与Workspace互相包含")


def _container_workspace_paths(actions: ProductActionConfigV1) -> tuple[str, ...]:
    """列出全部容器命令Profile在容器内的工作区挂载点，读工具据此换算模型误用的容器绝对路径。

    Args:
        actions: 本次使用的Action配置。

    Returns:
        去重并排序的容器内路径；Profile没有声明`workspace_path`时取
        `DEFAULT_CONTAINER_WORKSPACE`；没有容器命令Profile时为空元组。
    """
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
    """在单一产品进程内持有Provider、Tool、Action和Agent完整生命周期，运行stdio协议直到结束。

    流程（每一层都是上下文管理器，退出时按相反顺序关闭）：
    1. 打开`product-config.db`配置库，冻结所选Provider凭据的公开输出保护范围；保存本次的
       产品配置快照与Action配置快照，读取在途Route结算要用的Action配置；
    2. 打开Session密钥绑定，初始化并认证`sessions.db`；未知历史或丢失密钥在这里失败，
       此时还没有构造Provider；
    3. 构造并进入Provider Bundle，创建协议请求库与Artifact库；
    4. 进入编码工具运行时与默认产品Action运行时，保存Action恢复扫描与恢复报告；
       Windows上再收敛上次遗留的Git只读读取Lease（`reconcile_windows_git_reads`）；
    5. 进入Agent Runtime，然后按调用方期望值比较并交换产品与Action两个活动配置指针；
    6. 构造固定Workspace的应用服务与协议Server（握手结果带上启动时没连上的MCP Server），撤销
       启动期间的SIGTERM处理（`restore_default_terminate`），在给定流上运行stdio，直到EOF、
       关闭或失败。
    第1到第5步任一步失败都不会开放stdio；第1步保存的快照（`loaded`事件）可能已经持久化，
    但活动指针保持不变。

    Args:
        startup: 预检与路径校验完成后的固定启动事实。
        input_stream: 协议输入的二进制流。
        output_stream: 协议输出的二进制流。
        expected_active_sha256: 调用方认为的当前活动产品配置摘要；None表示调用方认为尚无。
        expected_active_profile: 调用方认为的当前活动Profile；None表示调用方认为尚无。
        expected_active_action_sha256: 调用方认为的当前活动Action配置摘要；None表示调用方
            认为尚无。

    Raises:
        KernelError: 第5步活动指针与期望不符时为`product_config_conflict`或
            `product_action_config_conflict`，Profile不在配置里时为`product_profile_not_found`；
            其余各步由对应组件抛出的错误原样传出。
    """

    # 第1步：配置库与公开输出保护范围贯穿整个服务期间。
    with (
        SQLiteProductRuntimeConfigStore(startup.state_root / "product-config.db") as config_store,
        SecretPublicationScope(
            provider_secret_references(startup.config, startup.profile), startup.secrets
        ) as public_scope,
    ):
        config_store.save_snapshot(startup.config)
        config_store.save_action_snapshot(startup.actions)
        recovery_action = _recovery_action_config(config_store, startup)
        # 第2步：Session密钥绑定与会话库。
        async with open_product_session_binding(startup.state_root, public_scope) as binding:
            # 原事实和稳定Key先验真；未知历史、丢失密钥不得构造Provider或开放协议。
            sessions = SQLiteSessionStore(startup.state_root / "sessions.db", publication=binding)
            await sessions.initialize()
            # 第3步：Provider Bundle、协议请求库与Artifact库。
            bundle = await build_provider_bundle(
                startup.config, startup.profile, public_scope, audit=config_store
            )
            async with bundle:
                requests = SQLiteProtocolRequestStore(sessions.path)
                artifacts = SQLiteArtifactStore(sessions, public_output_protection=public_scope)
                # 第4步：编码工具运行时与产品Action运行时。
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
                        await _reconcile_windows_git_reads(startup.state_root)
                        # 第5步：Agent Runtime就绪后切换活动指针。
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
                            # 第6步：应用服务固定到本次Workspace，运行stdio直到连接结束。
                            service = AgentApplicationService(
                                runtime,
                                sessions,
                                requests,
                                ScopedProtocolArtifactReader(sessions, artifacts, tools),
                                workspace=startup.workspace_root,
                            )
                            server = AgentProtocolServer(
                                service, **_mcp_startup_notices(action_owner)
                            )
                            # 启动结束：SIGTERM恢复为直接结束进程，服务期间的行为不变。
                            restore_default_terminate()
                            await run_stdio(server, input_stream, output_stream)


async def _reconcile_windows_git_reads(state_root: Path) -> None:
    """Windows上收敛上次遗留的Git只读读取Lease；其他平台什么也不做。

    Args:
        state_root: 产品状态目录。
    """
    if os.name == "nt":
        from harnessix.processes.git_read_windows import reconcile_windows_git_reads

        await reconcile_windows_git_reads(state_root)


class _McpStartupNotices(TypedDict):
    """握手结果里关于MCP启动的两项说明，键名就是`AgentProtocolServer`的参数名。

    Attributes:
        unavailable_mcp_servers: 没连上的Server（ADR 0127第2版）。
        skipped_mcp_tools: 连上的Server因定义不合规而跳过的工具（ADR 0127第3版）。
    """

    unavailable_mcp_servers: tuple[UnavailableMcpServer, ...]
    skipped_mcp_tools: tuple[SkippedMcpTool, ...]


def _mcp_startup_notices(action_owner: ProductActionRuntimeOwner) -> _McpStartupNotices:
    """启动时没连上的MCP Server与连上的Server跳过的工具，按启动顺序交给握手结果。

    Args:
        action_owner: 本次启动的产品Action运行时，持有MCP连接结果。

    Returns:
        没连上的Server每个一项（名称与错误码），最多64项；跳过的工具每个一项（Server名称、工具
        名称与错误码），最多256项。没有配置MCP时两项都为空。
    """
    mcp = action_owner.extensions.mcp
    failures = () if mcp is None else mcp.failures
    skipped = () if mcp is None else mcp.skipped
    return _McpStartupNotices(
        unavailable_mcp_servers=tuple(
            UnavailableMcpServer(server_id=server_id, reason=reason)
            for server_id, reason in failures[:64]
        ),
        skipped_mcp_tools=tuple(
            SkippedMcpTool(server_id=item.server_id, tool=item.name, reason=item.reason)
            for item in skipped[:256]
        ),
    )


def _recovery_action_config(
    config_store: SQLiteProductRuntimeConfigStore, startup: _ProductRuntimeStartup
) -> ProductActionConfigV1:
    """选出结算上次遗留的在途Route要用的Action配置。

    在途Route是按上一次活动的Action配置发起的，所以结算时用那份配置，而不是本次的新配置。

    Args:
        config_store: 已打开的产品运行时配置库。
        startup: 本次启动事实，提供本次的Action配置。

    Returns:
        库里活动指针指向的Action配置；从没有激活过时返回本次的Action配置。

    Raises:
        KernelError: `product_action_config_store_corrupt`或`product_action_config_not_found`，
            活动指针或它指向的快照损坏、缺失。
    """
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
    """构造（尚未进入）产品的编码工具运行时：开启正则搜索，Git输出按公开保护遮蔽。

    Args:
        startup: 启动事实，提供Workspace根、Git路径、状态目录、读取时限与容器挂载点。
        artifacts: 工具结果写入的Artifact库。
        public_scope: 公开输出保护范围，用来遮蔽Git输出里的凭据。

    Returns:
        尚未进入的编码工具运行时；调用方用`async with`管理其生命周期。读取时限取配置的
        `workspace_read_timeout`；`git_path`为None时不提供Git只读工具。
    """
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
    """一次产品服务期间已经打开的会话库、模型Provider、Artifact库、公开输出保护、编码工具与Action。

    由`_serve_product_stdio`在各组件都已进入后构造，只用来把它们一起交给`_agent_runtime`；
    本类不拥有这些组件的生命周期，关闭仍由`_serve_product_stdio`的上下文管理器负责。

    Attributes:
        sessions: 已初始化的Session存储（`sessions.db`）。
        bundle: 已进入的Provider Bundle，同时用作主模型Provider与摘要Provider。
        artifacts: 与会话库共用数据库的Artifact库。
        public_scope: 所选Provider凭据的公开输出保护范围。
        tools: 已进入的编码工具运行时，也作为会话基线的观察端口。
        action_owner: 已进入的产品Action运行时Owner，提供能力报告、Action网关、审批应答器与Skill。
    """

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
    2. 确定直接层的来源（`_direct_tools`）；MCP工具多时改为按需加载（`_mcp_deferral`，ADR 0209）；
    3. 按验证通过的原生命令后端选用执行指令，装配Context与压缩策略（`_product_agent_context`），
       按需加载时Context里多一份MCP工具清单；
    4. 构造Agent Runtime：工具视图与命令台账由启动事实决定，行为选项见`_runtime_options`；
       Artifact访问能力显式取编码工具（直接层合成多个来源时不再是编码工具本身）。

    Args:
        startup: 本次启动事实。
        resources: 已打开的服务期组件。

    Returns:
        尚未进入的Agent Runtime；调用方用`async with`管理其生命周期。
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
    direct = _direct_tools(resources)
    deferral = _mcp_deferral(startup, resources, generic_execution, direct)
    context = _product_agent_context(
        startup,
        resources,
        verified,
        generic_execution,
        mcp_listing=deferral.listing if deferral is not None else None,
    )
    return AgentRuntime(
        resources.sessions,
        resources.bundle,
        ToolGateway(
            direct=direct,
            governed=action_owner.agent_gateway,
            deferred=deferral.tools if deferral is not None else None,
        ),
        artifacts=resources.artifacts,
        artifact_access=resources.tools,
        public_output_protection=resources.public_scope,
        approval_responder=action_owner.approval_responder,
        async_context=context.context,
        compaction=context.compaction,
        options=_runtime_options(startup, context),
        summary_provider=resources.bundle,
        model_tool_view=_model_tool_view(generic_execution),
        step_notices=command_ledger_notices(verified),
        session_baseline=resources.tools,
    )


def _runtime_options(
    startup: _ProductRuntimeStartup, context: ProductAgentContext
) -> RuntimeOptions:
    """按本次启动事实确定Agent Runtime的行为选项。

    计划能力与截断恢复固定开启；参数还原、完成守卫、用量未知策略、宿主说明落历史与上限说明由启动
    事实决定；压缩点按Context装配给出的模型窗口校准。

    Args:
        startup: 本次启动事实。
        context: 产品Agent的Context装配结果，提供模型窗口的Token声明。

    Returns:
        交给`AgentRuntime`的行为选项。
    """
    return RuntimeOptions(
        planning_enabled=True,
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
        history_notes=_append_only_requests(startup),
        limits_notice=startup.limits_notice,
        compaction_window=context.compaction_window,
    )


def _direct_tools(resources: _ServingResources) -> DirectToolSource:
    """工具网关直接层的来源：编码工具；有可用Skill时再合入两项Skill工具（ADR 0210）。

    Args:
        resources: 已打开的服务期组件，提供编码工具与Skill。

    Returns:
        没有Skill时是编码工具本身；有Skill时是编码工具在前、Skill工具在后的合成来源。
    """
    skills = resources.action_owner.skills
    if skills is None:
        return resources.tools
    return CompositeDirectToolSource(resources.tools, skills.tools)


def _mcp_deferral(
    startup: _ProductRuntimeStartup,
    resources: _ServingResources,
    generic_execution: bool,
    direct: DirectToolSource,
) -> McpDeferral | None:
    """决定本次启动是否按需加载MCP工具（ADR 0209），启动时算一次，会话期间不变。

    只在工具对模型可见（已验证通用执行）时考虑：固定阶段编码视图按阶段收窄工具，不需要按需加载。
    不按需加载时每步发给模型的工具 = 直接层的工具 + 受管层的工具 + `update_plan`。

    Args:
        startup: 本次启动事实，提供Profile链与压缩设置（换算输入上限）。
        resources: 已打开的服务期组件，提供受管层工具与MCP连接结果。
        generic_execution: 是否已验证通用执行能力。
        direct: 直接层的来源（`_direct_tools`），计入每步发给模型的工具数。

    Returns:
        按需加载的声明与清单；没有连上的MCP工具、工具不可见或没有达到门限时为None。
    """
    mcp = resources.action_owner.extensions.mcp
    if not generic_execution or mcp is None:
        return None
    mcp_tools = tuple(tool for gateway in mcp.gateways for tool in gateway.definitions())
    governed = resources.action_owner.agent_gateway
    offered = (
        len(direct.definitions()) + (len(governed.definitions()) if governed is not None else 0) + 1
    )
    chain = _active_profiles(startup)
    budget = product_context_budget(
        _chain_context_window(chain),
        max(profile.max_output_tokens for profile in chain),
        startup.config.config.compaction,
    )
    return plan_mcp_deferral(mcp_tools, offered, budget.input_limit_utf8_bytes)


def _product_agent_context(
    startup: _ProductRuntimeStartup,
    resources: _ServingResources,
    verified: set[str],
    generic_execution: bool,
    *,
    mcp_listing: ContextFragment | None,
) -> ProductAgentContext:
    """装配产品Agent的Context与压缩策略。

    输出预留取回退链上各Profile输出上限的最大值，窗口取回退链的上下文窗口
    （`_chain_context_window`）。原生命令按后端选用如实描述其执行语义的指令；容器命令保持通用指令。

    Args:
        startup: 本次启动事实，提供Profile链、压缩设置与原生命令Profile。
        resources: 已打开的服务期组件，提供Workspace根与Skill。
        verified: 能力报告里状态为`verified`的能力标识集合。
        generic_execution: 是否已验证`exec_command.*`或`host_command.*`通用执行能力；
            为真时指令按通用执行写，且Skill清单进入Context；为假时（编码阶段视图隐藏
            工具）不宣告Skill。
        mcp_listing: 按需加载时的MCP工具清单片段，排在Skill清单之后；None表示没有。

    Returns:
        产品Agent的Context装配结果（Context、压缩策略与压缩窗口）。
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
        extra_fragments=(
            *_extra_fragments(
                startup, chain, resources.action_owner.skills, tools_visible=generic_execution
            ),
            *((mcp_listing,) if mcp_listing is not None else ()),
        ),
    )


def _native_instructions(
    verified: set[str], profiles: tuple[ProductNativeProcessProfile, ...]
) -> Literal["native", "external_boundary"] | None:
    """按实际验证通过的原生命令后端选择执行指令；未验证的Profile不参与，配置本身不授予权限。

    本机沙箱或沙箱外命令（ADR 0111、0113）用本机命令指令，与外部边界同时验证时仍以其为准，
    外部边界从不得到声称本机沙箱或host_command的指令；只有外部边界命令（ADR 0121）时用外部边界
    指令；没有原生命令时返回None，由调用方按容器命令沿用通用执行指令。

    Args:
        verified: 能力报告里状态为`verified`的能力标识集合。
        profiles: Action配置里的全部原生命令Profile。

    Returns:
        `"native"`：至少一个已验证Profile的后端不是`external_boundary`；
        `"external_boundary"`：已验证的Profile全部是外部边界后端；
        None：没有任何已验证的原生命令Profile。
    """
    backends = {profile.backend for profile in profiles if native_tool_name(profile) in verified}
    if backends - {"external_boundary"}:
        return "native"
    return "external_boundary" if backends else None


def _active_profiles(startup: _ProductRuntimeStartup) -> list[ModelProfile]:
    """列出当前Profile链（含Fallback）的Profile定义；Context策略与Provider选项由此派生。

    Args:
        startup: 本次启动事实，提供选中的Profile链与配置。

    Returns:
        链上各Profile的定义，按它们在配置`profiles`里的顺序（不是回退顺序）。
    """
    chain = set(startup.profile.profile_chain)
    return [profile for profile in startup.config.config.profiles if profile.profile_id in chain]


def _model_tool_view(generic_execution: bool) -> WrapUpToolView:
    """构造模型可见的工具视图：收尾之后不再提供工具（Beta Issue #4）。

    Args:
        generic_execution: 是否已验证通用执行能力。

    Returns:
        包装后的收尾视图；通用执行时内层视图为None（不按阶段筛选工具），否则内层是
        按编码阶段选择工具的`CodingWorkflowToolView`。
    """
    return WrapUpToolView(None if generic_execution else CodingWorkflowToolView())


def _extra_fragments(
    startup: _ProductRuntimeStartup,
    chain: list[ModelProfile],
    skills: ProductSkills | None,
    *,
    tools_visible: bool,
) -> tuple[ContextFragment, ...]:
    """组装主指令之外追加的Context片段：模型身份说明在前，Skill元数据在后。

    模型身份说明让模型被问到身份时按配置回答（Beta Issue #17）。

    Args:
        startup: 本次启动事实，用来找出链上实际使用的Provider。
        chain: 当前Profile链的Profile定义。
        skills: 产品Action运行时发现的Skill；None表示没有Skill。
        tools_visible: 工具是否对模型可见；为假时不宣告Skill。

    Returns:
        第一项是模型身份片段，其后是Skill清单片段（没有Skill或工具不可见时没有这一项）。
    """
    return (
        model_identity_fragment(chain, _active_providers(startup)),
        *skill_context_fragments(skills, tools_visible=tools_visible),
    )


def _active_providers(startup: _ProductRuntimeStartup) -> tuple[ProviderDefinition, ...]:
    """列出当前Profile链（含Fallback）实际使用的Provider定义。

    Args:
        startup: 本次启动事实。

    Returns:
        被链上任一Profile引用的Provider，按它们在配置`providers`里的顺序，不重复。
    """
    used = {profile.provider_id for profile in _active_profiles(startup)}
    return tuple(
        provider for provider in startup.config.config.providers if provider.provider_id in used
    )


def _append_only_requests(startup: _ProductRuntimeStartup) -> bool:
    """链上有稳定前缀的Provider（靠服务端前缀缓存）时，宿主说明落为历史Item，请求只追加。

    其余Provider在同一Session里沿用同一份历史，映射按请求标记不再逐请求附加说明。

    Args:
        startup: 本次启动事实。

    Returns:
        链上任一Provider开启`stable_prompt_prefix`时为True，否则为False。
    """
    return any(provider.stable_prompt_prefix for provider in _active_providers(startup))


def _chain_context_window(chain: list[ModelProfile]) -> int | None:
    """求Profile链共用的上下文窗口：任一Profile未声明窗口时沿用固定上限，否则取最小窗口。

    Args:
        chain: 当前Profile链的Profile定义，调用方保证非空。

    Returns:
        链上各Profile`context_window_tokens`的最小值（模型窗口，配置里声明的Token数）；
        任一Profile没有声明时返回None，由`context_budget`沿用固定上限（见模块文档）。
    """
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

    流程（任一步失败都以`KernelError`结束，此时还没有开放stdio协议）：
    1. 拒绝同时给出Action配置文件与内存Action配置；
    2. 运行启动预检（配置、Action、Workspace、平台与依赖），未就绪时失败；
    3. 严格重载产品配置：摘要与预检时不同时视为配置已变化；
    4. 选择Profile，解析Workspace并拒绝配置文件或Action配置文件位于Workspace内；
    5. 构造环境变量Secret Provider，冻结Action配置快照（文件时核对与预检的摘要），
       运行配置离线诊断；
    6. 只读核对状态目录与Workspace不重叠，然后独占产品状态目录（非阻塞，另一进程持有
       时立即失败），要求没有未决的整体恢复；
    7. 创建或核对私有状态目录与Git路径，复核Owner身份；只读检查状态目录里已有的数据是不是由
       当前格式写成（ADR 0200），有旧版本写下的数据时拒绝，原数据不动；汇总启动事实；
    8. 交给`_serve_product_stdio`装配全部组件、切换活动指针并运行stdio，直到连接结束；
       退出时按相反顺序关闭组件，最后释放状态目录Owner。

    Args:
        config_path: 产品配置文件（v2），不能位于Workspace内。
        action_config_path: Action配置文件，不能位于Workspace内；与`action_config`至多给出
            一个；两者都是None时使用内置配置，或在`zero_config_actions`为真时用零配置。
        profile_id: 要使用的模型Profile；None时用配置里的活动Profile。
        workspace: Workspace根目录，必须是已存在的目录；应用服务固定在这个根上。
        state_directory: 产品私有状态目录，不能与Workspace互相包含；不存在时以0700创建。
        input_stream: 协议输入的二进制流。
        output_stream: 协议输出的二进制流。
        expected_active_sha256: 调用方认为的当前活动模型配置摘要；None表示调用方认为尚无
            活动配置。
        expected_active_profile: 调用方认为的当前活动Profile；None表示调用方认为尚无。
        expected_active_action_sha256: 调用方认为的当前活动Action配置摘要；None表示调用方
            认为尚无。
        git_executable: 受信的Git可执行文件；None时不提供Git只读工具。
        action_config: 内存中的Action配置，替代配置文件；给出时不核对预检的Action摘要。
        zero_config_actions: 没有任何Action配置（文件与内存都没有）时按零配置探测可用的
            命令能力；给出任一种Action配置时忽略。
        unattended: 无人值守运行：启用完整完成守卫与时限说明，用量未知时继续。

    Raises:
        KernelError: `product_action_config_conflict`（同时给出两种Action配置，或活动指针与期望
            不符）、启动预检未通过项的错误码、`product_config_changed`、`product_action_config_changed`、
            `product_config_diagnostic_failed`、`product_workspace_invalid`、
            `product_config_overlap`、`product_action_config_overlap`、`product_state_invalid`、
            `product_state_overlap`、`product_state_busy`、`product_state_owner_unavailable`、
            `product_state_owner_invalid`、`product_state_restore_pending`、`product_git_invalid`、
            `product_state_version_unsupported`（消息写明哪个Store由旧版本写入、如何导出与清理）、
            `product_profile_not_found`、`product_config_conflict`，以及各组件启动失败的错误码。
    """
    # 第1步：两种Action配置来源互斥。
    # Action配置决定Agent能执行哪些命令（每条命令对应一个Profile）。它可以来自文件
    # （action_config_path），也可以来自内存（action_config，供测试或嵌入场景使用）。
    # 两个来源同时给出时无法判断哪份生效，因此直接拒绝。
    if action_config_path is not None and action_config is not None:
        raise KernelError("product_action_config_conflict", "不能同时传入Action配置文件和内存配置")
    # 第2步：启动预检，只检查、不修改任何东西。
    # 预检回答的是"环境能不能跑起来"：Python依赖、git、工作区是否存在、平台是否支持等。
    # 每个检查项标注required（不通过就不启动）或advisory（只是提示）。
    # _preflight_request把参数打包成预检请求；给了内存Action配置时不做零配置探测。
    # _require_startup_preflight在线程里运行预检，不阻塞事件循环；未就绪时抛出第一个
    # required检查项的错误码。预检返回的两个摘要（sha256）在第3步和第5步用来比对。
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

    # 第3步：重新加载产品配置，并与预检时的摘要比较。
    # 摘要（sha256）是内容的指纹：内容一变，摘要就变。预检与这一步之间有时间差，
    # 期间若有人改了配置文件，预检结论就不再适用。摘要不一致时拒绝启动，
    # 保证"检查过的"和"要运行的"是同一份内容。
    loaded = load_product_config(config_path)
    if loaded.config_sha256 != preflight.config_sha256:
        raise KernelError("product_config_changed", "产品配置在预检后发生变化")
    # 第4步：选定模型Profile，解析工作区，确认配置文件不在工作区里。
    # select_profile：从配置中选出要用的模型Profile（profile_id为None时用配置里的活动Profile）。
    # Profile决定用哪个模型、走哪个服务，以及失败时回退到谁。
    # _validated_workspace：工作区必须是已存在的目录；配置文件或Action配置文件若放在工作区内，
    # 直接拒绝，否则Agent可能通过读写工作区改动配置。
    selection = select_profile(loaded, profile_id)
    workspace_root = await _validated_workspace(
        config_path=config_path,
        action_config_path=action_config_path,
        workspace=workspace,
    )
    # 第5步：凭据、Action配置快照与配置离线诊断。
    # environment_secret_provider：凭据从环境变量读取，诊断报告里不含凭据值。
    # action_snapshot：把Action配置冻结成快照，运行期间不再重读文件。文件来源还要核对摘要，
    # 确保与预检时一致；零配置时按本机能力探测生成配置。
    # diagnose_configuration：离线诊断（不发网络请求），检查所选Profile及回退链上每个Profile的
    # 能力、SDK是否安装、凭据能否解析；不通过则启动失败。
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
    # 第6步：独占状态目录。
    # 状态目录存放会话库、审计库等数据，同一时间只能由一个进程使用。
    # 6a. _check_state_overlap（只读）：状态目录不能在工作区里面，也不能包含工作区。
    #     先做这个检查且不创建任何文件，重叠时就不会在用户仓库里留下锁文件。
    #     to_thread让文件系统访问在线程里进行，不阻塞事件循环。
    # 6b. product_state_owner：用操作系统文件锁独占状态目录，非阻塞。拿不到锁立即报
    #     product_state_busy，不排队等待。锁文件放在状态目录之外的锚点目录里。
    #     with退出时释放锁；进程结束（包括崩溃）时系统也会释放，不会留下死锁。
    # 6c. require_ready：确认没有未决的恢复，否则报product_state_restore_pending。
    await asyncio.to_thread(_check_state_overlap, state_directory, workspace_root)
    with product_state_owner(Path(state_directory)) as owner:
        owner.require_ready(owner.state_root)
        # 第7步：创建私有目录，复核所有权，检查数据版本，汇总启动事实。
        # _validated_runtime_paths：创建或核对私有状态目录（权限0700），并用真实路径再次检查
        #   与工作区的重叠，防止经父目录符号链接绕过第6步的字面检查。
        # _require_owned_current_state：确认拿锁之后状态目录仍归本进程；只读检查其中是否有
        #   旧版本写下的数据（ADR 0200）。这一步必须早于任何Store打开和恢复扫描，否则旧格式
        #   记录会被当成"损坏"。发现旧数据就拒绝启动，不迁移，也不改动原数据。
        # _ProductRuntimeStartup：把前面所有结论打包成一个启动对象，交给第8步。
        state_root, git_path = await _validated_runtime_paths(
            workspace_root=workspace_root,
            state_directory=owner.state_root,
            git_executable=git_executable,
        )
        await _require_owned_current_state(owner, state_root)
        startup = _ProductRuntimeStartup(
            config=loaded,
            profile=selection,
            actions=action_snapshot,
            workspace_root=workspace_root,
            state_root=state_root,
            git_path=git_path,
            secrets=secrets,
            root_owner=owner,
            # 完成守卫：模型准备结束回合时的检查（具体规则见完成守卫的实现）。
            # 无人值守时强制使用完整版本。
            completion_guard=unattended or loaded.config.completion_guard,
            # 时限说明：无人值守时，告诉模型本次运行的时限约束。
            limits_notice=unattended,
            # 用量未知时是否继续：免费端点（例如本地模型）没有费用风险，继续；
            # 付费交互模式下停止，交给用户决定；无人值守时一律继续。
            continue_after_unknown_usage=(
                unattended or loaded.config.chain_pricing(selection.selected_profile) == "free"
            ),
            # 服务方故障（如接口报错）时的自动重试次数；配置没写就用默认值SERVICE_FAILURE_RETRIES。
            service_failure_retries=(
                SERVICE_FAILURE_RETRIES
                if loaded.config.service_failure_retries is None
                else loaded.config.service_failure_retries
            ),
        )
        # 第8步：装配组件，切换活动配置指针，运行stdio协议直到连接结束。
        # _serve_product_stdio内部依次建立Provider、Tool、Action、Agent等组件，最后以CAS
        #   （比较并交换）切换"当前生效的配置"：调用方给出它认为的当前配置，库中不符就失败，
        #   不覆盖别人刚激活的配置。之后在stdin/stdout上收发协议消息。
        # 无论正常结束还是抛错，离开with块时：组件按相反顺序关闭，最后释放状态目录的锁。
        await _serve_product_stdio(
            startup,
            input_stream=input_stream,
            output_stream=output_stream,
            expected_active_sha256=expected_active_sha256,
            expected_active_profile=expected_active_profile,
            expected_active_action_sha256=expected_active_action_sha256,
        )
