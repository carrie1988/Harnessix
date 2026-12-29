"""一个客户端连接：握手、校验参数、分派方法，并保证密钥不会进出协议。"""

from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from typing import Any
from uuid import UUID

from agentweft.adapters.redaction import Redactor
from agentweft.contracts import AgentWeftError
from agentweft.storage.errors import DatabaseUnavailableError
from pydantic import ValidationError

from harnessix.app_server.frames import encode, error_frame
from harnessix.app_server.handshake import (
    PreparedInitialization,
    prepare_initialization,
    validation_path,
)
from harnessix.app_server.preview_streams import NO_PREVIEWS
from harnessix.app_server.service import AgentApplicationService
from harnessix.domain.errors import KernelError
from harnessix.protocol.codec import ProtocolDecodeError, decode_client_frame
from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    ArtifactReadParams,
    EventsNextParams,
    EventsReplayParams,
    InitializedParams,
    JsonRpcId,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcSuccessResponse,
    ProtocolLimits,
    ProtocolModel,
    QuestionRespondParams,
    ThreadArchiveParams,
    ThreadCreateParams,
    ThreadForkParams,
    ThreadGetParams,
    ThreadListParams,
    ThreadResumeParams,
    TurnCancelParams,
    TurnResumeParams,
    TurnRetryParams,
    TurnStartParams,
    TurnSteerParams,
    UnavailableMcpServer,
    validate_protocol_input,
)

type _Operation = Callable[[AgentApplicationService, Any], Awaitable[ProtocolModel]]

# 只需要参数的方法。
_OPERATIONS: Mapping[str, tuple[type[ProtocolModel], _Operation]] = {
    "approval/respond": (ApprovalRespondParams, AgentApplicationService.respond_approval),
    "artifact/read": (ArtifactReadParams, AgentApplicationService.read_artifact),
    "events/replay": (EventsReplayParams, AgentApplicationService.replay_events),
    "question/respond": (QuestionRespondParams, AgentApplicationService.respond_question),
    "thread/archive": (ThreadArchiveParams, AgentApplicationService.archive_thread),
    "thread/fork": (ThreadForkParams, AgentApplicationService.fork_thread),
    "thread/get": (ThreadGetParams, AgentApplicationService.get_thread),
    "thread/list": (ThreadListParams, AgentApplicationService.list_threads),
    "thread/resume": (ThreadResumeParams, AgentApplicationService.get_thread),
    "turn/cancel": (TurnCancelParams, AgentApplicationService.cancel_turn),
    "turn/resume": (TurnResumeParams, AgentApplicationService.resume_turn),
    "turn/retry": (TurnRetryParams, AgentApplicationService.retry_turn),
    "turn/start": (TurnStartParams, AgentApplicationService.start_turn),
    "turn/steer": (TurnSteerParams, AgentApplicationService.steer_turn),
}
# 握手之后可以使用的方法与参数。最后两个还需要连接的状态，见 `AgentProtocolServer._execute`。
_PARAMS: Mapping[str, type[ProtocolModel]] = {
    **{method: contract for method, (contract, _) in _OPERATIONS.items()},
    "events/next": EventsNextParams,
    "thread/create": ThreadCreateParams,
}
# 全部方法，按字典序排列，握手结果要求如此。
SERVER_METHODS = tuple(sorted({*_PARAMS, "initialize"}))


# 只有 READY 状态处理业务方法。
class ConnectionState(StrEnum):
    """连接的状态。"""

    # 只接受 `initialize`。
    NEW = "new"
    # 等待客户端确认 `notifications/initialized`。
    INITIALIZED_PENDING_ACK = "initialized_pending_ack"
    # 握手完成，处理全部业务方法。
    READY = "ready"
    # 请求一律回复 `server_closing`。
    CLOSING = "closing"
    # 连接已经结束，不再读写。
    CLOSED = "closed"


