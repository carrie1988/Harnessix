"""管理MCP客户端目标、连接生命周期、目录快照和有界调用结果，不授予Tool执行权限。

一条连接（`McpClientConnection`）对应一个服务端：建立时捕获完整的Tool目录并入库；每次调用前重新
捕获，与计划所绑定的目录摘要、Tool摘要比较，服务端的定义有变化时拒绝执行旧计划。请求发出之后的
任何失败都以`McpCallAfterSendError`报告，表示服务端可能已经执行，由调用方按副作用未知处理。

来自服务端的内容一律按不可信输入对待：目录有页数、Tool数与定义大小的上限，Schema与结果经
`mcp/schema.py`校验并限界，结果里的秘密值被抹去。某个Tool能否提供给模型、是否需要审批，由
`mcp/actions.py`与Trusted Action路由决定，不在本模块。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, cast

from mcp import Client, StdioServerParameters, stdio_client
from mcp.server import Server
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, InputRequiredResult, Tool
from pydantic import BaseModel, JsonValue, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.execution.contracts import canonical_digest
from harnessix.mcp.contracts import (
    McpCatalogSnapshot,
    McpServerIdentity,
    McpToolCallOutput,
    McpToolSnapshot,
    McpTransportKind,
    mcp_catalog_snapshot_digest,
    mcp_tool_snapshot_digest,
)
from harnessix.mcp.schema import (
    bounded_mcp_output,
    canonical_json_object,
    validate_mcp_input_schema,
    validate_mcp_structured_output,
)
from harnessix.mcp.startup import (
    _close_client_and_target,
    build_preflight_client,
)
from harnessix.mcp.store import SQLiteMcpStore
from harnessix.mcp.target_protocol import McpClientTarget as McpClientTarget
from harnessix.sandbox.container import ContainerCommandBuilder, PreparedContainerLaunch
from harnessix.sandbox.contracts import ContainerExecutionSpec, ContainerSandboxProfile
from harnessix.secrets.guard import SecretLeakGuard

# 一次目录捕获最多读取的`tools/list`分页数：1000 页；读满仍有下一页时按`mcp_catalog_invalid`拒绝。
MAX_MCP_LIST_PAGES = 1000
# 一次目录捕获的Tool总数上限：2048 个，与合同`McpCatalogSnapshot.tools`的上限相同。
MAX_MCP_TOOLS = 2048
# 单个Tool定义的规范JSON（键排序、紧凑分隔符、UTF-8）字节上限：256 KiB（262144 字节）。
MAX_MCP_DEFINITION_BYTES = 256 * 1024
# 目标没有另行配置时的启动时限，单位秒：建立连接与首次目录发现各自最多等 30 秒。
DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS = 30.0
# 目标没有另行配置时的单次调用时限，单位秒：300 秒；调用前的目录刷新也用这个时限。
DEFAULT_MCP_CALL_TIMEOUT_SECONDS = 300.0

# 模型侧工具名里不允许出现的字符（ASCII字母、数字、`_`、`.`、`-`以外的全部字符），
# 生成名称时替换成下划线。
_MODEL_NAME_INVALID = re.compile(r"[^A-Za-z0-9_.-]")
# 跳过的Tool用于显示的名称最多多少个字符；与协议`SkippedMcpTool.tool`的上限相同。
_MAX_SKIPPED_NAME_CHARS = 128


@dataclass(frozen=True, slots=True)
class McpSkippedTool:
    """目录捕获时因定义不合规而跳过的一个Tool（ADR 0127第3版）：不进目录快照，模型看不到也调用不了。

    同一服务端的其他Tool不受影响。由目录捕获产生，经`McpClientConnection.skipped_tools`交给宿主，
    宿主告诉用户哪些Tool用不了、为什么。

    Attributes:
        server_id: 服务端标识。
        name: 用于显示的Tool名称：原名里ASCII字母、数字、`_`、`.`、`-`以外的字符换成`_`，不以
            字母开头时加`x_`，最多`_MAX_SKIPPED_NAME_CHARS`个字符。服务端给的原名不可信，不原样
            显示。
        reason: 稳定的错误码：`mcp_tool_schema_invalid`（输入Schema不合规）或
            `mcp_tool_definition_invalid`（定义过大、Annotation或其他字段不合规）。
    """

    server_id: str
    name: str
    reason: str


@dataclass(frozen=True, slots=True)
class _CatalogCapture:
    """一次目录捕获的结果：目录快照，以及捕获时只对单个Tool做的处理（ADR 0127第3版）。

    Attributes:
        catalog: 已校验的目录快照，不含跳过的Tool。
        skipped: 定义不合规而跳过的Tool，按原名升序。
        unchecked_outputs: 声明了输出Schema、但它不合规而不由Harnessix校验的Tool原名。MCP SDK
            仍按服务端声明的Schema检查结果，调用时据此把SDK的检查失败归为结果不合格式。
    """

    catalog: McpCatalogSnapshot
    skipped: tuple[McpSkippedTool, ...]
    unchecked_outputs: frozenset[str]


@dataclass(frozen=True, slots=True)
class McpContainerStdioTarget:
    """只接受已由强Container计划生成的stdio启动对象。

    由宿主在生成强Container执行计划之后创建，交给`McpClientConnection.connect`；创建时核对各部分
    相互绑定，创建后不可变。服务端进程运行在该Container里，经stdio与本进程通信。

    Attributes:
        server_id: 宿主配置的服务端标识，ASCII字母开头，其后是ASCII字母、数字、`_`、`.`、`-`，
            总长 1 到 256 个字符。
        prepared: Container启动对象（命令行、环境变量、计划指纹），必须由下面三项生成。
        execution: Container执行规格。
        profile: 服务端所在Container的Sandbox Profile；网络模式必须是`none`、`limited`、
            `restricted`或`full`之一。
        builder: 生成并清理该Container的命令构造器。
        startup_timeout_seconds: 建立连接与首次目录发现各自的时限，单位秒，0.1 到 3600。
        call_timeout_seconds: 单次Tool调用与调用前目录刷新的时限，单位秒，0.1 到 3600。
        transport: 传输方式，固定为`container_stdio`。
    """

    server_id: str
    prepared: PreparedContainerLaunch
    execution: ContainerExecutionSpec
    profile: ContainerSandboxProfile
    builder: ContainerCommandBuilder
    startup_timeout_seconds: float = DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS
    call_timeout_seconds: float = DEFAULT_MCP_CALL_TIMEOUT_SECONDS
    transport: McpTransportKind = "container_stdio"

    def __post_init__(self) -> None:
        """核对启动对象、执行规格、Profile与Builder相互绑定，且两个时限在合法范围内。

        绑定指：启动对象记录的执行规格摘要与Profile摘要等于实际对象的摘要，容器名等于Builder
        按执行规格生成的名称，执行规格里的命令引用同一个Profile，启动命令行非空。这项核对防止
        把为另一份计划生成的启动对象与本目标拼在一起，使服务端运行在未经批准的Sandbox里。

        Raises:
            KernelError: 服务端标识不合规时为`mcp_server_id_invalid`；绑定不一致时为
                `mcp_sandbox_binding_invalid`；时限超出范围时为`mcp_startup_timeout_invalid`或
                `mcp_call_timeout_invalid`。
        """
        _validate_server_id(self.server_id)
        if (
            self.prepared.execution_digest != self.execution.digest
            or self.prepared.profile_digest != self.profile.digest
            or self.prepared.container_name != self.builder.container_name(self.execution)
            or self.execution.command.profile_digest != self.profile.digest
            or not self.prepared.argv
            or self.profile.network.policy.mode not in {"none", "limited", "restricted", "full"}
        ):
            raise KernelError("mcp_sandbox_binding_invalid", "MCP Container启动绑定不一致")
        _validate_timeout(self.startup_timeout_seconds, "mcp_startup_timeout_invalid")
        _validate_timeout(self.call_timeout_seconds, "mcp_call_timeout_invalid")

    @property
    def target_sha256(self) -> str:
        """目标摘要：覆盖服务端标识、启动命令行、Container计划指纹、Profile与执行规格的摘要。"""
        return canonical_digest(
            {
                "kind": self.transport,
                "server_id": self.server_id,
                "argv": list(self.prepared.argv),
                "plan": self.prepared.plan_fingerprint,
                "profile": self.profile.digest,
                "execution": self.execution.digest,
            }
        )

    @property
    def sandbox_profile_digest(self) -> str:
        """服务端所在Container的Profile摘要。"""
        return self.profile.digest

    @property
    def sandbox_network(self) -> str:
        """服务端所在Container的网络模式。"""
        return self.profile.network.policy.mode

    def build_client(self, stack: AsyncExitStack) -> Client:
        """以已生成的Container命令行经stdio启动服务端；服务端的stderr被丢弃。

        Args:
            stack: 连接的退出栈；本方法把打开的`os.devnull`登记在上面，随连接关闭。

        Returns:
            尚未进入上下文的MCP Client；进入上下文时才真正启动Container进程。读超时等于
            `call_timeout_seconds`，不使用客户端缓存。
        """
        stderr = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
        parameters = StdioServerParameters(
            command=self.prepared.argv[0],
            args=list(self.prepared.argv[1:]),
            env=self.prepared.materialize_environment(),
        )
        return Client(
            stdio_client(parameters, errlog=stderr),
            mode="auto",
            read_timeout_seconds=self.call_timeout_seconds,
            cache=None,
        )

    async def cleanup(self) -> None:
        """移除本次执行对应的容器。"""
        await asyncio.to_thread(self.builder.cleanup_container, self.execution)

    def redaction_values(self) -> tuple[bytes, ...]:
        """启动对象登记的秘密值。

        Returns:
            需要从调用结果里抹去的秘密值，每项是明文的精确字节；没有登记时为空元组。
        """
        return self.prepared.redaction_values()


@dataclass(frozen=True, slots=True)
class McpInProcessTarget:
    """受信宿主内嵌或测试Target；不加载第三方Python模块。

    Attributes:
        server_id: 宿主配置的服务端标识，格式同`McpContainerStdioTarget.server_id`。
        server: 宿主已经创建好的进程内MCP Server对象。
        implementation_digest: 宿主声明的实现摘要（64 位小写十六进制），实现变化时由宿主换新值，
            使目标摘要随之变化。
        startup_timeout_seconds: 建立连接与首次目录发现各自的时限，单位秒，0.1 到 3600。
        call_timeout_seconds: 单次Tool调用与调用前目录刷新的时限，单位秒，0.1 到 3600。
        transport: 传输方式，固定为`in_process`。
    """

    server_id: str
    server: Server[Any] | MCPServer
    implementation_digest: str
    startup_timeout_seconds: float = DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS
    call_timeout_seconds: float = DEFAULT_MCP_CALL_TIMEOUT_SECONDS
    transport: McpTransportKind = "in_process"

    def __post_init__(self) -> None:
        """校验服务端标识、实现摘要与两个时限。

        Raises:
            KernelError: 服务端标识不合规时为`mcp_server_id_invalid`；实现摘要不是 64 位小写
                十六进制时为`mcp_target_invalid`；时限超出范围时为`mcp_startup_timeout_invalid`
                或`mcp_call_timeout_invalid`。
        """
        _validate_server_id(self.server_id)
        if not re.fullmatch(r"[0-9a-f]{64}", self.implementation_digest):
            raise KernelError("mcp_target_invalid", "MCP内嵌实现摘要无效")
        _validate_timeout(self.startup_timeout_seconds, "mcp_startup_timeout_invalid")
        _validate_timeout(self.call_timeout_seconds, "mcp_call_timeout_invalid")

    @property
    def target_sha256(self) -> str:
        """目标摘要：由服务端标识与宿主声明的实现摘要构成。"""
        return canonical_digest(
            {
                "kind": self.transport,
                "server_id": self.server_id,
                "implementation": self.implementation_digest,
            }
        )

    @property
    def sandbox_profile_digest(self) -> None:
        """进程内目标不在Sandbox里运行，恒为`None`。"""
        return None

    @property
    def sandbox_network(self) -> None:
        """进程内目标不在Sandbox里运行，恒为`None`。"""
        return None

    def build_client(self, _: AsyncExitStack) -> Client:
        """直接连到进程内的Server对象，不启动子进程。

        Args:
            _: 连接的退出栈；本目标没有需要登记的资源。

        Returns:
            尚未进入上下文的MCP Client，读超时等于`call_timeout_seconds`，不使用客户端缓存。
        """
        return Client(
            self.server,
            mode="auto",
            read_timeout_seconds=self.call_timeout_seconds,
            cache=None,
        )

    async def cleanup(self) -> None:
        """没有外部资源需要清理。"""
        return None

    def redaction_values(self) -> tuple[bytes, ...]:
        """没有需要抹去的秘密值。

        Returns:
            恒为空元组。
        """
        return ()


class McpCallAfterSendError(RuntimeError):
    """MCP请求已发送后连接失败的未知效果错误。

    由`McpClientConnection.call`在请求已经发给服务端之后的任何失败时抛出；调用方（`mcp.actions`
    的执行器）把它转成副作用未知的结局，不得自动重试。

    Attributes:
        code: 稳定的错误码：`mcp_tool_timeout`（调用超时）、`mcp_tool_connection_lost`（连接中断）、
            `mcp_result_invalid`、`mcp_result_too_large`、`mcp_result_schema_invalid`（结果不合规），
            `mcp_input_required_unsupported`（服务端要求补充输入），以及结果脱敏失败时的
            `secret_redaction_failed`。
    """

    def __init__(self, code: str) -> None:
        """记下错误码，并把它作为异常消息。

        Args:
            code: 稳定的错误码，取值见类文档的`code`。
        """
        super().__init__(code)
        self.code = code


class McpClientConnection:
    """单服务端Client；调用锁绑定目录刷新、漂移检查和实际调用。

    用`connect`创建，用`aclose`关闭，也可用作异步上下文管理器。连接拥有Client及其服务端进程的
    生命周期；`store`归调用方所有，连接状态的每次迁移都写入其中。同一连接上的调用串行执行。
    """

    def __init__(
        self,
        *,
        target: McpClientTarget,
        store: SQLiteMcpStore,
        stack: AsyncExitStack,
        client: Client,
        capture: _CatalogCapture,
    ) -> None:
        """保存已经建立的连接各部分；只应由`connect`调用。

        Args:
            target: 已连接的目标。
            store: 记录连接状态与目录的存储，归调用方所有。
            stack: 已进入Client上下文的退出栈，关闭连接时由本对象关闭。
            client: 已完成握手的MCP Client。
            capture: 连接建立时的目录捕获；其中的目录已入库。
        """
        self._target = target
        self._store = store
        self._stack = stack
        self._client = client
        self._catalog = capture.catalog
        self._skipped_tools = capture.skipped
        self._unchecked_outputs = capture.unchecked_outputs
        # 调用锁：串行化目录刷新、漂移检查、Tool调用与关闭，使一次调用的核对与执行看到同一目录。
        self._lock = asyncio.Lock()
        # 本对象是否已开始关闭；为真后的调用以`mcp_connection_closed`拒绝。
        self._closed = False

    @classmethod
    async def connect(
        cls,
        target: McpClientTarget,
        store: SQLiteMcpStore,
    ) -> McpClientConnection:
        """启动并连接服务端，捕获完整的Tool目录，返回可用的连接。

        Store里先记为connecting，成功后连同目录记为connected。任何失败都先关闭已启动的Client
        并清理目标，再把连接记为failed。定义不合规的Tool跳过，不让整个服务端失败（ADR 0127第3版）。

        流程：
        1. 在Store里把服务端记为connecting；服务端已在连接或已连接时失败，此时还没有启动任何东西；
        2. 构造Client：强Container目标先在线程里核对Container资源限制；
        3. 在`startup_timeout_seconds`内进入Client上下文（启动进程并完成握手）；
        4. 在`startup_timeout_seconds`内捕获完整目录，代次取Store的下一代；
        5. 把连接记为connected并保存目录。
        第 2 到 5 步的任何失败：关闭Client上下文并清理目标（各最多
        `DEFAULT_MCP_CLOSE_TIMEOUT_SECONDS`秒），把连接记为failed（清理失败时错误码改为`mcp_process_cleanup_failed`），然后按下面
        Raises的规则抛出。

        Args:
            target: 要连接的目标。
            store: 记录连接状态与目录的存储，归调用方所有。

        Returns:
            已连接、持有首份目录的连接；跳过的Tool见`skipped_tools`。

        Raises:
            KernelError: `mcp_connection_state_conflict`（该服务端已有未结束的连接）、
                `mcp_startup_timeout`与`mcp_connection_failed`（可重试）、`mcp_catalog_invalid`
                （分页、数量、重名等整个目录的问题）、`mcp_process_cleanup_failed`（失败之后无法
                确认服务端进程已经清理）。
            asyncio.CancelledError: 启动期间被取消；同样先清理并记为failed。
        """
        store.begin_connect(target.server_id)
        stack = AsyncExitStack()
        try:
            client = await build_preflight_client(target, stack, McpContainerStdioTarget)
            await asyncio.wait_for(
                stack.enter_async_context(client), timeout=target.startup_timeout_seconds
            )
            capture = await asyncio.wait_for(
                _capture_catalog(client, target, store.next_generation(target.server_id)),
                timeout=target.startup_timeout_seconds,
            )
            store.connected(capture.catalog)
        except TimeoutError:
            if await _record_failed_start(stack, target, store, "mcp_startup_timeout"):
                raise _build_cleanup_failure_error() from None
            raise KernelError(
                "mcp_startup_timeout", "MCP服务端启动或目录发现超时", retryable=True
            ) from None
        except asyncio.CancelledError:
            # 取消必须原样传播；清理失败只记在Store里（`mcp_process_cleanup_failed`）。
            await _record_failed_start(stack, target, store, "mcp_startup_cancelled")
            raise
        except KernelError as error:
            if await _record_failed_start(stack, target, store, error.code):
                raise _build_cleanup_failure_error() from None
            raise
        except Exception:
            if await _record_failed_start(stack, target, store, "mcp_connection_failed"):
                raise _build_cleanup_failure_error() from None
            raise KernelError(
                "mcp_connection_failed", "MCP服务端连接失败", retryable=True
            ) from None
        return cls(target=target, store=store, stack=stack, client=client, capture=capture)

    @property
    def server_id(self) -> str:
        """本连接的服务端标识。"""
        return self._target.server_id

    @property
    def catalog(self) -> McpCatalogSnapshot:
        """连接当前持有的目录快照（深拷贝）；调用前的刷新发现变化时它会换成新的目录。"""
        return self._catalog.model_copy(deep=True)

    @property
    def skipped_tools(self) -> tuple[McpSkippedTool, ...]:
        """连接建立时因定义不合规而跳过的Tool，按原名升序；没有时为空元组。"""
        return self._skipped_tools

    def tool(self, raw_name: str) -> McpToolSnapshot:
        """按服务端原名返回当前目录里的Tool快照（深拷贝）；不存在时按`mcp_tool_not_found`失败。

        Args:
            raw_name: Tool在服务端的原名（区分大小写）。

        Returns:
            连接当前目录中该Tool的快照副本。

        Raises:
            KernelError: 当前目录里没有该原名时为`mcp_tool_not_found`。
        """
        try:
            return next(
                tool.model_copy(deep=True)
                for tool in self._catalog.tools
                if tool.raw_name == raw_name
            )
        except StopIteration:
            raise KernelError("mcp_tool_not_found", "MCP Tool不在捕获目录中") from None

    def verify_execution_sandbox(self, *, level: str, profile_digest: str, network: str) -> None:
        """核对执行计划声明的Sandbox正是服务端所在的那个；不在Sandbox里运行的目标不检查。

        防止计划按某个Sandbox审批，实际却调用运行在另一个Sandbox（或更宽网络）里的服务端。

        Args:
            level: 计划声明的Sandbox级别；目标在Sandbox里运行时必须是`container_strong`。
            profile_digest: 计划声明的Profile摘要，必须等于目标的Profile摘要。
            network: 计划声明的网络模式，必须等于目标的网络模式。

        Raises:
            KernelError: `mcp_sandbox_binding_changed`。
        """
        expected_profile = self._target.sandbox_profile_digest
        if expected_profile is None:
            return
        if (
            level != "container_strong"
            or profile_digest != expected_profile
            or network != self._target.sandbox_network
        ):
            raise KernelError("mcp_sandbox_binding_changed", "MCP Action与服务端Sandbox绑定不一致")

    async def call(
        self,
        *,
        expected_catalog_sha256: str,
        expected_tool_sha256: str,
        raw_name: str,
        arguments: dict[str, JsonValue],
    ) -> McpToolCallOutput:
        """在调用锁内刷新目录、核对绑定，然后调用Tool，返回限界并脱敏后的结果。

        Args:
            expected_catalog_sha256: 计划所绑定的目录摘要。
            expected_tool_sha256: 计划所绑定的Tool摘要。
            raw_name: Tool在服务端的原名。
            arguments: 已按捕获的输入Schema校验过的参数。

        流程（全程持有调用锁）：
        1. 要求本对象未关闭且Store状态为connected；
        2. 比对计划绑定与连接持有的目录，再向服务端重新捕获目录并比对（见`_verify_fresh_catalog`）；
        3. 在`call_timeout_seconds`内调用Tool；
        4. 核对回应是普通Tool结果，声明了输出Schema的成功结果还要符合Schema；
        5. 把结果限界、抹去目标登记的秘密值，转成输出合同。
        第 1、2 步失败抛`KernelError`（请求未发出）；第 3 到 5 步失败抛`McpCallAfterSendError`
        （请求已发出）。连接中断类失败另把Store里的连接记为failed。被取消时原样传播取消。

        Returns:
            限界并脱敏后的调用结果；服务端报告的Tool错误（`is_error`为真）也作为正常结果返回。

        Raises:
            KernelError: 请求尚未发出，服务端没有执行。错误码包括`mcp_connection_closed`、
                `mcp_connection_unavailable`、`mcp_tool_contract_changed`（绑定与连接持有的目录
                不符）、`mcp_tool_schema_changed`（服务端的目录已经变化）、`mcp_catalog_timeout`、
                `mcp_connection_failed`、`mcp_tool_not_found`。
            McpCallAfterSendError: 请求已经发出，服务端可能已经执行。`code`包括
                `mcp_tool_timeout`、`mcp_tool_connection_lost`、`mcp_result_invalid`、
                `mcp_result_too_large`、`mcp_result_schema_invalid`、
                `mcp_input_required_unsupported`。
        """
        async with self._lock:
            self._ensure_open()
            await self._verify_fresh_catalog(
                expected_catalog_sha256=expected_catalog_sha256,
                expected_tool_sha256=expected_tool_sha256,
                raw_name=raw_name,
            )
            output_schema = self.tool(raw_name).output_schema
            # SDK按服务端声明的输出Schema检查结果，Harnessix没有采用的也一样（ADR 0127第3版）。
            declares_output = output_schema is not None or raw_name in self._unchecked_outputs
            # 从这里起请求已发给服务端，任何失败都可能发生在服务端执行之后。
            try:
                result = await asyncio.wait_for(
                    self._client.session.call_tool(
                        raw_name,
                        cast(dict[str, Any], arguments),
                        read_timeout_seconds=self._target.call_timeout_seconds,
                        allow_input_required=True,
                    ),
                    timeout=self._target.call_timeout_seconds,
                )
                checked = _require_tool_result(result, output_schema)
                return _normalize_call_result(checked, self._target.redaction_values())
            except asyncio.CancelledError:
                raise
            except McpCallAfterSendError:
                raise
            except KernelError as error:
                raise McpCallAfterSendError(error.code) from None
            except TimeoutError:
                raise McpCallAfterSendError("mcp_tool_timeout") from None
            except RuntimeError:
                if declares_output:
                    raise McpCallAfterSendError("mcp_result_schema_invalid") from None
                self._mark_failed("mcp_connection_failed")
                raise McpCallAfterSendError("mcp_tool_connection_lost") from None
            except Exception:
                self._mark_failed("mcp_connection_failed")
                raise McpCallAfterSendError("mcp_tool_connection_lost") from None

    async def _verify_fresh_catalog(
        self,
        *,
        expected_catalog_sha256: str,
        expected_tool_sha256: str,
        raw_name: str,
    ) -> None:
        """先比对计划绑定与连接持有的目录，再向服务端重新捕获目录并比对。

        服务端的目录或该Tool有变化时，把新目录入库并换成连接的当前目录，连接转为schema_changed，
        本次调用按`mcp_tool_schema_changed`拒绝。刷新本身失败时把连接记为failed。

        步骤：
        1. 计划绑定的目录摘要或Tool摘要与连接持有的目录不同：`mcp_tool_contract_changed`，
           不访问服务端。
        2. 重新捕获目录（`_refresh_catalog`），失败的去向见该方法。
        3. 新目录的摘要变化、Tool被移除或Tool摘要变化（`_describe_binding_change`）：把新目录
           记为schema_changed并换成当前目录，然后抛出`mcp_tool_schema_changed`。

        Args:
            expected_catalog_sha256: 计划所绑定的目录摘要。
            expected_tool_sha256: 计划所绑定的Tool摘要。
            raw_name: Tool在服务端的原名。

        Raises:
            KernelError: `mcp_tool_contract_changed`、`mcp_tool_not_found`（第 1 步）；
                `_refresh_catalog`的错误码（第 2 步）；`mcp_tool_schema_changed`（第 3 步）。
        """
        if (
            self._catalog.catalog_sha256 != expected_catalog_sha256
            or self.tool(raw_name).tool_sha256 != expected_tool_sha256
        ):
            raise KernelError("mcp_tool_contract_changed", "MCP Tool调用绑定与连接快照不一致")
        current = await self._refresh_catalog()
        change = _describe_binding_change(
            current,
            expected_catalog_sha256=expected_catalog_sha256,
            expected_tool_sha256=expected_tool_sha256,
            raw_name=raw_name,
        )
        if change is not None:
            self._store.schema_changed(current)
            self._catalog = current
            raise KernelError("mcp_tool_schema_changed", change)

    async def _refresh_catalog(self) -> McpCatalogSnapshot:
        """在`call_timeout_seconds`秒内向服务端重新捕获目录；失败时把连接记为failed。

        Returns:
            新捕获的目录快照，代次是Store的下一代；本方法不入库，是否入库由调用方决定。

        Raises:
            KernelError: `mcp_catalog_timeout`（超时，可重试）；捕获时的`KernelError`原样抛出；
                其他异常转成`mcp_connection_failed`（可重试）。
            asyncio.CancelledError: 被取消；连接状态不变。
        """
        try:
            # 刷新只用目录做比较：跳过的Tool变得合规、输出Schema有变化，都会改变目录摘要。
            capture = await asyncio.wait_for(
                _capture_catalog(
                    self._client,
                    self._target,
                    self._store.next_generation(self.server_id),
                ),
                timeout=self._target.call_timeout_seconds,
            )
            return capture.catalog
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            self._mark_failed("mcp_catalog_timeout")
            raise KernelError(
                "mcp_catalog_timeout", "MCP调用前目录刷新超时", retryable=True
            ) from None
        except KernelError as error:
            self._mark_failed(error.code)
            raise
        except Exception:
            self._mark_failed("mcp_connection_failed")
            raise KernelError(
                "mcp_connection_failed", "MCP调用前连接失败", retryable=True
            ) from None

    def _mark_failed(self, error_code: str) -> None:
        """连接仍处于活动状态时把它记为failed；已经是failed或closed时不再记录。

        Args:
            error_code: 记入Store的错误码。
        """
        current = self._store.load(self.server_id)
        if current.state in {"connecting", "connected", "schema_changed"}:
            self._store.failed(self.server_id, error_code)

    def _ensure_open(self) -> None:
        """要求本对象没有关闭，且Store里的状态是connected。

        Raises:
            KernelError: 本对象已关闭时为`mcp_connection_closed`；Store状态不是connected（例如
                已因漂移转为schema_changed或已失败）时为`mcp_connection_unavailable`。
        """
        if self._closed:
            raise KernelError("mcp_connection_closed", "MCP连接已经关闭")
        current = self._store.load(self.server_id)
        if current.state != "connected":
            raise KernelError("mcp_connection_unavailable", "MCP连接不可执行")

    async def aclose(self) -> None:
        """关闭Client并清理目标，把连接记为closed；可重复调用，会等待进行中的调用结束。

        Raises:
            KernelError: `mcp_process_cleanup_failed`——关闭或清理失败、超时，连接记为failed。
        """
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            await _close_connection(self._stack, self._target, self._store)

    async def __aenter__(self) -> McpClientConnection:
        """进入异步上下文，返回本连接。"""
        return self

    async def __aexit__(self, *_: object) -> None:
        """退出异步上下文时调用`aclose`，不吞掉异常。"""
        await self.aclose()


async def _close_connection(
    stack: AsyncExitStack, target: McpClientTarget, store: SQLiteMcpStore
) -> None:
    """关闭Client上下文、清理目标（`_close_client_and_target`，各有时限），再按结果记录连接状态。

    任一步失败或超时：把连接记为failed（`mcp_process_cleanup_failed`）并抛错；否则Store状态是
    connected、schema_changed或failed时记为closed，其他状态不记录。

    Args:
        stack: 连接的Client上下文退出栈。
        target: 连接的目标。
        store: 记录连接状态的存储。

    Raises:
        KernelError: `mcp_process_cleanup_failed`。
    """
    cleanup_error = await _close_client_and_target(stack, target)
    current = store.load(target.server_id)
    if cleanup_error:
        store.failed(target.server_id, "mcp_process_cleanup_failed")
        raise KernelError("mcp_process_cleanup_failed", "MCP服务端进程无法证明已清理")
    if current.state in {"connected", "schema_changed", "failed"}:
        store.closed(target.server_id)


async def _capture_catalog(
    client: Client,
    target: McpClientTarget,
    generation: int,
) -> _CatalogCapture:
    """向服务端分页列出全部Tool（不用缓存），冻结成一份目录快照。

    页数或Tool数超限、重复的Cursor、重名的Tool是整个目录的问题，按`mcp_catalog_invalid`拒绝；
    单个Tool定义不合规时只跳过它（见`_tool_snapshots`，ADR 0127第3版）。

    目录摘要的计算方式：先用占位摘要构造快照，按快照内容算出`catalog_sha256`，再用真实摘要
    重新构造并校验。每个Tool快照的`tool_sha256`用同样的方式计算（见`_tool_snapshot`）。

    Args:
        client: 已完成握手的MCP Client。
        target: 连接的目标，提供服务端标识与目标摘要。
        generation: 新目录的代次，由调用方从Store取得。

    Returns:
        目录捕获：Tool按原名升序、已校验的目录快照（本函数不入库），跳过的Tool，以及输出Schema
        不由Harnessix校验的Tool。跳过的Tool不进快照，也不进目录摘要。

    Raises:
        KernelError: `mcp_catalog_invalid`（分页、数量、重名、模型名无法唯一）。
    """
    tools = await _list_all_tools(client)
    raw_names = [tool.name for tool in tools]
    if len(set(raw_names)) != len(raw_names):
        raise KernelError("mcp_catalog_invalid", "MCP目录包含重复Tool名称")
    model_names = _model_tool_names(target.server_id, raw_names)
    snapshots, skipped = _tool_snapshots(target.server_id, tools, model_names)
    # 声明了输出Schema的Tool；其中快照里没有输出Schema的，就是Schema不合规、不由Harnessix校验的。
    declared = {tool.name for tool in tools if tool.output_schema is not None}
    unchecked = frozenset(
        item.raw_name
        for item in snapshots
        if item.output_schema is None and item.raw_name in declared
    )
    identity = _server_identity(client, target)
    candidate = McpCatalogSnapshot.model_construct(
        _fields_set=None,
        server=identity,
        generation=generation,
        captured_at=utc_now(),
        tools=snapshots,
        catalog_sha256="0" * 64,
    )
    catalog = McpCatalogSnapshot(
        **candidate.model_dump(exclude={"catalog_sha256"}),
        catalog_sha256=mcp_catalog_snapshot_digest(candidate),
    )
    return _CatalogCapture(catalog=catalog, skipped=skipped, unchecked_outputs=unchecked)


async def _list_all_tools(client: Client) -> list[Tool]:
    """分页列出服务端的全部Tool，不使用客户端缓存。

    最多读取`MAX_MCP_LIST_PAGES`页：每页的Tool追加到结果，累计超过`MAX_MCP_TOOLS`个即失败；
    某一页没有`next_cursor`表示已经读完；`next_cursor`与之前任何一页的相同时，服务端的分页在
    循环，立即失败；读满`MAX_MCP_LIST_PAGES`页仍有下一页时也失败。

    Args:
        client: 已完成握手的MCP Client。

    Returns:
        各页Tool按服务端返回顺序拼接的列表，最多`MAX_MCP_TOOLS`个。

    Raises:
        KernelError: `mcp_catalog_invalid`。
    """
    tools: list[Tool] = []
    cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(MAX_MCP_LIST_PAGES):
        page = await client.list_tools(cursor=cursor, cache_mode="bypass")
        tools.extend(page.tools)
        if len(tools) > MAX_MCP_TOOLS:
            raise KernelError("mcp_catalog_invalid", "MCP Tool数量超过上限")
        if page.next_cursor is None:
            return tools
        if page.next_cursor in cursors:
            raise KernelError("mcp_catalog_invalid", "MCP目录返回重复Cursor")
        cursors.add(page.next_cursor)
        cursor = page.next_cursor
    raise KernelError("mcp_catalog_invalid", "MCP目录分页超过上限")


def _server_identity(client: Client, target: McpClientTarget) -> McpServerIdentity:
    """记录服务端的身份：配置的目标、协商的协议版本、服务端自报的名称与版本、能力的摘要。

    Args:
        client: 已完成握手的MCP Client。
        target: 连接的目标。

    Returns:
        服务端身份；服务端没有报告名称与版本时这两项为`None`。

    Raises:
        KernelError: 能力对象超过`bounded_mcp_output`的上限时由它抛出。
    """
    capabilities = _model_json(client.server_capabilities)
    capabilities_digest = canonical_digest(capabilities)
    info = client.server_info
    return McpServerIdentity(
        server_id=target.server_id,
        transport=target.transport,
        target_sha256=target.target_sha256,
        protocol_version=client.protocol_version,
        reported_name=None if info is None else info.name,
        reported_version=None if info is None else info.version,
        capabilities_sha256=capabilities_digest,
    )


def _tool_snapshots(
    server_id: str, tools: list[Tool], model_names: dict[str, str]
) -> tuple[tuple[McpToolSnapshot, ...], tuple[McpSkippedTool, ...]]:
    """逐个冻结Tool定义；定义不合规的Tool跳过并记下原因，不连累同一服务端的其他Tool。

    Args:
        server_id: 服务端标识，写进跳过记录。
        tools: 服务端返回的全部Tool定义，原名互不相同。
        model_names: `_model_tool_names`为每个原名生成的模型侧名称。

    Returns:
        (按原名升序的Tool快照, 按原名升序的跳过记录)。输入Schema不合规的原因是
        `mcp_tool_schema_invalid`，其余定义问题是`mcp_tool_definition_invalid`。
    """
    snapshots: list[McpToolSnapshot] = []
    skipped: list[McpSkippedTool] = []
    for tool in sorted(tools, key=lambda item: item.name):
        try:
            snapshots.append(_tool_snapshot(tool, model_name=model_names[tool.name]))
        except KernelError as error:
            reason = (
                error.code
                if error.code == "mcp_tool_schema_invalid"
                else "mcp_tool_definition_invalid"
            )
            name = _sanitize_name(tool.name)[:_MAX_SKIPPED_NAME_CHARS]
            skipped.append(McpSkippedTool(server_id=server_id, name=name, reason=reason))
    return tuple(snapshots), tuple(skipped)


def _tool_snapshot(tool: Tool, *, model_name: str) -> McpToolSnapshot:
    """校验服务端给出的一个Tool定义并冻结成快照。

    定义的规范JSON不得超过字节上限；输入Schema与Annotation都必须合规。输出Schema不合规时
    不拒绝这个Tool，只是不校验它的结构化输出（ADR 0127第3版，见`_checked_output_schema`）。

    Args:
        tool: 服务端返回的一个Tool定义。
        model_name: `_model_tool_names`为它生成的模型侧名称。

    Returns:
        已计算`definition_sha256`与`tool_sha256`并通过合同校验的Tool快照。

    Raises:
        KernelError: 定义超过字节上限、Annotation不合规或快照不满足合同时为`mcp_catalog_invalid`；
            输入Schema不合规时为`validate_mcp_input_schema`的错误码。
    """
    definition_bytes = _tool_definition_bytes(tool)
    schema = validate_mcp_input_schema(tool.input_schema)
    output_schema = _checked_output_schema(tool.output_schema)
    annotations = _tool_annotations(tool)
    candidate = McpToolSnapshot.model_construct(
        _fields_set=None,
        raw_name=tool.name,
        model_name=model_name,
        title=tool.title,
        description=tool.description,
        input_schema=schema,
        output_schema=output_schema,
        annotations=annotations,
        definition_sha256=hashlib.sha256(definition_bytes).hexdigest(),
        tool_sha256="0" * 64,
    )
    try:
        return McpToolSnapshot(
            **candidate.model_dump(exclude={"tool_sha256"}),
            tool_sha256=mcp_tool_snapshot_digest(candidate),
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("mcp_catalog_invalid", "MCP Tool定义不符合目录合同") from None


def _checked_output_schema(value: dict[str, Any] | None) -> dict[str, JsonValue] | None:
    """按输入Schema的规则校验并规范化输出Schema；不合规时当作没有声明。

    输出Schema只用来校验成功结果的结构化输出，不影响调用本身。常见的不合规是根类型写成
    “object或null”；这时拒绝整个Tool会让用户无故少一个可用的Tool，所以只放弃这项校验
    （ADR 0127第3版）。结果仍经限界与秘密值抹除。

    Args:
        value: 服务端声明的输出Schema；没有声明时为`None`。

    Returns:
        规范化后的输出Schema；没有声明或不合规时为`None`。
    """
    if value is None:
        return None
    try:
        return validate_mcp_input_schema(value)
    except KernelError:
        return None


def _tool_definition_bytes(tool: Tool) -> bytes:
    """Tool定义的规范JSON字节（键排序、紧凑分隔符），供计算定义摘要。

    Args:
        tool: 服务端返回的Tool定义；按别名导出，省略值为`None`的字段。

    Returns:
        UTF-8编码的规范JSON字节，不超过`MAX_MCP_DEFINITION_BYTES`。

    Raises:
        KernelError: `mcp_catalog_invalid`，超过`MAX_MCP_DEFINITION_BYTES`字节。
    """
    raw = cast(
        dict[str, object],
        tool.model_dump(mode="json", by_alias=True, exclude_none=True, warnings="error"),
    )
    definition_bytes = json.dumps(
        raw,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(definition_bytes) > MAX_MCP_DEFINITION_BYTES:
        raise KernelError("mcp_catalog_invalid", "MCP Tool定义超过字节上限")
    return definition_bytes


def _tool_annotations(tool: Tool) -> dict[str, JsonValue]:
    """Tool的Annotation规范化后的JSON对象；没有Annotation时为空对象。

    Annotation是服务端自报的提示（如只读、破坏性），只进入快照与摘要，不作为宿主的风险判断依据。

    Args:
        tool: 服务端返回的Tool定义。

    Returns:
        规范化后的Annotation对象；没有Annotation时为空字典。

    Raises:
        KernelError: `mcp_catalog_invalid`，Annotation不是规范JSON。
    """
    if tool.annotations is None:
        return {}
    return canonical_json_object(
        tool.annotations.model_dump(
            mode="json", by_alias=True, exclude_none=True, warnings="error"
        ),
        error_code="mcp_catalog_invalid",
    )


def _model_tool_names(server_id: str, raw_names: list[str]) -> dict[str, str]:
    """为每个Tool生成模型侧唯一的名称，形如`mcp__<server>__<tool>`。

    清洗后的名称超过256个字符，或与别的Tool相同时，截断并附上原名摘要的前12位。结果只取决于
    服务端标识与这组原名，同一份目录每次得到相同的名称。

    带摘要的名称是候选名的前 241 个字符加`__`再加 12 位十六进制，共不超过 255 个字符，满足合同
    `model_name`最长 256 个字符的限制。

    Args:
        server_id: 服务端标识。
        raw_names: 目录中全部Tool的原名，调用方已保证互不相同。

    Returns:
        原名到模型侧名称的映射，值互不相同。

    Raises:
        KernelError: 加上摘要后仍有重名时为`mcp_catalog_invalid`。
    """
    server = _sanitize_name(server_id)
    candidates = {name: f"mcp__{server}__{_sanitize_name(name)}" for name in raw_names}
    # 每个清洗后候选名出现的次数；大于 1 表示多个原名清洗后撞名，需要加摘要区分。
    counts: dict[str, int] = {}
    for value in candidates.values():
        counts[value] = counts.get(value, 0) + 1
    result: dict[str, str] = {}
    for raw_name in sorted(raw_names):
        candidate = candidates[raw_name]
        if len(candidate) <= 256 and counts[candidate] == 1:
            result[raw_name] = candidate
            continue
        suffix = hashlib.sha256(raw_name.encode("utf-8")).hexdigest()[:12]
        result[raw_name] = candidate[:241] + "__" + suffix
    if len(set(result.values())) != len(result):
        raise KernelError("mcp_catalog_invalid", "MCP Tool模型名称无法唯一化")
    return result


def _sanitize_name(value: str) -> str:
    """把名称里不允许的字符换成下划线；结果不以字母开头时加上`x_`前缀。

    Args:
        value: 服务端标识或Tool原名。

    Returns:
        只含ASCII字母、数字、`_`、`.`、`-`且以字母开头的名称；空串返回`x_`。
    """
    normalized = _MODEL_NAME_INVALID.sub("_", value)
    if not normalized or not normalized[0].isalpha():
        normalized = "x_" + normalized
    return normalized


def _normalize_call_result(
    result: CallToolResult, redaction_values: tuple[bytes, ...]
) -> McpToolCallOutput:
    """把SDK的调用结果限界、抹去秘密值，再转成输出合同。

    结构或大小不合规时按`mcp_result_invalid`或`mcp_result_too_large`失败。

    Args:
        result: SDK返回的Tool调用结果。
        redaction_values: 需要抹去的秘密值，每项是明文的精确字节；为空元组时不做替换。

    Returns:
        `content`、`structured_content`、`is_error`三项组成的输出合同；字符串里出现的秘密值已
        替换为`[REDACTED]`。

    Raises:
        KernelError: `mcp_result_invalid`、`mcp_result_too_large`（来自`bounded_mcp_output`）；
            秘密值出现在键里或替换后仍命中时为`secret_redaction_failed`。
    """
    raw_content = cast(
        list[object],
        [
            item.model_dump(mode="json", by_alias=True, exclude_none=True, warnings="error")
            for item in result.content
        ],
    )
    payload = {
        "content": raw_content,
        "structured_content": result.structured_content,
        "is_error": result.is_error,
    }
    checked = bounded_mcp_output(payload)
    if not isinstance(checked, dict):
        raise KernelError("mcp_result_invalid", "MCP Tool结果结构无效")
    redacted = SecretLeakGuard(redaction_values).redact_json(checked)
    try:
        return McpToolCallOutput.model_validate_json(
            json.dumps(redacted, ensure_ascii=False, allow_nan=False)
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("mcp_result_invalid", "MCP Tool结果不符合输出合同") from None


def _model_json(value: BaseModel | None) -> JsonValue:
    """把SDK的模型对象（如服务端能力）转成有界JSON，用于计算摘要。

    Args:
        value: SDK模型对象；为`None`时表示服务端没有报告。

    Returns:
        按别名导出、省略`None`字段并经`bounded_mcp_output`限界的JSON；`value`为`None`时是空对象。

    Raises:
        KernelError: 超过`bounded_mcp_output`的上限时由它抛出。
    """
    if value is None:
        return {}
    return bounded_mcp_output(
        value.model_dump(mode="json", by_alias=True, exclude_none=True, warnings="error")
    )


def _validate_server_id(value: str) -> None:
    """校验服务端标识：ASCII字母开头，其后是ASCII字母、数字、`_`、`.`、`-`，总长 1 到 256 个字符。

    Args:
        value: 宿主配置的服务端标识。

    Raises:
        KernelError: 不满足格式时为`mcp_server_id_invalid`。
    """
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,255}", value):
        raise KernelError("mcp_server_id_invalid", "MCP服务端身份无效")


def _validate_timeout(value: float, code: str) -> None:
    """校验时限：类型必须恰好是`int`或`float`（布尔值不接受），取值在 0.1 到 3600 秒之间（含两端）。

    Args:
        value: 时限，单位秒。
        code: 不合规时使用的错误码。

    Raises:
        KernelError: 不合规时以`code`为错误码抛出。
    """
    if type(value) not in {int, float} or not 0.1 <= value <= 3600:
        raise KernelError(code, "MCP超时必须位于0.1至3600秒")


async def _record_failed_start(
    stack: AsyncExitStack, target: McpClientTarget, store: SQLiteMcpStore, failure_code: str
) -> bool:
    """启动失败后关闭已启动的Client、清理目标，并在Store里把连接记为failed。

    清理的任何一步失败或超时，Store记下的错误码是`mcp_process_cleanup_failed`，否则是
    `failure_code`。

    Args:
        stack: 启动时使用的退出栈，可能已进入Client上下文。
        target: 启动失败的目标。
        store: 记录连接状态的存储；连接此时处于connecting。
        failure_code: 清理成功时记入的错误码，如`mcp_startup_timeout`、`mcp_startup_cancelled`。

    Returns:
        清理是否失败；为True时调用方改为抛出`_build_cleanup_failure_error`的错误。
    """
    cleanup_failed = await _close_client_and_target(stack, target)
    store.failed(
        target.server_id,
        "mcp_process_cleanup_failed" if cleanup_failed else failure_code,
    )
    return cleanup_failed


def _build_cleanup_failure_error() -> KernelError:
    """构造`mcp_process_cleanup_failed`错误：启动失败之后无法确认服务端进程已经清理；不可重试。

    Returns:
        新的`KernelError`，`retryable`为假。
    """
    return KernelError("mcp_process_cleanup_failed", "MCP服务端进程无法证明已清理")


def _require_tool_result(
    result: object, output_schema: dict[str, JsonValue] | None
) -> CallToolResult:
    """确认服务端的回应是一个普通的Tool结果；声明了输出Schema时，成功结果还要符合它。

    Args:
        result: SDK `call_tool`的回应。
        output_schema: 目录中该Tool的输出Schema；为`None`时不校验结构化输出。

    Returns:
        类型已确认为`CallToolResult`的回应。

    Raises:
        McpCallAfterSendError: `mcp_input_required_unsupported`（服务端要求补充输入）、
            `mcp_result_invalid`（回应不是Tool结果）。
        KernelError: 结构化输出不符合输出Schema（见`validate_mcp_structured_output`）。
    """
    if isinstance(result, InputRequiredResult):
        raise McpCallAfterSendError("mcp_input_required_unsupported")
    if not isinstance(result, CallToolResult):
        raise McpCallAfterSendError("mcp_result_invalid")
    if not result.is_error and output_schema is not None:
        validate_mcp_structured_output(output_schema, result.structured_content)
    return result


def _describe_binding_change(
    current: McpCatalogSnapshot,
    *,
    expected_catalog_sha256: str,
    expected_tool_sha256: str,
    raw_name: str,
) -> str | None:
    """比较刷新后的目录与计划的绑定，返回说明变化的消息；没有变化时返回None。

    依次检查：目录摘要变化、Tool已经从目录移除、Tool摘要变化。

    Args:
        current: 刚从服务端重新捕获的目录。
        expected_catalog_sha256: 计划所绑定的目录摘要。
        expected_tool_sha256: 计划所绑定的Tool摘要。
        raw_name: Tool在服务端的原名。

    Returns:
        第一项不满足的检查对应的中文消息（作为`mcp_tool_schema_changed`的错误消息）；三项都满足
        时返回`None`。
    """
    if current.catalog_sha256 != expected_catalog_sha256:
        return "MCP目录已变化，旧计划未执行"
    current_tool = next((tool for tool in current.tools if tool.raw_name == raw_name), None)
    if current_tool is None:
        return "MCP Tool已移除，旧计划未执行"
    if current_tool.tool_sha256 != expected_tool_sha256:
        return "MCP Tool Schema已变化，旧计划未执行"
    return None
