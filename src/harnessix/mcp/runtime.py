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
    DEFAULT_MCP_CLOSE_TIMEOUT_SECONDS,
    _close_failed_start,
    build_preflight_client,
)
from harnessix.mcp.store import SQLiteMcpStore
from harnessix.mcp.target_protocol import McpClientTarget as McpClientTarget
from harnessix.sandbox.container import ContainerCommandBuilder, PreparedContainerLaunch
from harnessix.sandbox.contracts import ContainerExecutionSpec, ContainerSandboxProfile
from harnessix.secrets.guard import SecretLeakGuard

# 一次目录捕获的上限：分页数、Tool总数、单个Tool定义的规范JSON字节数。
MAX_MCP_LIST_PAGES = 1000
MAX_MCP_TOOLS = 2048
MAX_MCP_DEFINITION_BYTES = 256 * 1024
# 目标没有另行配置时的启动时限与单次调用时限（秒）。
DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS = 30.0
DEFAULT_MCP_CALL_TIMEOUT_SECONDS = 300.0

# 模型侧工具名里不允许出现的字符，生成名称时替换成下划线。
_MODEL_NAME_INVALID = re.compile(r"[^A-Za-z0-9_.-]")


@dataclass(frozen=True, slots=True)
class McpContainerStdioTarget:
    """只接受已由强Container计划生成的stdio启动对象。"""

    server_id: str
    prepared: PreparedContainerLaunch
    execution: ContainerExecutionSpec
    profile: ContainerSandboxProfile
    builder: ContainerCommandBuilder
    startup_timeout_seconds: float = DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS
    call_timeout_seconds: float = DEFAULT_MCP_CALL_TIMEOUT_SECONDS
    transport: McpTransportKind = "container_stdio"

    def __post_init__(self) -> None:
        """核对启动对象、执行规格、Profile与Builder相互绑定，且两个时限在合法范围内。"""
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
        """以已生成的Container命令行经stdio启动服务端；服务端的stderr被丢弃。"""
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
        """启动对象登记的秘密值。"""
        return self.prepared.redaction_values()


@dataclass(frozen=True, slots=True)
class McpInProcessTarget:
    """受信宿主内嵌或测试Target；不加载第三方Python模块。"""

    server_id: str
    server: Server[Any] | MCPServer
    implementation_digest: str
    startup_timeout_seconds: float = DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS
    call_timeout_seconds: float = DEFAULT_MCP_CALL_TIMEOUT_SECONDS
    transport: McpTransportKind = "in_process"

    def __post_init__(self) -> None:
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
        """直接连到进程内的Server对象，不启动子进程。"""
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
        """没有需要抹去的秘密值。"""
        return ()