class AgentProtocolServer:
    """一个连接的服务端。

    Attributes:
        service: 执行业务操作的服务。
        limits: 协议上限，握手后为协商的结果。
        state: 连接状态。
    """

    def __init__(
        self,
        service: AgentApplicationService,
        *,
        secrets: tuple[str, ...] = (),
        limits: ProtocolLimits | None = None,
        unavailable_mcp_servers: tuple[UnavailableMcpServer, ...] = (),
    ) -> None:
        """创建尚未握手的连接。

        Args:
            service: 执行业务操作的服务。
            secrets: 不能进出协议的密钥。
            limits: 服务端的协议上限。
            unavailable_mcp_servers: 启动失败的 MCP 服务，在握手结果中告诉客户端。
        """
        self.service = service
        self.limits = limits or ProtocolLimits()
        self.state = ConnectionState.NEW
        self._redact = Redactor(secrets)
        self._unavailable_mcp_servers = unavailable_mcp_servers
        self._client: UUID | None = None
        self._wants_deltas = False
        self._previews = NO_PREVIEWS

    async def process_frame(self, frame: bytes) -> tuple[bytes, ...]:
        """处理一帧。

        Args:
            frame: 客户端发来的一行。

        Returns:
            要写出的帧；通知没有响应。
        """
        try:
            message = decode_client_frame(frame, max_message_bytes=self.limits.max_message_bytes)
        except ProtocolDecodeError as error:
            return (_refused(None, error.rpc_code, error),)
        if isinstance(message, JsonRpcNotification):
            self._acknowledge(message)
            return ()
        if self._closing:
            return (error_frame(None, -32015, "server_closing", "服务端正在关闭"),)
        if self._leaks(frame):
            identity = None if self._leaks(str(message.id).encode()) else message.id
            code, text = "public_input_secret_leak", "输入中含有正在使用的模型密钥，已拒绝处理"
            return (error_frame(identity, -32010, code, text),)
        response = await self._respond(message)
        if self._leaks(response):
            code, text = "public_output_secret_leak", "响应中含有正在使用的模型密钥，没有公开"
            return (error_frame(message.id, -32010, code, text),)
        if len(response) > self.limits.max_message_bytes:
            code, text = "response_too_large", "响应超过协商字节上限，请减少分页条数"
            return (error_frame(message.id, -32010, code, text),)
        return (response,)

    async def close(self) -> None:
        """关闭连接，正在等待事件的请求立即返回。"""
        self.state = ConnectionState.CLOSING
        await self.service.close()
        self.state = ConnectionState.CLOSED

    def _leaks(self, content: bytes) -> bool:
        """检查内容中是否含有密钥，包括常见的编码形式。

        Args:
            content: UTF-8 编码的文字。

        Returns:
            含有任意一个为 True。
        """
        text = content.decode()
        return self._redact(text) != text

    @property
    def _closing(self) -> bool:
        """连接是否正在关闭或已经关闭。"""
        return self.state in {ConnectionState.CLOSING, ConnectionState.CLOSED}

    def _acknowledge(self, message: JsonRpcNotification) -> None:
        """处理客户端对握手的确认；其他通知与无效的通知按规范忽略。

        Args:
            message: 通知。
        """
        expected = self.state is ConnectionState.INITIALIZED_PENDING_ACK
        if expected and message.method == "notifications/initialized":
            with suppress(ValidationError):
                validate_protocol_input(InitializedParams, message.params)
                self.state = ConnectionState.READY

    async def _respond(self, message: JsonRpcRequest) -> bytes:
        """执行一个请求并编码响应。

        Args:
            message: 请求。

        Returns:
            响应。
        """
        if message.method == "initialize":
            return self._initialize(message)
        if self.state is not ConnectionState.READY:
            return error_frame(message.id, -32012, "not_initialized", "连接尚未完成初始化")
        if message.method not in _PARAMS:
            return error_frame(message.id, -32601, "method_not_found", "协议方法不存在")
        try:
            params = validate_protocol_input(_PARAMS[message.method], message.params)
        except ValidationError as error:
            path = validation_path(error)
            return error_frame(message.id, -32602, "invalid_params", "协议参数无效", path=path)
        try:
            result = await self._execute(message.method, params)
        except Exception as error:  # noqa: BLE001 任何异常都要变成响应，否则客户端一直等待
            return _failure_frame(message.id, error)
        content = result.model_dump(mode="json", by_alias=True)
        return encode(JsonRpcSuccessResponse(id=message.id, result=content))

    def _initialize(self, message: JsonRpcRequest) -> bytes:
        """协商协议版本、上限与能力。

        Args:
            message: 握手请求。

        Returns:
            响应。
        """
        prepared = prepare_initialization(
            message,
            is_new=self.state is ConnectionState.NEW,
            limits=self.limits,
            methods=SERVER_METHODS,
            version=product_version(),
            unavailable_mcp_servers=self._unavailable_mcp_servers,
        )
        if not isinstance(prepared, PreparedInitialization):
            return prepared
        self._client = prepared.client_instance_id
        self._wants_deltas = prepared.item_deltas_enabled
        self._previews = prepared.previews
        self.limits = prepared.limits
        self.state = ConnectionState.INITIALIZED_PENDING_ACK
        return prepared.frame

    async def _execute(self, method: str, params: ProtocolModel) -> ProtocolModel:
        """执行方法。

        Args:
            method: 方法。
            params: 参数。

        Returns:
            结果。
        """
        assert self._client is not None
        if isinstance(params, ThreadCreateParams):
            return await self.service.create_thread(params, client=self._client)
        if isinstance(params, EventsNextParams):
            return await self.service.next_events(
                params, include_deltas=self._wants_deltas, previews=self._previews
            )
        _, operation = _OPERATIONS[method]
        return await operation(self.service, params)


def product_version() -> str:
    """读取产品版本。

    Returns:
        已安装的版本；直接从源码运行时为固定值。
    """
    try:
        return version("harnessix")
    except PackageNotFoundError:
        return "0.0.0+source"


def _failure_frame(request_id: JsonRpcId, error: Exception) -> bytes:
    """把执行失败转换成响应。

    Args:
        request_id: 请求编号。
        error: 异常。

    Returns:
        响应。意外的异常不公开原文。
    """
    match error:
        case KernelError(code="idempotency_conflict"):
            return _refused(request_id, -32011, error)
        case KernelError():
            return _refused(request_id, -32010, error)
        case AgentWeftError():
            return error_frame(request_id, -32010, error.code, str(error))
        case DatabaseUnavailableError():
            text = "本机数据库暂时不可用"
            return error_frame(request_id, -32010, "storage_unavailable", text, retryable=True)
    return error_frame(request_id, -32603, "internal_error", "服务端内部错误；原始异常未公开")


def _refused(
    request_id: JsonRpcId | None, rpc_code: int, error: KernelError | ProtocolDecodeError
) -> bytes:
    """生成带有稳定错误码的响应。

    Args:
        request_id: 请求编号。
        rpc_code: JSON-RPC 错误码。
        error: 错误。

    Returns:
        响应。
    """
    retryable = isinstance(error, KernelError) and error.retryable
    return error_frame(request_id, rpc_code, error.code, error.message, retryable=retryable)
