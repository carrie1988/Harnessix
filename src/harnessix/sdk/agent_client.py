"""Agent Protocol的Python客户端：`AgentClient`把协议方法包装成异步方法，经可替换的Transport收发。

每个方法构造参数合同、发出一条JSON-RPC请求，再把结果校验成公开合同对象返回。握手、协商上限的
前置核对与Response的严格校验都在这里以及`request`、`response`两个模块里完成。

本模块不负责：子进程的启动与回收（见`subprocess`）、断线后的重连与命令重发（由调用方以原
request_id重发）、把事件投影成界面状态。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Protocol, Self
from uuid import UUID, uuid4

from pydantic import JsonValue

from harnessix.protocol.contracts import (
    AGENT_PROTOCOL_VERSION,
    ApprovalRespondParams,
    ArtifactPageResult,
    ArtifactReadParams,
    ClientCapabilities,
    ClientInfo,
    EventsNextParams,
    EventsNextResult,
    EventsReplayParams,
    EventsReplayResult,
    InitializeParams,
    InitializeResult,
    JsonRpcNotification,
    PublicBudget,
    QuestionRespondParams,
    ThreadArchiveParams,
    ThreadCreateParams,
    ThreadForkParams,
    ThreadGetParams,
    ThreadListParams,
    ThreadListResult,
    ThreadResult,
    ThreadResumeParams,
    ThreadView,
    TurnCancelParams,
    TurnResult,
    TurnResumeParams,
    TurnRetryParams,
    TurnStartParams,
    TurnSteerParams,
    TurnView,
)
from harnessix.sdk.errors import AgentSDKError as AgentSDKError
from harnessix.sdk.request import _frame, exchange_agent_request, require_replay_limit
from harnessix.sdk.response import _validate_result
from harnessix.sdk.subprocess import SubprocessAgentTransport as SubprocessAgentTransport

if TYPE_CHECKING:
    from harnessix.app_server.server import AgentProtocolServer


class AgentTransport(Protocol):
    """`AgentClient`收发协议帧的端口；实现它即可接入其他传输方式。

    帧是一行以换行结尾的UTF-8 JSON。实现负责把请求送到App Server并取回它的Response，
    不解释帧的内容；失败以`AgentSDKError`报告。
    """

    async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
        """发送一条请求帧并等待它的Response。

        Args:
            frame: 一条JSON-RPC请求。

        Returns:
            收到的Response帧。`AgentClient`要求恰好一条，且id与请求相同。

        Raises:
            AgentSDKError: 传输不可用、已经关闭，或服务端的应答不合协议。
        """
        ...

    async def notify(self, frame: bytes) -> None:
        """发送一条通知帧；通知没有Response，发出即返回。

        Args:
            frame: 一条JSON-RPC通知，一行以换行结尾的UTF-8 JSON。

        Raises:
            AgentSDKError: 传输不可用或已经关闭。
        """
        ...

    async def close(self) -> None:
        """关闭传输并释放它拥有的资源。

        必须可以重复调用：握手失败时`AgentClient`会先关闭一次，调用方随后的`close()`还会再关闭一次。
        """
        ...


class InProcessAgentTransport:
    """在同一进程里直接调用`AgentProtocolServer`的Transport，不启动子进程。

    供测试以及把服务端嵌入自身进程的宿主使用。帧仍按协议逐字节编解码，走的是与子进程方式相同的
    协议服务；请求在调用方的协程里执行，没有未决请求数上限。`close()`会关闭传入的服务端，
    因此服务端的生命周期随这个Transport结束。

    Args:
        server: 尚未握手的协议服务端；一个服务端只对应一个客户端连接。
    """

    def __init__(self, server: AgentProtocolServer) -> None:
        """保存要直接调用的协议服务端；不做I/O。

        Args:
            server: 尚未握手的协议服务端；一个服务端只对应一个客户端连接，
                此后由本Transport负责关闭。
        """
        self.server = server

    async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
        """把请求帧交给服务端处理并返回它的Response（实现`AgentTransport.exchange`）。

        Args:
            frame: 一条JSON-RPC请求帧。

        Returns:
            服务端返回的帧；对请求恰好一条。
        """
        return await self.server.process_frame(frame)

    async def notify(self, frame: bytes) -> None:
        """把通知帧交给服务端处理（实现`AgentTransport.notify`）。

        Args:
            frame: 一条JSON-RPC通知帧。

        Raises:
            AgentSDKError: `invalid_response`——服务端对通知给出了应答。
        """
        if await self.server.process_frame(frame):
            raise AgentSDKError("invalid_response", "Notification不得收到Response")

    async def close(self) -> None:
        """关闭服务端及其应用服务（实现`AgentTransport.close`）；可以重复调用。"""
        await self.server.close()


def _capabilities(generation_progress: bool) -> ClientCapabilities:
    """构造握手时声明的客户端能力。

    正文与思考预览的增量照常声明；生成进度流是一行行数字，只有会单独处理它的客户端才声明。

    Args:
        generation_progress: 是否声明接收生成进度流。

    Returns:
        `item_deltas`与`reasoning_deltas`为真、`generation_progress`取参数值、
        其余取默认值的能力声明。
    """

    return ClientCapabilities(
        item_deltas=True, reasoning_deltas=True, generation_progress=generation_progress
    )


class AgentClient:
    """Agent Protocol 2.0的异步客户端。

    生命周期：构造时不做I/O；`initialize()`完成握手（或使用`async with`，进入时握手、退出时关闭）；
    之后调用各协议方法；最后`close()`。客户端拥有传入的Transport，`close()`会关闭它。
    握手失败的客户端不能复用，要连同Transport一起重建。握手之前调用其他方法，
    服务端以`not_initialized`拒绝。

    命令与幂等：会改变状态的方法都要求调用方给出`request_id`。服务端按（`client_instance_id`，
    `request_id`）记账：同一身份、相同参数的重发返回第一次的结果而不重复执行，
    参数不同则以`idempotency_conflict`拒绝。连接中断、不知道命令是否生效时，
    用同一个`client_instance_id`新建客户端，以原`request_id`重发即可。

    并发：各方法可以并发调用，例如一边长轮询`next_events`一边提交审批；能否真正并行取决于Transport，
    `SubprocessAgentTransport`按JSON-RPC id把乱序到达的Response交还给各自的调用。

    错误：失败以`AgentSDKError`抛出，按`code`区分——

    - 服务端返回的错误：`code`是服务端的稳定错误码（如`thread_not_found`、`idempotency_conflict`），
      `retryable`与`path`也来自服务端；
    - 发送前的协商核对：`method_not_negotiated`、`negotiated_limit_exceeded`；
    - 服务端应答不合协议：`invalid_response`、`invalid_result`；
    - 传输失败：`server_closed`、`server_start_failed`等，见所用的Transport；
    - 握手没有完成：`handshake_failed`。

    传入的参数本身不符合协议合同（例如超长的文本、不是绝对路径的Workspace）时，
    在发送之前抛出`pydantic.ValidationError`。

    Attributes:
        transport: 收发帧的Transport。
        client_instance_id: 本客户端的身份，命令的幂等按它记账。
        client_name: 握手时上报的客户端名称。
        client_version: 握手时上报的客户端版本。
        generation_progress: 握手时是否声明接收生成进度流。
        initialized: 握手结果，握手完成前为`None`；其中的`limits`与`capabilities`是本连接的生效值。

    Example:
        以子进程方式启动App Server，创建Thread、开始一轮并跟随到它停下。
        `server_command`是启动App Server的命令行（例如产品界面拼出的
        `python -m harnessix agent-server ...`），`STOPPED`是调用方关心的停止状态集合，
        例如{"completed", "failed", "cancelled", "interrupted", "waiting_approval",
        "waiting_input"}：

            async with AgentClient(SubprocessAgentTransport(server_command)) as client:
                thread = await client.create_thread("/abs/path/to/repo", request_id="c-1")
                await client.start_turn(
                    thread.thread_id, "修复失败的测试", request_id="t-1"
                )
                async for _page in client.watch_thread(thread.thread_id):
                    latest = (await client.get_thread(thread.thread_id)).latest_turn
                    if latest is not None and latest.status in STOPPED:
                        break
    """

    def __init__(
        self,
        transport: AgentTransport,
        *,
        client_instance_id: UUID | None = None,
        client_name: str = "harnessix-python-sdk",
        client_version: str = "0.8.0",
        generation_progress: bool = False,
    ) -> None:
        """创建客户端；不做任何I/O。

        Args:
            transport: 收发帧的Transport；此后由客户端负责关闭。
            client_instance_id: 客户端身份。省略时随机生成；需要在重新连接或重启后重发命令的调用方
                应自己保存并每次传入同一个值。
            client_name: 握手时上报的客户端名称：字母或数字开头，只含字母、数字、`_`、`.`、`-`，
                最长64字符。
            client_version: 握手时上报的客户端版本。
            generation_progress: 是否接收生成进度流。进度流与正文增量走同一通道
                （`EventsNextResult.deltas`），内容是累计字节数的进度行而不是正文，只有会按条目身份
                单独处理它的客户端才应开启。
        """
        self.transport = transport
        self.generation_progress = generation_progress
        self.client_instance_id = client_instance_id or uuid4()
        self.client_name = client_name
        self.client_version = client_version
        self._sequence = 0
        self._initialize_lock = asyncio.Lock()
        self._initialize_failed = False
        self.initialized: InitializeResult | None = None

    async def __aenter__(self) -> Self:
        """进入`async with`时完成握手（见`initialize`）。

        Returns:
            已握手的客户端自身。

        Raises:
            AgentSDKError: 握手失败，含义同`initialize`。
        """
        await self.initialize()
        return self

    async def __aexit__(self, *_: object) -> None:
        """离开`async with`时关闭Transport（见`close`）；不吞掉块内抛出的异常。

        Args:
            *_: 异常类型、异常对象与回溯，不使用。
        """
        await self.close()

    async def _send(self, method: str, params: dict[str, JsonValue]) -> JsonValue:
        """为请求分配下一个序号作为JSON-RPC id，
        发出请求并返回校验过的`result`（见`request.exchange_agent_request`）。

        Args:
            method: 协议方法名。
            params: 线上形状（camelCase）的方法参数。

        Returns:
            成功Response里的`result`值，尚未按结果合同校验。

        Raises:
            AgentSDKError: 协商核对失败、传输失败、服务端返回错误或应答不合协议。
        """
        self._sequence += 1
        return await exchange_agent_request(
            self.transport, method, params, self._sequence, self.initialized
        )

    async def _notify(self, method: str, params: dict[str, JsonValue]) -> None:
        """构造并发出一条通知。

        Args:
            method: 通知方法名。
            params: 通知参数。

        Raises:
            AgentSDKError: 传输失败。
        """
        notification = JsonRpcNotification(method=method, params=params)
        await self.transport.notify(_frame(notification))

    async def initialize(self) -> InitializeResult:
        """完成协议握手：发送`initialize`，成功后发出`notifications/initialized`。

        可以重复调用：握手只做一次，之后直接返回同一结果；并发调用时只有一个真正握手。握手中途失败
        （包括被取消）时，客户端关闭Transport并把自己标记为不可复用。

        Returns:
            握手结果：服务端信息、可用的方法与生效的资源上限。

        Raises:
            AgentSDKError: `handshake_failed`——此前的握手已经失败，需要重建客户端与Transport；
                `unsupported_protocol_version`——服务端不支持本SDK的协议版本；其余为握手期间的传输或
                协议错误。
        """
        async with self._initialize_lock:
            if self.initialized is not None:
                return self.initialized
            if self._initialize_failed:
                raise AgentSDKError(
                    "handshake_failed",
                    "Agent Protocol握手未完成，当前连接不能复用",
                    retryable=True,
                )
            params = InitializeParams(
                protocol_version=AGENT_PROTOCOL_VERSION,
                client_info=ClientInfo(name=self.client_name, version=self.client_version),
                client_instance_id=self.client_instance_id,
                capabilities=_capabilities(self.generation_progress),
            )
            try:
                result = _validate_result(
                    InitializeResult,
                    await self._send("initialize", params.model_dump(mode="json", by_alias=True)),
                )
                await self._notify("notifications/initialized", {})
            except BaseException:
                self._initialize_failed = True
                try:
                    await self.transport.close()
                except Exception:
                    pass
                raise
            self.initialized = result
            return result

    async def create_thread(self, workspace: str, *, request_id: str) -> ThreadView:
        """在指定Workspace上创建Thread。

        Args:
            workspace: 服务端所在主机上的绝对路径。
            request_id: 命令的幂等身份（1到256字符）。Thread的身份由`client_instance_id`与它决定，
                同一`request_id`、同一`workspace`重发返回同一个Thread。

        Returns:
            Thread的快照。

        Raises:
            AgentSDKError: `workspace_not_configured`——服务端绑定的是另一个Workspace；
                `idempotency_conflict`——`request_id`已用于另一条命令。
        """
        params = ThreadCreateParams(request_id=request_id, workspace=workspace)
        result = _validate_result(
            ThreadResult,
            await self._send("thread/create", params.model_dump(mode="json", by_alias=True)),
        )
        return result.thread

    async def get_thread(self, thread_id: UUID) -> ThreadView:
        """读取Thread的当前快照。

        Args:
            thread_id: 要读取的Thread。

        Returns:
            Thread的快照。

        Raises:
            AgentSDKError: `thread_not_found`——没有这个Thread。
        """
        params = ThreadGetParams(thread_id=thread_id)
        result = _validate_result(
            ThreadResult,
            await self._send("thread/get", params.model_dump(mode="json", by_alias=True)),
        )
        return result.thread

    async def list_threads(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        archived: bool | None = None,
    ) -> ThreadListResult:
        """分页列出Thread，按`thread_id`升序。

        Args:
            cursor: 上一页结果的`next_cursor`；省略时从头开始。
            limit: 本页最多返回的条数，1到200。
            archived: `None`不按归档状态筛选；`True`或`False`只返回已归档或未归档的Thread。

        Returns:
            一页Thread快照；`next_cursor`为`None`表示没有下一页。

        Raises:
            AgentSDKError: `invalid_cursor`——`cursor`不是有效的续读位置。
        """
        params = ThreadListParams(cursor=cursor, limit=limit, archived=archived)
        return _validate_result(
            ThreadListResult,
            await self._send("thread/list", params.model_dump(mode="json", by_alias=True)),
        )

    async def resume_thread(self, thread_id: UUID) -> ThreadView:
        """重新附着到一个Thread，并让服务端继续驱动它尚未结束的活动Turn。

        用于重新连接或服务端重启之后：活动Turn停在可以继续的持久边界（已接受、执行工具中、等待审批、
        等待动作）时，服务端在后台继续执行它。不带`request_id`，可以重复调用。

        Args:
            thread_id: 要恢复的Thread。

        Returns:
            Thread的当前快照。

        Raises:
            AgentSDKError: `thread_not_found`；`thread_archived`——已归档的Thread不能恢复；
                `server_closing`——服务端正在关闭。
        """
        params = ThreadResumeParams(thread_id=thread_id)
        result = _validate_result(
            ThreadResult,
            await self._send("thread/resume", params.model_dump(mode="json", by_alias=True)),
        )
        return result.thread

    async def fork_thread(
        self,
        source_thread_id: UUID,
        *,
        request_id: str,
        through_turn_id: UUID | None = None,
    ) -> ThreadView:
        """以一个Thread的历史为起点创建独立的新Thread。

        Args:
            source_thread_id: 来源Thread；不能有活动Turn，也不能已归档。
            request_id: 命令的幂等身份；同一来源、同一`request_id`重发返回同一个新Thread。
            through_turn_id: 历史截到哪个已结束的Turn为止；省略时截到最后一个Turn。

        Returns:
            新Thread的快照，`forked_from_thread_id`指向来源。

        Raises:
            AgentSDKError: `thread_busy`——来源有活动Turn，或截止的Turn尚未结束；`thread_archived`；
                `turn_not_found`——`through_turn_id`不在来源Thread里。
        """
        params = ThreadForkParams(
            request_id=request_id,
            source_thread_id=source_thread_id,
            through_turn_id=through_turn_id,
        )
        result = _validate_result(
            ThreadResult,
            await self._send("thread/fork", params.model_dump(mode="json", by_alias=True)),
        )
        return result.thread

    async def archive_thread(
        self,
        thread_id: UUID,
        *,
        request_id: str,
        reason: str | None = None,
    ) -> ThreadView:
        """把Thread标记为只读归档。

        归档后的Thread不再接受新的Turn，也不能恢复；仍然可以读取和列出。

        Args:
            thread_id: 要归档的Thread；不能有活动Turn。
            request_id: 命令的幂等身份。
            reason: 可选的归档原因（1到1000字符），记在Thread上。

        Returns:
            归档后的Thread快照。

        Raises:
            AgentSDKError: `thread_busy`——有活动Turn；`thread_archive_conflict`——已经以另一个原因
                归档。
        """
        params = ThreadArchiveParams(
            request_id=request_id,
            thread_id=thread_id,
            reason=reason,
        )
        result = _validate_result(
            ThreadResult,
            await self._send("thread/archive", params.model_dump(mode="json", by_alias=True)),
        )
        return result.thread

    async def start_turn(
        self,
        thread_id: UUID,
        prompt: str,
        *,
        request_id: str,
        budget: PublicBudget | None = None,
    ) -> TurnView:
        """提交一条用户输入，开始新的Turn。

        Turn被持久接受后立即返回，执行在服务端后台进行。用`next_events`或`watch_thread`跟随进展，
        直到Turn进入终态（`completed`、`failed`、`cancelled`、`interrupted`），或停下来等待审批
        （`waiting_approval`）与提问（`waiting_input`）。

        Args:
            thread_id: 目标Thread。
            prompt: 用户输入，1到1,000,000字符。
            request_id: 命令的幂等身份；同一`request_id`、相同输入与预算重发返回同一个Turn。
            budget: 这一轮的资源上限。省略时使用服务端内核的默认预算，它只够很短的任务，
                真实的编码任务应显式给出。

        Returns:
            新Turn的快照。

        Raises:
            AgentSDKError: `thread_not_found`；`thread_archived`；`idempotency_conflict`——
                `request_id`已用于另一条命令。
        """
        params = TurnStartParams(
            request_id=request_id,
            thread_id=thread_id,
            prompt=prompt,
            budget=budget,
        )
        result = _validate_result(
            TurnResult,
            await self._send("turn/start", params.model_dump(mode="json", by_alias=True)),
        )
        return result.turn

    async def retry_turn(
        self,
        thread_id: UUID,
        source_turn_id: UUID,
        *,
        request_id: str,
        budget: PublicBudget | None = None,
    ) -> TurnView:
        """为一个失败、取消或中断的Turn新开重试Turn。

        来源必须是该Thread最新的Turn。与`start_turn`一样，重试Turn被接受后立即返回，执行在后台进行。

        Args:
            thread_id: 目标Thread。
            source_turn_id: 要重试的Turn。
            request_id: 命令的幂等身份。
            budget: 重试Turn的资源上限；省略时使用服务端内核的默认预算。

        Returns:
            重试Turn的快照，`retry_of_turn_id`指向来源。

        Raises:
            AgentSDKError: `turn_retry_not_latest`——来源不是最新的Turn；`turn_not_retryable`——
                来源不是失败、取消或中断状态；`retry_unsafe_effect`——来源里有结果未知的工具调用；
                `thread_busy`——Thread有活动Turn。
        """
        params = TurnRetryParams(
            request_id=request_id,
            thread_id=thread_id,
            source_turn_id=source_turn_id,
            budget=budget,
        )
        result = _validate_result(
            TurnResult,
            await self._send("turn/retry", params.model_dump(mode="json", by_alias=True)),
        )
        return result.turn

    async def resume_turn(
        self,
        thread_id: UUID,
        turn_id: UUID,
        *,
        request_id: str,
    ) -> TurnView:
        """在本次调用内继续执行一个停在持久边界的Turn，直到它结束或再次停下来等待。

        与`start_turn`不同，这个调用等Turn执行告一段落才返回，可能持续很久。等待审批或提问已经超过
        Turn时限的，这次调用把它结算为`time_budget_exceeded`失败。

        Args:
            thread_id: Turn所属的Thread。
            turn_id: 要继续的Turn。
            request_id: 命令的幂等身份。

        Returns:
            Turn结束或再次等待时的快照；早已结束的Turn原样返回。

        Raises:
            AgentSDKError: `turn_busy`——Turn正由服务端后台任务执行；`turn_not_resumable`——
                Turn不在可以继续的状态。
        """
        params = TurnResumeParams(
            request_id=request_id,
            thread_id=thread_id,
            turn_id=turn_id,
        )
        result = _validate_result(
            TurnResult,
            await self._send("turn/resume", params.model_dump(mode="json", by_alias=True)),
        )
        return result.turn

    async def cancel_turn(self, thread_id: UUID, turn_id: UUID, *, request_id: str) -> TurnView:
        """请求取消一个Turn。

        正在执行的Turn收到取消信号后自行收尾：返回的快照可能还是`cancelling`，
        继续读取事件直到`cancelled`。没有在执行的未结束Turn（例如停在等待审批）直接结算为
        `cancelled`。对已经结束的Turn调用，返回它的现状。

        Args:
            thread_id: Turn所属的Thread。
            turn_id: 要取消的Turn。
            request_id: 命令的幂等身份。

        Returns:
            取消请求记录之后的Turn快照。

        Raises:
            AgentSDKError: `thread_not_found`、`turn_not_found`。
        """
        params = TurnCancelParams(
            request_id=request_id,
            thread_id=thread_id,
            turn_id=turn_id,
        )
        result = _validate_result(
            TurnResult,
            await self._send("turn/cancel", params.model_dump(mode="json", by_alias=True)),
        )
        return result.turn

    async def steer_turn(
        self,
        thread_id: UUID,
        turn_id: UUID,
        text: str,
        *,
        request_id: str,
    ) -> TurnView:
        """向进行中的Turn追加一条用户补充说明。

        说明作为持久的用户消息进入对话，不打断当前的模型调用，模型在下一步看到它；需要立刻停下时用
        `cancel_turn`。

        Args:
            thread_id: Turn所属的Thread。
            turn_id: 进行中的Turn。
            text: 补充说明，1到1,000,000字符。
            request_id: 命令的幂等身份；同一`request_id`、相同内容重发不会追加第二条。

        Returns:
            追加之后的Turn快照。

        Raises:
            AgentSDKError: `steering_closed`——Turn已经在收尾、取消或结束，不再接受补充说明。
        """
        params = TurnSteerParams(
            request_id=request_id,
            thread_id=thread_id,
            turn_id=turn_id,
            text=text,
        )
        result = _validate_result(
            TurnResult,
            await self._send("turn/steer", params.model_dump(mode="json", by_alias=True)),
        )
        return result.turn

    async def respond_approval(self, params: ApprovalRespondParams) -> TurnView:
        """对一条待决审批提交批准或拒绝。

        `params`里的`approval_id`与`fingerprint`取自审批请求Item（`PublicApprovalRequestContent`的
        `approval_id`与`request_fingerprint`）；`decision.actor`是调用方自定的审批人标识，
        不能以系统保留前缀开头。决定落盘后，服务端在后台继续执行Turn。

        Args:
            params: 完整的审批参数，含`request_id`、Thread、Turn、审批身份、指纹与决定。

        Returns:
            决定落盘后的Turn快照。

        Raises:
            AgentSDKError: `approval_expired`——决定晚于Turn时限，
                这一轮仍停在等待审批（`approval_response.respond_approval_or_close_expired`封装了随
                后的收尾）；`approval_mismatch`——指纹或调用与待决审批不符；`approval_not_found`；
                `invalid_params`——审批人使用了系统保留前缀。
        """
        result = _validate_result(
            TurnResult,
            await self._send("approval/respond", params.model_dump(mode="json", by_alias=True)),
        )
        return result.turn

    async def respond_question(self, params: QuestionRespondParams) -> TurnView:
        """回答Turn正在等待的一个提问。

        `params.question_id`取自提问Item（`PublicQuestionRequestContent`）。回答落盘后，
        服务端在后台继续执行Turn。

        Args:
            params: 完整的回答参数，含`request_id`、Thread、Turn、提问身份与回答。

        Returns:
            回答落盘后的Turn快照。

        Raises:
            AgentSDKError: `question_not_found`；`question_conflict`——已经用不同的内容回答过；
                `question_closed`——提问已经关闭（例如Turn已取消）。
        """
        result = _validate_result(
            TurnResult,
            await self._send("question/respond", params.model_dump(mode="json", by_alias=True)),
        )
        return result.turn

    async def replay_events(
        self, thread_id: UUID, *, after_cursor: int = 0, limit: int = 256
    ) -> EventsReplayResult:
        """读取`after_cursor`之后的一页持久事件，立即返回，不等待新事件。

        重建历史时从0开始，反复以返回的`scanned_through`作为下一次的`after_cursor`，直到`has_more`为
        `False`。

        Args:
            thread_id: 要读取的Thread。
            after_cursor: 只返回序号大于它的事件。
            limit: 本页最多的事件数；握手之后不能超过协商的`max_replay_events`。

        Returns:
            一页事件及续读位置。

        Raises:
            AgentSDKError: `negotiated_limit_exceeded`——`limit`超过协商上限，请求没有发出；
                `response_too_large`或`public_output_limit`——这一页超过消息字节上限或公开数据保护的
                扫描上限，应减小`limit`重读（`event_pages.read_event_page`封装了这一做法）。
        """
        require_replay_limit(self.initialized, limit)
        params = EventsReplayParams(
            thread_id=thread_id,
            after_cursor=after_cursor,
            limit=limit,
        )
        return _validate_result(
            EventsReplayResult,
            await self._send("events/replay", params.model_dump(mode="json", by_alias=True)),
        )

    async def read_artifact(
        self,
        thread_id: UUID,
        artifact_id: UUID,
        *,
        offset: int = 0,
        limit: int = 100,
    ) -> ArtifactPageResult:
        """按记录分页读取一个Artifact（例如整组修改的差异）。

        `artifact_id`来自`PublicArtifactRef`。从`offset=0`开始，反复以返回的`next_offset`续读，
        直到它为`None`；读完后可以用引用里的`sha256`、`size_bytes`与`records`核对内容。

        Args:
            thread_id: Artifact所属的Thread。
            artifact_id: 要读取的Artifact。
            offset: 起始记录序号。
            limit: 本页最多返回的记录数，1到200；服务端另按字节数裁切，实际可能更少。

        Returns:
            一页记录正文及下一页的起点。

        Raises:
            AgentSDKError: `method_not_negotiated`——服务端没有提供`artifact/read`（握手结果的
                `methods`里没有它），请求没有发出；其余为服务端的读取错误，如
                `artifact_not_found`、`artifact_expired`。
        """
        params = ArtifactReadParams(
            thread_id=thread_id,
            artifact_id=artifact_id,
            offset=offset,
            limit=limit,
        )
        return _validate_result(
            ArtifactPageResult,
            await self._send("artifact/read", params.model_dump(mode="json", by_alias=True)),
        )

    async def next_events(
        self,
        thread_id: UUID,
        *,
        after_cursor: int = 0,
        wait_ms: int = 30_000,
        limit: int = 256,
    ) -> EventsNextResult:
        """长轮询一个Thread的新内容：持久事件与实时增量。

        `after_cursor`之后已有持久事件时立即返回；否则最多等待`wait_ms`毫秒，其间出现新的事件或
        增量就返回，到时仍没有则返回`timed_out=True`的空结果。

        结果里只有`replay`是可靠的：下一次调用以`replay.scanned_through`作为`after_cursor`。
        `deltas`是只供即时显示的文本增量，可能丢失（此时`live_gap=True`），最终正文以
        `item_finished`事件为准。增量里还混有思考预览（用
        `harnessix.protocol.delta_streams.is_reasoning_delta`区分）；客户端开启了
        `generation_progress`时还有生成进度行。

        Args:
            thread_id: 要跟随的Thread。
            after_cursor: 只返回序号大于它的持久事件。
            wait_ms: 最长等待时间，0到30000毫秒；0表示只查一次。
            limit: 本页最多的事件数与增量数；握手之后不能超过协商的`max_replay_events`。

        Returns:
            一页持久事件、一批实时增量与超时标志。

        Raises:
            AgentSDKError: 与`replay_events`相同。
        """
        require_replay_limit(self.initialized, limit)
        params = EventsNextParams(
            thread_id=thread_id,
            after_cursor=after_cursor,
            wait_ms=wait_ms,
            limit=limit,
        )
        return _validate_result(
            EventsNextResult,
            await self._send("events/next", params.model_dump(mode="json", by_alias=True)),
        )

    async def watch_thread(
        self,
        thread_id: UUID,
        *,
        after_cursor: int = 0,
        wait_ms: int = 30_000,
        limit: int = 256,
    ) -> AsyncIterator[EventsNextResult]:
        """持续跟随一个Thread：反复调用`next_events`，逐页产出结果。

        游标由生成器自己按每页的`replay.scanned_through`推进。每一页都原样产出，包括超时的空页
        与带`live_gap`的页。生成器自己不会结束：调用方在看到所需的状态（例如Turn进入终态）后
        退出循环；`next_events`抛出的`AgentSDKError`从迭代处传出。

        Args:
            thread_id: 要跟随的Thread。
            after_cursor: 起始位置；从0开始会先读到全部历史。
            wait_ms: 每次长轮询的最长等待时间。
            limit: 每页最多的事件数与增量数。

        Yields:
            每次`next_events`的结果。
        """

        cursor = after_cursor
        while True:
            page = await self.next_events(
                thread_id,
                after_cursor=cursor,
                wait_ms=wait_ms,
                limit=limit,
            )
            cursor = max(cursor, page.replay.scanned_through)
            yield page

    async def close(self) -> None:
        """关闭Transport；之后这个客户端不能再使用。

        SDK自带的两种Transport都允许重复调用，并且会让服务端一并关闭：服务端给后台执行中的Turn
        留有限的收尾时间，到时仍未结束的被取消；停在等待审批或提问的Turn保持原状，重新连接后可以
        继续处理。
        """
        await self.transport.close()
