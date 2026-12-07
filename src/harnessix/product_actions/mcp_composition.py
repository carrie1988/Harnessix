"""产品MCP装配（ADR 0127）：会话启动时连接已信任的本机Server，工具以“每次审批”接入统一Action入口。

Server自报的只读标注和描述不可信，所有工具都按外部写入、高风险处理；调用发出后的失败为结果未知，
不自动重放，Reconcile只能交给人工。单个Server启动失败不阻塞会话；Server里定义不合规的工具只跳过
它自己（ADR 0127第3版）。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.mcp.actions import (
    McpTrustedToolPolicy,
    build_mcp_action_definition,
    mcp_tool_version,
    static_mcp_resource_resolver,
)
from harnessix.mcp.contracts import McpCatalogSnapshot, McpToolSnapshot
from harnessix.mcp.host_target import McpHostStdioTarget
from harnessix.mcp.runtime import McpClientConnection, McpSkippedTool
from harnessix.mcp.store import SQLiteMcpStore
from harnessix.product_actions.action_composition import FixedProductActionEnvironment
from harnessix.product_config.mcp_config import ResolvedMcpServer
from harnessix.trusted_actions.agent_gateway import RouterBackedAgentActionGateway
from harnessix.trusted_actions.contracts import ActionExecutionOutcome, ActionRoutePlan
from harnessix.trusted_actions.router import TrustedActionRouter, canonical_action_resource

# 展示给模型的工具说明上限（含`[MCP <server>]`前缀）；Server自报的说明超出部分截断。
_MAX_DESCRIPTION_CHARS = 2048
# 产品里每个Server建立连接与首次读取工具列表各自的时限（秒，ADR 0127第2版）。`npx`、`uvx`第一次
# 运行要先下载包，实测Windows 33.5秒、Linux 44.5秒，内核默认的30秒会让它们第一次必然失败；
# 内核默认值仍是30秒，供容器路径使用（镜像里已经装好，不需要下载）。
_STARTUP_TIMEOUT_SECONDS = 120.0
# 本模块的日志记录器；Server连接失败时记一条警告（只含Server标识与错误码）。
_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProductMcp:
    """一次启动连上的Server的工具入口，没连上的Server和原因，以及连上的Server跳过的工具。

    由`open_product_mcp`创建，只在它的上下文内有效。

    Attributes:
        gateways: 每个连上且至少有一个工具的Server一个Gateway，按`servers`的顺序。
        failures: 没连上的（Server标识，错误码）对，按`servers`的顺序。
        skipped: 连上的Server因定义不合规而跳过的工具，按`servers`的顺序、同一Server内按原名。
    """

    gateways: tuple[RouterBackedAgentActionGateway, ...]
    failures: tuple[tuple[str, str], ...]
    skipped: tuple[McpSkippedTool, ...] = ()


def mcp_host_target(server: ResolvedMcpServer, workspace_root: Path) -> McpHostStdioTarget:
    """把已解析的Server转成本机stdio启动目标：工作目录固定为工作区根，定义摘要取信任指纹，
    启动与首次读取工具列表各有`_STARTUP_TIMEOUT_SECONDS`秒。

    Args:
        server: 已解析、可以启动的Server。
        workspace_root: 工作区根，作为Server进程的工作目录。

    Returns:
        本机stdio启动目标，带展开后的环境与需要脱敏的值。

    Raises:
        KernelError: `mcp_target_invalid`，工作区根不是绝对路径。
    """
    return McpHostStdioTarget(
        server_id=server.definition.server_id,
        command=server.command,
        arguments=server.arguments,
        working_directory=workspace_root,
        definition_sha256=server.fingerprint,
        environment=server.environment,
        secret_values=server.secret_values,
        startup_timeout_seconds=_STARTUP_TIMEOUT_SECONDS,
    )


@asynccontextmanager
async def open_product_mcp(
    router: TrustedActionRouter,
    environment: FixedProductActionEnvironment,
    workspace_root: Path,
    servers: tuple[ResolvedMcpServer, ...],
) -> AsyncIterator[ProductMcp | None]:
    """连接已信任的本机MCP Server，把它们的工具注册进Router并交出工具入口。

    目录快照只在进程内；会话结束时关闭连接，SDK随之结束Server进程。

    流程：
    1. 没有Server时交出`None`；
    2. 在临时目录里建一个只供本次使用的MCP目录库；
    3. 按顺序逐个连接：失败的记入失败清单并继续；连上的记下跳过的工具、登记关闭回调，有工具时
       注册并生成Gateway；
    4. 交出结果；退出上下文时按相反顺序关闭Gateway、连接与临时目录。

    Args:
        router: 本次启动的Router，MCP工具注册在这里。
        environment: 固定产品环境，为每次调用提供规划Context。
        workspace_root: 工作区根，作为Server进程的工作目录。
        servers: 已信任且可以启动的Server。

    Yields:
        连接结果；`servers`为空时为`None`。
    """

    if not servers:
        yield None
        return
    async with AsyncExitStack() as stack:
        directory = stack.enter_context(TemporaryDirectory(prefix="harnessix-mcp-"))
        store = stack.enter_context(SQLiteMcpStore(Path(directory) / "mcp.db"))
        gateways: list[RouterBackedAgentActionGateway] = []
        failures: list[tuple[str, str]] = []
        skipped: list[McpSkippedTool] = []
        for target in (mcp_host_target(server, workspace_root) for server in servers):
            # 依次连接：SDK的stdio上下文必须在进入它的同一任务里退出，并发连接会让关闭失败。
            result = await _connect(target, store)
            if isinstance(result, str):
                failures.append((target.server_id, result))
                continue
            skipped.extend(result.skipped_tools)
            stack.push_async_callback(result.aclose)
            gateway = _server_gateway(router, environment, result)
            if gateway is not None:
                stack.callback(gateway.close)
                gateways.append(gateway)
        yield ProductMcp(tuple(gateways), tuple(failures), tuple(skipped))


async def _connect(target: McpHostStdioTarget, store: SQLiteMcpStore) -> McpClientConnection | str:
    """连接一个Server；失败时不抛出，记一条警告并返回错误码，由调用方记入失败清单。

    连上但跳过了工具时也记一条警告（只含Server标识与个数）。

    Args:
        target: Server的启动目标。
        store: 本次使用的MCP目录库。

    Returns:
        连接成功时返回连接；连接抛出`KernelError`时返回它的错误码。其他异常不捕获。
    """
    try:
        connection = await McpClientConnection.connect(target, store)
    except KernelError as error:
        _logger.warning("mcp server unavailable: server=%s code=%s", target.server_id, error.code)
        return error.code
    if connection.skipped_tools:
        _logger.warning(
            "mcp tools skipped: server=%s count=%d", target.server_id, len(connection.skipped_tools)
        )
    return connection


def _server_gateway(
    router: TrustedActionRouter,
    environment: FixedProductActionEnvironment,
    connection: McpClientConnection,
) -> RouterBackedAgentActionGateway | None:
    """把一个已连接Server的全部工具注册到Router并包成一个Gateway；Server没有工具时为None。

    Args:
        router: 本次启动的Router。
        environment: 固定产品环境；Gateway以它为每次调用给出规划Context。
        connection: 已连接的Server。

    Returns:
        来源为`mcp`、来源标识为Server标识的Gateway；Server没有工具时返回`None`。

    Raises:
        KernelError: Router注册定义失败时抛出。
    """
    catalog = connection.catalog
    if not catalog.tools:
        return None
    descriptors = []
    for tool in catalog.tools:
        descriptor = _descriptor(connection.server_id, catalog, tool)
        policy = _policy(connection.server_id, tool)
        router.register(build_mcp_action_definition(connection, policy, descriptor=descriptor))
        descriptors.append(descriptor)
    return RouterBackedAgentActionGateway(
        router,
        tuple(descriptors),
        lambda thread, _turn, _call: environment.context(thread.workspace),
        source="mcp",
        source_id=connection.server_id,
    )


def _descriptor(
    server_id: str, catalog: McpCatalogSnapshot, tool: McpToolSnapshot
) -> ToolDescriptor:
    """一个MCP工具展示给模型的描述：说明压成单行并标明来自哪个Server。

    风险属性不采信Server的自报：一律按写操作、高风险、需要审批声明。

    Args:
        server_id: Server标识，写进说明前缀`[MCP <server_id>]`。
        catalog: Server的目录快照，提供协议版本与Server自报版本。
        tool: 工具快照。

    Returns:
        工具描述；说明取工具的`description`、`title`或原名（第一个非空者），连续空白折叠为一个
        空格，连同前缀截断到 2048 个Unicode字符。
    """
    summary = " ".join((tool.description or tool.title or tool.raw_name).split())
    return ToolDescriptor(
        name=tool.model_name,
        version=mcp_tool_version(
            catalog.server.protocol_version, catalog.server.reported_version, tool
        ),
        description=f"[MCP {server_id}] {summary}"[:_MAX_DESCRIPTION_CHARS],
        input_schema=tool.input_schema,
        effect_class=EffectClass.IDEMPOTENT_WRITE,
        risk_level=RiskLevel.HIGH,
        requires_idempotency=False,
        requires_approval=True,
        supports_reconciliation=True,
    )


def _policy(server_id: str, tool: McpToolSnapshot) -> McpTrustedToolPolicy:
    """一个MCP工具的执行策略：占用以Server为单位的外部写资源，结果未知时只能人工对账。

    Args:
        server_id: Server标识。
        tool: 工具快照。

    Returns:
        执行策略：幂等写、高风险、恢复方式`external_reconcile`，资源为对该Server的`external`
        写资源，对账交给`_manual_reconcile`。
    """
    return McpTrustedToolPolicy(
        raw_name=tool.raw_name,
        effect_class=EffectClass.IDEMPOTENT_WRITE,
        risk_level=RiskLevel.HIGH,
        recovery_mode="external_reconcile",
        resolve=static_mcp_resource_resolver(
            canonical_action_resource(
                kind="external", access="write", identifier={"mcp_server": server_id}
            )
        ),
        reconcile=_manual_reconcile,
    )


async def _manual_reconcile(
    _connection: McpClientConnection, plan: ActionRoutePlan, _arguments: object
) -> ActionExecutionOutcome:
    """第三方Server没有可核对的效果记录：结果未知时交给人工，不重放调用。

    Args:
        _connection: Server连接（不使用）。
        plan: 待对账的Route计划，提供外部动作标识。
        _arguments: 调用参数（不使用）。

    Returns:
        `manual_intervention`结果，错误码`mcp_effect_unknown`。
    """

    return ActionExecutionOutcome(
        kind="manual_intervention",
        external_action_id=plan.external_action_id,
        error_code="mcp_effect_unknown",
    )