class McpCallAfterSendError(RuntimeError):
    """MCP请求已发送后连接失败的未知效果错误。

    Attributes:
        code: 稳定的错误码，说明失败的种类（超时、连接中断、结果不合规等）。
    """

    def __init__(self, code: str) -> None:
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
        catalog: McpCatalogSnapshot,
    ) -> None:
        self._target = target
        self._store = store
        self._stack = stack
        self._client = client
        self._catalog = catalog
        self._lock = asyncio.Lock()
        self._closed = False

    @classmethod
    async def connect(
        cls,
        target: McpClientTarget,
        store: SQLiteMcpStore,
    ) -> McpClientConnection:
        """启动并连接服务端，捕获完整的Tool目录，返回可用的连接。

        Store里先记为connecting，成功后连同目录记为connected。任何失败都先关闭已启动的Client
        并清理目标，再把连接记为failed。

        Raises:
            KernelError: `mcp_connection_state_conflict`（该服务端已有未结束的连接）、
                `mcp_startup_timeout`与`mcp_connection_failed`（可重试）、`mcp_catalog_invalid`、
                `mcp_tool_schema_invalid`、`mcp_process_cleanup_failed`（失败之后无法确认服务端
                进程已经清理）。
            asyncio.CancelledError: 启动期间被取消；同样先清理并记为failed。
        """
        store.begin_connect(target.server_id)
        stack = AsyncExitStack()
        try:
            client = await build_preflight_client(target, stack, McpContainerStdioTarget)
            await asyncio.wait_for(
                stack.enter_async_context(client), timeout=target.startup_timeout_seconds
            )
            catalog = await asyncio.wait_for(
                _capture_catalog(client, target, store.next_generation(target.server_id)),
                timeout=target.startup_timeout_seconds,
            )
            store.connected(catalog)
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
        return cls(target=target, store=store, stack=stack, client=client, catalog=catalog)

    @property
    def server_id(self) -> str:
        """本连接的服务端标识。"""
        return self._target.server_id

    @property
    def catalog(self) -> McpCatalogSnapshot:
        """连接当前持有的目录快照（深拷贝）；调用前的刷新发现变化时它会换成新的目录。"""
        return self._catalog.model_copy(deep=True)

    def tool(self, raw_name: str) -> McpToolSnapshot:
        """按服务端原名返回当前目录里的Tool快照（深拷贝）；不存在时按`mcp_tool_not_found`失败。"""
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
                if output_schema is not None:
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

        Raises:
            KernelError: `mcp_catalog_timeout`（超时，可重试）；捕获时的`KernelError`原样抛出；
                其他异常转成`mcp_connection_failed`（可重试）。
            asyncio.CancelledError: 被取消；连接状态不变。
        """
        try:
            return await asyncio.wait_for(
                _capture_catalog(
                    self._client,
                    self._target,
                    self._store.next_generation(self.server_id),
                ),
                timeout=self._target.call_timeout_seconds,
            )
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
        """连接仍处于活动状态时把它记为failed；已经是failed或closed时不再记录。"""
        current = self._store.load(self.server_id)
        if current.state in {"connecting", "connected", "schema_changed"}:
            self._store.failed(self.server_id, error_code)

    def _ensure_open(self) -> None:
        """要求本对象没有关闭，且Store里的状态是connected。"""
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
            await self._finish_close()

    async def _finish_close(self) -> None:
        """依次关闭Client上下文、清理目标（各有时限），再按结果把连接记为closed或failed。"""
        cleanup_error = False
        try:
            await asyncio.wait_for(self._stack.aclose(), timeout=DEFAULT_MCP_CLOSE_TIMEOUT_SECONDS)
        except Exception:
            cleanup_error = True
        try:
            await asyncio.wait_for(
                self._target.cleanup(), timeout=DEFAULT_MCP_CLOSE_TIMEOUT_SECONDS
            )
        except Exception:
            cleanup_error = True
        current = self._store.load(self.server_id)
        if cleanup_error:
            self._store.failed(self.server_id, "mcp_process_cleanup_failed")
            raise KernelError("mcp_process_cleanup_failed", "MCP服务端进程无法证明已清理")
        if current.state in {"connected", "schema_changed", "failed"}:
            self._store.closed(self.server_id)

    async def __aenter__(self) -> McpClientConnection:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()


async def _capture_catalog(
    client: Client,
    target: McpClientTarget,
    generation: int,
) -> McpCatalogSnapshot:
    """向服务端分页列出全部Tool（不用缓存），冻结成一份目录快照。

    页数或Tool数超限、重复的Cursor、重名的Tool都按`mcp_catalog_invalid`拒绝。

    目录摘要的计算方式：先用占位摘要构造快照，按快照内容算出`catalog_sha256`，再用真实摘要
    重新构造并校验。每个Tool快照的`tool_sha256`用同样的方式计算（见`_tool_snapshot`）。
    """
    tools = await _list_all_tools(client)
    raw_names = [tool.name for tool in tools]
    if len(set(raw_names)) != len(raw_names):
        raise KernelError("mcp_catalog_invalid", "MCP目录包含重复Tool名称")
    model_names = _model_tool_names(target.server_id, raw_names)
    snapshots = tuple(
        sorted(
            (_tool_snapshot(tool, model_name=model_names[tool.name]) for tool in tools),
            key=lambda item: item.raw_name,
        )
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
    return McpCatalogSnapshot(
        **candidate.model_dump(exclude={"catalog_sha256"}),
        catalog_sha256=mcp_catalog_snapshot_digest(candidate),
    )


async def _list_all_tools(client: Client) -> list[Tool]:
    """分页列出服务端的全部Tool，不使用客户端缓存。

    最多读取`MAX_MCP_LIST_PAGES`页：每页的Tool追加到结果，累计超过`MAX_MCP_TOOLS`个即失败；
    某一页没有`next_cursor`表示已经读完；`next_cursor`与之前任何一页的相同时，服务端的分页在
    循环，立即失败；读满`MAX_MCP_LIST_PAGES`页仍有下一页时也失败。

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
    """记录服务端的身份：配置的目标、协商的协议版本、服务端自报的名称与版本、能力的摘要。"""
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


