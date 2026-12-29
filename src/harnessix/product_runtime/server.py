"""启动产品服务：预检、读取配置、独占状态目录、组装引擎，然后处理协议请求直到输入结束。"""

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from agentweft.adapters.langchain_models import LangChainModel
from agentweft.adapters.redaction import MIN_LENGTH
from agentweft.contracts import ModelRequest
from agentweft.storage.database import Database
from langchain_core.language_models import BaseChatModel

from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.service import AgentApplicationService
from harnessix.app_server.stdio import run_stdio
from harnessix.coding.agent import Workbench
from harnessix.coding.containers import Container
from harnessix.coding.desk import Desk
from harnessix.coding.machine import Machine
from harnessix.coding.tools import McpTools, mcp_tools
from harnessix.domain.errors import KernelError
from harnessix.host.engine import BoundModel, running_engine
from harnessix.host.models import chat_model
from harnessix.host.postgres import embedded_postgres
from harnessix.host.records import SavedRecords
from harnessix.host.store import Activation, Store, activate
from harnessix.host.workplace import workplace
from harnessix.product_config.action_codec import (
    load_product_action_config,
    product_action_config_snapshot,
)
from harnessix.product_config.action_contracts import (
    ProductActionConfigSnapshot,
    ProductActionConfigV1,
)
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.contracts import (
    ContextCompaction,
    ModelProfile,
    ProductConfigSnapshot,
    ProfileSelection,
)
from harnessix.product_config.mcp_config import ResolvedMcpServer
from harnessix.product_config.mcp_status import trusted_mcp_servers
from harnessix.product_runtime.diagnosis import secret_values, select_profile
from harnessix.product_runtime.model_identity import model_identity
from harnessix.product_runtime.preflight import (
    ProductPreflightRequest,
    run_product_preflight,
)
from harnessix.product_state.owner import product_state_owner
from harnessix.product_state.version import require_current_state
from harnessix.protocol.contracts import UnavailableMcpServer

# 不核对正在使用的配置。
NOT_CHECKED = Activation()
# 一次模型调用的总时长上限，包括重试；单次尝试的时长由配置决定。
_MODEL_CALL_S = 6 * 3600.0
# 在上下文用到多少时压缩，由用户选择。
_COMPACT_AT: Mapping[ContextCompaction, float] = {"half_window": 1 / 2, "third_window": 1 / 3}
# dcode 固定在所知长度的这个比例处压缩（deepagents 的 `compute_summarization_defaults`）。
_DCODE_COMPACTS_AT = 0.85
# 一次启动最多告诉客户端多少个 MCP 服务没有连上，由协议规定。
_MAX_UNAVAILABLE = 64


@dataclass(frozen=True, slots=True)
class ProductStartup:
    """启动产品服务所需的内容。

    Attributes:
        config: 产品配置。
        selection: 主模型与备用模型。
        actions: 执行配置。
        workspace: 工作区，已解析符号链接。
        unattended: 没有用户可以审批或回答。
    """

    config: ProductConfigSnapshot
    selection: ProfileSelection
    actions: ProductActionConfigSnapshot
    workspace: Path
    unattended: bool

    @property
    def activation(self) -> Activation:
        """本次使用的配置。"""
        return Activation(
            self.config.config_sha256,
            self.selection.selected_profile,
            self.actions.config_sha256,
        )

    @property
    def profiles(self) -> list[ModelProfile]:
        """主模型与备用模型，按使用顺序排列。"""
        profiles = {item.profile_id: item for item in self.config.config.profiles}
        return [profiles[profile_id] for profile_id in self.selection.profile_chain]

    @property
    def context_tokens(self) -> int | None:
        """告诉 dcode 的上下文长度，使它在用户选择的位置压缩；有模型没有说明长度时为 None。"""
        windows = [item.context_window_tokens for item in self.profiles]
        known = [window for window in windows if window]
        if len(known) < len(windows):
            return None
        # 任何一个模型都要能接着对话，因此取最小值。
        return int(min(known) * _COMPACT_AT[self.config.config.compaction] / _DCODE_COMPACTS_AT)


