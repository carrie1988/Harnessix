"""可重连的Agent会话：管理到Agent Server的连接、Thread视图的恢复，以及命令身份的发放与复核。

连接按“代际”计数：每次（重新）连接是新的一代，先关闭旧连接，握手完成才算就绪。Thread视图在
同一进程里保留，重连之后从内存里的游标续读；新进程则从0重放事件重建。命令身份先写进本地状态
文件再使用，发送结果不明确时由调用方用同一身份重发。

本模块不负责：何时重连、命令失败后是否重发（Controller）、把事件应用到视图的规则
（`projection`）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from harnessix.product_ui.contracts import ClientStateV1, command_request_id
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.projection import (
    ProductViewState,
    apply_events_next,
    apply_replay_page,
    cold_product_view,
    refresh_thread_snapshot,
)
from harnessix.product_ui.state_store import ClientStateStore
from harnessix.protocol.contracts import (
    EventsReplayResult,
    InitializeResult,
    ThreadListResult,
    ThreadView,
)
from harnessix.sdk import AgentClient, AgentSDKError
from harnessix.sdk.agent_client import AgentTransport
from harnessix.sdk.event_pages import read_event_page


# 连接的生命周期：DISCONNECTED→CONNECTING→HANDSHAKING→READY；读取Thread期间为HYDRATING，
# 成功后回到READY；连接类失败进入BROKEN，重新连接从CONNECTING再来；close()经CLOSING到CLOSED。
# 只有READY状态可以执行操作。
class ConnectionPhase(StrEnum):
    # 还没有调用过`connect`。
    DISCONNECTED = "disconnected"
    # `connect`已关闭旧连接、递增代际，正在创建Transport与SDK客户端。
    CONNECTING = "connecting"
    # 正在执行`initialize`握手；握手失败进入BROKEN，半握手的连接不复用。
    HANDSHAKING = "handshaking"
    # `hydrate_thread`正在读取快照并重放事件；结束后回到READY，或因连接类错误进入BROKEN。
    HYDRATING = "hydrating"
    # 握手完成，可以执行命令、查询与轮询；只有这一阶段`_ready_client`放行。
    READY = "ready"
    # 连接类SDK错误或`ProductUIError`之后；操作以`connection_not_ready`拒绝，直到再次`connect`。
    BROKEN = "broken"
    # `close`正在关闭客户端并写入正常关闭标志。
    CLOSING = "closing"
    # 已关闭；`connect`以`client_session_closed`拒绝，再次`close`直接返回。
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class ProductConnection:
    """当前连接代际、生命周期阶段和最后稳定错误；不可变，状态变化时整体替换。

    由`RecoverableAgentSession`维护在`connection`属性上，Controller读取它决定自身阶段。

    Attributes:
        generation: 连接代际，从0开始，每次`connect`加一；只用于诊断，不是认证身份。
        phase: 连接的生命周期阶段，见`ConnectionPhase`。
        last_error_code: 使连接进入BROKEN的稳定错误码；没有出错时为None。
        initialized: 这一代连接的握手结果；READY之前为None。
    """

    generation: int = 0
    phase: ConnectionPhase = ConnectionPhase.DISCONNECTED
    last_error_code: str | None = None
    initialized: InitializeResult | None = None


@dataclass(frozen=True, slots=True)
class PreparedClientCommand:
    """发送结果不明确时可跨连接代际复用的单个逻辑命令身份。

    由`RecoverableAgentSession.prepare_command`在身份写盘之后创建；不保存Prompt或业务参数。
    调用方在连接失败后可以重连并用同一对象再次`execute_prepared`，服务端Request Ledger按同一
    Request ID判断是否重复。字段说明写在各字段上方的注释里。
    """

    # 客户端实例ID，来自客户端状态文件；也是协议命令的幂等命名空间。
    client_instance_id: UUID
    # 协议Request ID，格式为`tui-{client_instance_id.hex}-{base36(sequence)}`。
    request_id: str
    # 分配到的命令序号，从1开始单调递增，成功返回后永不复用。
    sequence: int
    # 分配这条命令身份并写盘之后的本地状态Revision。
    allocated_state_revision: int


class AgentTransportFactory(Protocol):
    """每次（重新）连接时调用一次，返回一个全新的、还没有用过的Transport。"""

    def __call__(self) -> AgentTransport:
        """创建一个全新的、尚未连接过的Transport。

        Returns:
            新的Transport；同一个Transport不会被第二次连接使用。
        """
        ...


# 表示连接本身已经不可用的SDK错误码；其余SDK错误只是某一次请求失败，连接仍然可用。
_CONNECTION_FAILURES = frozenset(
    {
        "handshake_failed",
        "invalid_response",
        "server_closed",
        "server_start_failed",
    }
)


def _connection_after_error(
    connection: ProductConnection,
    error: AgentSDKError | ProductUIError,
) -> ProductConnection:
    """出错之后的连接状态：连接类的SDK错误与任何`ProductUIError`把连接记为BROKEN，其余不变。

    `ProductUIError`是Product UI自身的错误（例如投影的重放冲突、客户端状态写入失败），一律记为
    BROKEN：此后的操作以`connection_not_ready`拒绝，直到重新连接并从持久事实恢复。

    Args:
        connection: 出错前（或调用方指定的基准）连接状态。
        error: 本次操作抛出的错误。

    Returns:
        `AgentSDKError`且错误码不在`_CONNECTION_FAILURES`中时原样返回`connection`；否则返回同一
        代际、阶段为BROKEN、`last_error_code`为该错误码的新状态。
    """
    if isinstance(error, AgentSDKError) and error.code not in _CONNECTION_FAILURES:
        return connection
    return ProductConnection(connection.generation, ConnectionPhase.BROKEN, error.code)


async def _read_page[PageT](
    session: RecoverableAgentSession,
    client: AgentClient,
    fetch: Callable[[int], Awaitable[PageT]],
) -> PageT:
    """读一页事件；整页被服务端以超限拒绝时缩小页长重读（读过大文件的会话常见）。

    页长不超过协商上限；缩小后的页长记在Session上，后续各页与重连后沿用，不再从协商值重新试探。

    Args:
        session: 保存缩小后页长（`_page_limit`）的会话。
        client: 已完成握手的客户端，提供协商的单页事件上限。
        fetch: 以页长（事件个数）为参数读取一页的协程函数。

    Returns:
        读到的这一页。

    Raises:
        AgentSDKError: 页长减到1仍被以`response_too_large`或`public_output_limit`拒绝，
            或其他读取错误，原样抛出（见`sdk.event_pages.read_event_page`）。
    """
    assert client.initialized is not None
    # 起始页长：协商的单页事件上限，且不超过256个事件。
    negotiated = min(256, client.initialized.limits.max_replay_events)
    # 本次使用的页长：曾经缩小过时取缩小后的值。
    limit = negotiated if session._page_limit is None else min(negotiated, session._page_limit)
    page, session._page_limit = await read_event_page(fetch, limit)
    return page


def _replay(
    client: AgentClient, thread_id: UUID, after_cursor: int
) -> Callable[[int], Awaitable[EventsReplayResult]]:
    """构造读取`after_cursor`之后一页持久事件的取页函数，页长由调用方给出。

    Args:
        client: 已完成握手的客户端。
        thread_id: 要重放的Thread。
        after_cursor: 只读这个持久事件游标之后的事件；0表示从头读。

    Returns:
        以页长为参数、发送`events/replay`的协程函数，供`_read_page`调用。
    """
    return lambda limit: client.replay_events(thread_id, after_cursor=after_cursor, limit=limit)


class RecoverableAgentSession:
    """管理一个可重连Agent SDK以及同进程可续传的Thread投影。

    生命周期：`connect()`建立一代连接（可以反复调用以重连）；之后执行命令、查询与轮询；
    `close()`关闭连接。会话拥有它创建的客户端与Transport；状态存储由调用方创建和关闭。

    并发：所有协议操作由一把锁串行，同一时刻只有一个请求在途。
    连接状态在`connection`上：出现连接类错误后它是BROKEN，此后的操作以`connection_not_ready`
    拒绝，直到再次`connect()`。

    Attributes:
        connection: 当前的连接代际、阶段与最近的错误码。
    """

    def __init__(
        self,
        state_store: ClientStateStore,
        transport_factory: AgentTransportFactory,
    ) -> None:
        """创建会话；不建立连接。

        Args:
            state_store: 本地恢复状态：客户端身份、命令序号与各Thread的游标。
            transport_factory: 每次连接时用来创建Transport的工厂。
        """
        self._state_store = state_store
        self._transport_factory = transport_factory
        self._client: AgentClient | None = None
        self._views: dict[UUID, ProductViewState] = {}
        # 服务端以超限拒绝过整页事件后缩小的页长；重连后沿用，不再从协商值重新试探。
        self._page_limit: int | None = None
        self._operation_lock = asyncio.Lock()
        self.connection = ProductConnection()

    async def connect(self) -> ProductConnection:
        """关闭旧代际并建立完整握手的新代际；半握手连接绝不复用。

        客户端身份取自本地状态，所以重连之后命令的幂等身份不变。

        流程（持有操作锁）：
        1. 会话已关闭时拒绝；
        2. 关闭旧客户端；关闭失败时记为BROKEN并拒绝，旧客户端引用照样丢弃；
        3. 把本地状态的`clean_shutdown`写为False（连接期间进程中断即视为非正常关闭）；
        4. 代际加一，创建Transport与声明支持生成进度的SDK客户端，执行`initialize`握手；
           任何失败都把这一代记为BROKEN；
        5. 握手成功后记为READY并返回，连接带上握手结果。

        Returns:
            就绪的新连接。

        Raises:
            ProductUIError: `client_session_closed`——会话已经关闭；`connection_close_failed`——
                旧连接无法关闭；`connection_start_failed`——连接无法建立。
            AgentSDKError: 握手失败，错误码来自SDK或服务端。
        """

        async with self._operation_lock:
            # 1. 已关闭的会话不能重连。
            if self.connection.phase is ConnectionPhase.CLOSED:
                raise ProductUIError("client_session_closed", "产品客户端会话已关闭")
            # 2. 关闭旧代际。
            if self._client is not None:
                try:
                    await self._client.close()
                except Exception:
                    self.connection = ProductConnection(
                        generation=self.connection.generation,
                        phase=ConnectionPhase.BROKEN,
                        last_error_code="connection_close_failed",
                    )
                    raise ProductUIError(
                        "connection_close_failed", "旧Agent连接无法安全关闭"
                    ) from None
                finally:
                    self._client = None
            # 3. 连接期间进程中断即视为非正常关闭。
            self._state_store.set_clean_shutdown(False)
            # 4. 新一代连接与握手。
            generation = self.connection.generation + 1
            self.connection = ProductConnection(generation, ConnectionPhase.CONNECTING)
            try:
                transport = self._transport_factory()
                client = AgentClient(
                    transport,
                    client_instance_id=self._state_store.state().client_instance_id,
                    client_name="harnessix-code-tui",
                    client_version="0.9.1",
                    generation_progress=True,
                )
                self.connection = ProductConnection(generation, ConnectionPhase.HANDSHAKING)
                await client.initialize()
            except AgentSDKError as error:
                self.connection = ProductConnection(generation, ConnectionPhase.BROKEN, error.code)
                raise
            except Exception:
                self.connection = ProductConnection(
                    generation, ConnectionPhase.BROKEN, "connection_start_failed"
                )
                raise ProductUIError(
                    "connection_start_failed", "Agent连接无法建立", retryable=True
                ) from None
            # 5. 握手完成，连接带上握手结果（其中有服务端启动时没连上的MCP Server）。
            self._client = client
            self.connection = ProductConnection(
                generation, ConnectionPhase.READY, initialized=client.initialized
            )
            return self.connection

    def prepare_command(self) -> PreparedClientCommand:
        """先持久消费序列，再把可重放身份交给调用方。

        同步执行，不做Transport I/O：先确认连接就绪，再由状态存储原子地递增并写盘命令序号。
        写盘失败时不返回身份；返回之后这个序号永不复用，即使命令最终没有发出。

        Returns:
            已持久化的命令身份。

        Raises:
            ProductUIError: `connection_not_ready`——连接没有就绪；以及状态存储的错误
                （如`client_command_exhausted`）。
        """

        self._ready_client()
        allocation = self._state_store.allocate_command_id()
        state = self._state_store.state()
        return PreparedClientCommand(
            client_instance_id=state.client_instance_id,
            request_id=allocation.request_id,
            sequence=allocation.sequence,
            allocated_state_revision=allocation.state_revision,
        )

    async def execute_prepared[Result](
        self,
        command: PreparedClientCommand,
        operation: Callable[[AgentClient, PreparedClientCommand], Awaitable[Result]],
    ) -> Result:
        """执行已准备命令；失败不生成新ID，重连后由调用方显式重放同一对象。

        Args:
            command: `prepare_command`返回的命令身份。
            operation: 用就绪的客户端与该身份发出协议命令的协程。

        Returns:
            `operation`的返回值。

        Raises:
            ProductUIError: `client_command_invalid`——身份不是本客户端分配的；
                `connection_not_ready`。
            AgentSDKError: 命令失败；连接类错误同时把连接记为BROKEN。
        """

        async with self._operation_lock:
            client = self._ready_client()
            state = self._state_store.state()
            # 复核命令身份：属于本客户端、Request ID与序号一致、分配时的Revision与序号都不超过
            # 磁盘上的当前值（防止使用伪造或来自别的状态文件的身份）。
            try:
                valid_identity = (
                    command.client_instance_id == state.client_instance_id
                    and command.request_id
                    == command_request_id(command.client_instance_id, command.sequence)
                    and 1 <= command.allocated_state_revision <= state.state_revision
                    and command.sequence < state.next_command_sequence
                )
            except (TypeError, ValueError):
                valid_identity = False
            if not valid_identity:
                raise ProductUIError("client_command_invalid", "命令身份不属于当前客户端")
            try:
                return await operation(client, command)
            except (AgentSDKError, ProductUIError) as error:
                self.connection = _connection_after_error(self.connection, error)
                raise

    async def execute_query[Result](
        self,
        operation: Callable[[AgentClient], Awaitable[Result]],
    ) -> Result:
        """串行执行不消费Command ID的只读查询，并保留连接失败语义。

        与命令共用操作锁，查询期间不会有其他协议请求在途；审批证据的Artifact读取经这里。

        Args:
            operation: 用就绪的客户端发出只读查询的协程函数。

        Returns:
            `operation`的返回值。

        Raises:
            ProductUIError: `connection_not_ready`——连接没有就绪；`operation`抛出的
                `ProductUIError`原样上抛，并把连接记为BROKEN。
            AgentSDKError: 查询失败；连接类错误同时把连接记为BROKEN，其他错误连接保持READY。
        """

        async with self._operation_lock:
            client = self._ready_client()
            try:
                return await operation(client)
            except (AgentSDKError, ProductUIError) as error:
                self.connection = _connection_after_error(self.connection, error)
                raise

    async def hydrate_thread(self, thread_id: UUID) -> ProductViewState:
        """冷启动从0重建；同一Session已有完整投影时从内存游标暖续传。

        流程（持有操作锁，期间连接阶段为HYDRATING）：
        1. 读取Thread快照（`thread/get`）；
        2. 本进程没有这个Thread的视图时从游标0开始建立冷视图（本地状态文件不含历史Item，
           保存的游标不能用来跳过历史）；已有视图时用快照刷新它并保留内存游标；
        3. 逐页重放持久事件：页声明还有更多却没有推进游标时拒绝；每页应用成功后把游标写入
           本地状态；
        4. 重放结束时游标仍落后于快照的游标则拒绝；
        5. 把Thread记为本地选中的会话，保存视图，连接回到READY。
        任何一步失败时：非连接类SDK错误让连接回到READY（Thread读不了，但连接没坏），连接类
        SDK错误与`ProductUIError`让连接进入BROKEN；异常原样上抛，内存视图不更新。

        Args:
            thread_id: 要恢复的Thread。

        Returns:
            读全之后的Thread视图。

        Raises:
            ProductUIError: `projection_replay_stalled`——分页没有推进；
                `projection_replay_incomplete`——读到的事件没有覆盖Thread快照的游标；以及投影与
                状态存储的错误。
            AgentSDKError: 读取失败。
        """

        async with self._operation_lock:
            client = self._ready_client()
            generation = self.connection.generation
            self.connection = ProductConnection(generation, ConnectionPhase.HYDRATING)
            try:
                # 1～2. 快照，以及冷视图或暖刷新。
                snapshot = await client.get_thread(thread_id)
                existing = self._views.get(thread_id)
                view = (
                    cold_product_view(snapshot)
                    if existing is None
                    else refresh_thread_snapshot(existing, snapshot)
                )
                # 3. 逐页重放，每页之后持久保存游标。
                while True:
                    # 这一页开始前的持久游标，用来判断分页是否推进。
                    before = view.durable_cursor
                    page = await _read_page(self, client, _replay(client, thread_id, before))
                    candidate = apply_replay_page(view, page)
                    if page.has_more and candidate.durable_cursor <= before:
                        raise ProductUIError(
                            "projection_replay_stalled", "Replay分页未推进持久游标"
                        )
                    self._state_store.advance_cursor(thread_id, candidate.durable_cursor)
                    view = candidate
                    if not page.has_more:
                        break
                # 4. 重放必须覆盖快照的游标。
                if view.durable_cursor < snapshot.cursor:
                    raise ProductUIError(
                        "projection_replay_incomplete", "Replay未覆盖Thread Snapshot游标"
                    )
                # 5. 记下选择并保存视图。
                self._state_store.select_thread(thread_id)
                self._views[thread_id] = view
            except (AgentSDKError, ProductUIError) as error:
                # 非连接类错误（如单个历史事件超过公开数据上限）说明连接本身没坏：回到READY，
                # 不停在HYDRATING——那样之后每个操作都报connection_not_ready，Ctrl+R也不出现。
                ready = ProductConnection(generation, ConnectionPhase.READY)
                self.connection = _connection_after_error(ready, error)
                raise
            self.connection = ProductConnection(generation, ConnectionPhase.READY)
            return view

    def client_state(self) -> ClientStateV1:
        """返回重新校验过的客户端持久状态，不暴露Store写入口。

        Returns:
            状态存储从磁盘重读并校验后的`ClientStateV1`。

        Raises:
            ProductUIError: 状态存储已关闭、文件损坏或权限不合规时的`client_state_*`错误。
        """

        return self._state_store.state()

    def clear_selected_thread(self) -> None:
        """清除已经不在当前Workspace活动列表中的本地选择。

        只由`thread_selection._open_threads`在上次选中的会话已不在列表里时调用。

        Raises:
            ProductUIError: 客户端状态写入失败时的`client_state_*`错误。
        """

        self._state_store.select_thread(None)

    async def list_threads_page(
        self,
        *,
        cursor: str | None = None,
        limit: int = 200,
    ) -> ThreadListResult:
        """在当前连接代际内读取一页未归档Thread。

        Args:
            cursor: 上一页给出的下一页游标；None表示第一页。
            limit: 本页最多返回的会话个数，默认200。

        Returns:
            这一页的会话与下一页游标（没有下一页时为None）。

        Raises:
            ProductUIError: `connection_not_ready`——连接没有就绪。
            AgentSDKError: 读取失败；连接类错误同时把连接记为BROKEN。
        """

        async with self._operation_lock:
            client = self._ready_client()
            try:
                return await client.list_threads(cursor=cursor, limit=limit, archived=False)
            except AgentSDKError as error:
                self.connection = _connection_after_error(self.connection, error)
                raise

    async def resume_thread(self, thread_id: UUID) -> ThreadView:
        """恢复服务端Thread驱动；该协议操作本身由Agent Runtime保证可重复。

        Args:
            thread_id: 要恢复的Thread。

        Returns:
            服务端返回的Thread元数据。

        Raises:
            ProductUIError: `connection_not_ready`——连接没有就绪。
            AgentSDKError: 恢复失败；连接类错误同时把连接记为BROKEN。
        """

        async with self._operation_lock:
            client = self._ready_client()
            try:
                return await client.resume_thread(thread_id)
            except AgentSDKError as error:
                self.connection = _connection_after_error(self.connection, error)
                raise

    async def poll_thread(
        self,
        thread_id: UUID,
        *,
        wait_ms: int = 30_000,
    ) -> ProductViewState:
        """读取一页持久事件与临时Delta，只有持久扫描位置写入ClientState。

        Args:
            thread_id: 已经`hydrate_thread`过的Thread。
            wait_ms: 服务端长轮询的最长等待时间，单位毫秒，默认30000；0表示只查一次。

        Returns:
            应用这一页之后的视图。

        Raises:
            ProductUIError: `projection_not_hydrated`——这个Thread还没有恢复过；以及投影错误。
            AgentSDKError: 读取失败。
        """

        async with self._operation_lock:
            client = self._ready_client()
            view = self._views.get(thread_id)
            if view is None:
                raise ProductUIError("projection_not_hydrated", "Thread尚未完成投影恢复")
            after = view.durable_cursor
            try:
                page = await _read_page(
                    self,
                    client,
                    lambda limit: client.next_events(
                        thread_id, after_cursor=after, wait_ms=wait_ms, limit=limit
                    ),
                )
                candidate = apply_events_next(view, page)
                self._state_store.advance_cursor(thread_id, candidate.durable_cursor)
                self._views[thread_id] = candidate
                return candidate
            except (AgentSDKError, ProductUIError) as error:
                self.connection = _connection_after_error(self.connection, error)
                raise

    def view(self, thread_id: UUID) -> ProductViewState | None:
        """返回同一进程里已经恢复的Thread视图。

        Args:
            thread_id: 要查看的Thread。

        Returns:
            最近一次恢复或轮询之后的视图；这个Thread在本进程里还没有恢复过时返回`None`。
        """
        return self._views.get(thread_id)

    def _ready_client(self) -> AgentClient:
        """返回当前就绪的客户端，作为每个协议操作的前置检查。

        Returns:
            当前代际的SDK客户端。

        Raises:
            ProductUIError: `connection_not_ready`（可重试）——连接阶段不是READY或没有客户端。
        """
        if self.connection.phase is not ConnectionPhase.READY or self._client is None:
            raise ProductUIError("connection_not_ready", "Agent连接尚未就绪", retryable=True)
        return self._client

    async def close(self) -> None:
        """关闭连接，并把本地状态记为正常关闭；可以重复调用。

        Raises:
            ProductUIError: `connection_close_failed`——连接无法关闭，或关闭标志没有写下。
        """
        async with self._operation_lock:
            if self.connection.phase is ConnectionPhase.CLOSED:
                return
            generation = self.connection.generation
            self.connection = ProductConnection(generation, ConnectionPhase.CLOSING)
            client = self._client
            self._client = None
            try:
                if client is not None:
                    await client.close()
                self._state_store.set_clean_shutdown(True)
            except Exception:
                self.connection = ProductConnection(
                    generation,
                    ConnectionPhase.BROKEN,
                    "connection_close_failed",
                )
                raise ProductUIError("connection_close_failed", "Agent连接无法安全关闭") from None
            self.connection = ProductConnection(generation, ConnectionPhase.CLOSED)

    async def __aenter__(self) -> RecoverableAgentSession:
        """进入`async with`时建立连接，并返回会话本身；连接失败时异常原样上抛。"""
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        """离开`async with`时关闭会话；不吞掉块内的异常，关闭失败时抛`connection_close_failed`。"""
        await self.close()