def _tool_snapshot(tool: Tool, *, model_name: str) -> McpToolSnapshot:
    """校验服务端给出的一个Tool定义并冻结成快照。

    定义的规范JSON不得超过字节上限；输入、输出Schema与Annotation都必须合规。
    """
    definition_bytes = _tool_definition_bytes(tool)
    schema = validate_mcp_input_schema(tool.input_schema)
    output_schema = (
        None if tool.output_schema is None else validate_mcp_input_schema(tool.output_schema)
    )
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


def _tool_definition_bytes(tool: Tool) -> bytes:
    """Tool定义的规范JSON字节（键排序、紧凑分隔符），供计算定义摘要。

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
    """
    server = _sanitize_name(server_id)
    candidates = {name: f"mcp__{server}__{_sanitize_name(name)}" for name in raw_names}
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
    """把名称里不允许的字符换成下划线；结果不以字母开头时加上`x_`前缀。"""
    normalized = _MODEL_NAME_INVALID.sub("_", value)
    if not normalized or not normalized[0].isalpha():
        normalized = "x_" + normalized
    return normalized


def _normalize_call_result(
    result: CallToolResult, redaction_values: tuple[bytes, ...]
) -> McpToolCallOutput:
    """把SDK的调用结果限界、抹去秘密值，再转成输出合同。

    结构或大小不合规时按`mcp_result_invalid`或`mcp_result_too_large`失败。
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
    if value is None:
        return {}
    return bounded_mcp_output(
        value.model_dump(mode="json", by_alias=True, exclude_none=True, warnings="error")
    )


def _validate_server_id(value: str) -> None:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,255}", value):
        raise KernelError("mcp_server_id_invalid", "MCP服务端身份无效")


def _validate_timeout(value: float, code: str) -> None:
    if type(value) not in {int, float} or not 0.1 <= value <= 3600:
        raise KernelError(code, "MCP超时必须位于0.1至3600秒")


async def _record_failed_start(
    stack: AsyncExitStack, target: McpClientTarget, store: SQLiteMcpStore, failure_code: str
) -> bool:
    """启动失败后关闭已启动的Client、清理目标，并在Store里把连接记为failed。

    清理的任何一步失败或超时，Store记下的错误码是`mcp_process_cleanup_failed`，否则是
    `failure_code`。

    Returns:
        清理是否失败；为True时调用方改为抛出`_build_cleanup_failure_error`的错误。
    """
    cleanup_failed = await _close_failed_start(stack, target)
    store.failed(
        target.server_id,
        "mcp_process_cleanup_failed" if cleanup_failed else failure_code,
    )
    return cleanup_failed


def _build_cleanup_failure_error() -> KernelError:
    """构造`mcp_process_cleanup_failed`错误：启动失败之后无法确认服务端进程已经清理；不可重试。"""
    return KernelError("mcp_process_cleanup_failed", "MCP服务端进程无法证明已清理")


def _require_tool_result(
    result: object, output_schema: dict[str, JsonValue] | None
) -> CallToolResult:
    """确认服务端的回应是一个普通的Tool结果；声明了输出Schema时，成功结果还要符合它。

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
    """
    if current.catalog_sha256 != expected_catalog_sha256:
        return "MCP目录已变化，旧计划未执行"
    current_tool = next((tool for tool in current.tools if tool.raw_name == raw_name), None)
    if current_tool is None:
        return "MCP Tool已移除，旧计划未执行"
    if current_tool.tool_sha256 != expected_tool_sha256:
        return "MCP Tool Schema已变化，旧计划未执行"
    return None