async def run_product_stdio(
    request: ProductPreflightRequest,
    input_stream: BinaryIO,
    output_stream: BinaryIO,
    *,
    expected: Activation = NOT_CHECKED,
    action_config: ProductActionConfigV1 | None = None,
    unattended: bool = False,
) -> None:
    """启动产品服务，处理协议请求直到输入结束。

    Args:
        request: 使用的配置、工作区与状态目录。
        input_stream: 协议输入。
        output_stream: 协议输出。
        expected: 调用方认为正在使用的配置，不同时拒绝启动；没有写明的不核对。
        action_config: 内存中的执行配置，代替 `request` 中的执行配置文件。
        unattended: 没有用户可以审批或回答。

    Raises:
        KernelError: 预检没有通过，配置无效，或状态目录正在使用。
    """
    startup = await asyncio.to_thread(_prepared, request, action_config, unattended)
    with product_state_owner(request.state_directory) as state_root:
        async with running_product(
            startup, state_root, git=request.git_executable, expected=expected
        ) as server:
            await run_stdio(server, input_stream, output_stream)


def _prepared(
    request: ProductPreflightRequest, action_config: ProductActionConfigV1 | None, unattended: bool
) -> ProductStartup:
    """预检并读取配置。

    Args:
        request: 预检参数。
        action_config: 内存中的执行配置。
        unattended: 没有用户可以审批或回答。

    Returns:
        启动所需的内容。
    """
    require_current_state(request.state_directory)
    report = run_product_preflight(request)
    for check in report.checks:
        if check.requirement == "required" and check.status != "passed":
            raise KernelError(check.code, "产品启动预检未通过")
    config = load_product_config(request.config_path)
    if config.config_sha256 != report.config_sha256:
        raise KernelError("product_config_changed", "产品配置在预检后发生变化")
    if action_config:
        actions = product_action_config_snapshot(action_config)
    else:
        actions = load_product_action_config(
            request.action_config_path, zero_config=request.zero_config_actions
        )
    selection = select_profile(config, request.profile_id)
    return ProductStartup(config, selection, actions, request.workspace.resolve(), unattended)


@asynccontextmanager
async def running_product(
    startup: ProductStartup,
    state_root: Path,
    *,
    git: Path | None = None,
    expected: Activation = NOT_CHECKED,
    models: Sequence[BoundModel] = (),
) -> AsyncIterator[AgentProtocolServer]:
    """组装并启动引擎，退出时按相反的顺序停止。

    Args:
        startup: 启动所需的内容。
        state_root: 已经独占的状态目录。
        git: 命令使用的 Git。
        expected: 调用方认为正在使用的配置，没有写明的不核对。
        models: 代替配置中的模型，用于测试。

    Yields:
        协议服务端。
    """
    keys = secret_values(startup.config.config)
    used = _used_keys(startup, keys)
    machine, abilities = workplace(startup.actions.config, startup.workspace, state_root, git)
    await asyncio.to_thread(machine.prepare)
    servers = trusted_mcp_servers(os.environ)
    async with (
        embedded_postgres(state_root) as dsn,
        _opened(dsn) as store,
        mcp_tools(servers, startup.workspace, machine.boundary.private) as mcp,
    ):
        await activate(store.database, startup.activation, expected)
        models = models or _models(startup, keys)
        bench = Workbench(
            machine=machine,
            can=abilities,
            desk=Desk(),
            records=SavedRecords(store.database),
            containers=_containers(startup, machine, keys),
            mcp=mcp,
            secrets=(*used, *_granted_secrets(startup, keys, servers)),
            fallbacks=len(models) - 1,
            context_tokens=startup.context_tokens,
            unattended=startup.unattended,
            identity=model_identity(startup.profiles, startup.config.config.providers),
            strict=startup.unattended or startup.config.config.completion_guard,
            read_timeout_s=startup.config.config.workspace_read_timeout_seconds,
        )
        async with running_engine(dsn, store, bench, models) as engine:
            yield AgentProtocolServer(
                AgentApplicationService(engine, startup.workspace),
                secrets=used,
                unavailable_mcp_servers=_unavailable(mcp),
            )


@asynccontextmanager
async def _opened(dsn: str) -> AsyncIterator[Store]:
    """打开会话存储。

    Args:
        dsn: 数据库连接串。

    Yields:
        会话存储。
    """
    database = Database(dsn)
    await database.open()
    try:
        store = Store(database)
        await store.prepare()
        yield store
    finally:
        await database.close()


def _models(startup: ProductStartup, keys: dict[str, str]) -> list[BoundModel]:
    """创建主模型与备用模型。

    Args:
        startup: 启动所需的内容。
        keys: 密钥。

    Returns:
        模型，按使用顺序排列。
    """
    config = startup.config.config
    providers = {item.provider_id: item for item in config.providers}
    models = []
    for profile in startup.profiles:
        provider = providers[profile.provider_id]
        key, retries = keys[provider.credential.name], config.service_failure_retries
        model = chat_model(provider, profile, key, retries=retries)
        models.append(BoundModel(profile.model, LangChainModel(_always(model)), _MODEL_CALL_S))
    return models


def _always(model: BaseChatModel) -> Callable[[ModelRequest], BaseChatModel]:
    """框架按请求选择模型，这里总是同一个。

    Args:
        model: 模型。

    Returns:
        总是返回这个模型的函数。
    """
    return lambda _: model


def _used_keys(startup: ProductStartup, keys: dict[str, str]) -> tuple[str, ...]:
    """列出正在使用的模型密钥。

    Args:
        startup: 启动所需的内容。
        keys: 模型密钥，按名称。

    Returns:
        密钥，不重复。
    """
    providers = {item.provider_id: item for item in startup.config.config.providers}
    names = {providers[profile.provider_id].credential.name for profile in startup.profiles}
    return tuple(sorted({keys[name] for name in names}))


def _containers(
    startup: ProductStartup, machine: Machine, keys: dict[str, str]
) -> tuple[Container, ...]:
    """列出用户配置的容器。

    Args:
        startup: 启动所需的内容。
        machine: 本机环境。
        keys: 密钥，按名称。

    Returns:
        容器。
    """
    private = machine.boundary.private
    profiles = startup.actions.config.process_profiles
    return tuple(Container(item, startup.workspace, private, keys) for item in profiles)


def _granted_secrets(
    startup: ProductStartup, keys: dict[str, str], servers: tuple[ResolvedMcpServer, ...]
) -> list[str]:
    """列出交给容器与 MCP 服务的密钥，它们可能把密钥写进输出。

    Args:
        startup: 启动所需的内容。
        keys: 密钥，按名称。
        servers: 使用的 MCP 服务。

    Returns:
        密钥，不含过短、遮盖时会误伤普通文字的值，例如端口号。
    """
    profiles = startup.actions.config.process_profiles
    names = {item.name for profile in profiles for item in profile.secret_refs}
    found = {value for name, value in keys.items() if name in names}
    found |= {value for server in servers for value in server.secret_values}
    return sorted(value for value in found if len(value) >= MIN_LENGTH)


def _unavailable(mcp: McpTools) -> tuple[UnavailableMcpServer, ...]:
    """列出没有连上的 MCP 服务。

    Args:
        mcp: 连接结果。

    Returns:
        服务与原因。
    """
    failures = [*mcp.failures.items()][:_MAX_UNAVAILABLE]
    return tuple(UnavailableMcpServer(server_id=name, reason=code) for name, code in failures)
