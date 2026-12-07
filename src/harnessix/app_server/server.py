"""单个客户端连接的Agent Protocol服务端：连接状态机、握手、参数校验与方法分派。

每一帧的处理顺序固定：解码→入站公开数据保护→按连接状态与方法分派→对已编码的Response做出站
检查→返回要写出的帧。领域操作全部委托给`AgentApplicationService`。

本模块不负责：读写stdio（见`stdio`）、命令幂等与领域执行（见`service`、`command_runtime`）、
帧的编解码细节（见`protocol.codec`与`frame_publication`）。
"""

from __future__ import annotations

from contextlib import suppress
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from uuid import UUID

from pydantic import JsonValue, ValidationError

from harnessix.app_server.frame_publication import (
    admit_message,
    closing_response,
    error_frame,
    publish_frame,
)
from harnessix.app_server.frame_publication import encode as _encode
from harnessix.app_server.handshake import (
    PreparedInitialization,
    prepare_initialization,
    validation_path,
)
from harnessix.app_server.preview_streams import NO_PREVIEWS
from harnessix.app_server.query_runtime import UnexpectedQueryError
from harnessix.app_server.service import AgentApplicationService, AgentServiceError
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
    SkippedMcpTool,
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

# 任何连接都可以调用的方法，按字典序排列（握手结果要求如此）；`artifact/read`只在装配了
# Artifact读取端口时追加。
SERVER_METHODS = (
    "approval/respond",
    "events/next",
    "events/replay",
    "initialize",
    "question/respond",
    "thread/archive",
    "thread/create",
    "thread/fork",
    "thread/get",
    "thread/list",
    "thread/resume",
    "turn/cancel",
    "turn/resume",
    "turn/retry",
    "turn/start",
    "turn/steer",
)


# 握手推进：NEW→（initialize成功）INITIALIZED_PENDING_ACK→（收到notifications/initialized）READY；
# close()从任一状态进入CLOSING，完成后为CLOSED。只有READY状态处理业务方法。
class ConnectionState(StrEnum):
    """单个JSON-RPC连接的初始化、关闭和请求状态。"""

    # 刚建立、尚未成功握手；只接受`initialize`，其他请求回复`not_initialized`。
    NEW = "new"
    # `initialize`已成功，等待客户端的`notifications/initialized`确认；
    # 业务请求仍回复`not_initialized`。
    INITIALIZED_PENDING_ACK = "initialized_pending_ack"
    # 握手完成，处理全部业务方法。
    READY = "ready"
    # `close()`已开始、应用服务正在关闭；合法通知不回应，请求一律回复`server_closing`。
    CLOSING = "closing"
    # 关闭完成；行为同CLOSING，再次`close()`直接返回。
    CLOSED = "closed"


class InvalidProtocolParams(ValueError):
    """方法参数没有通过合同校验；带着原始的校验错误，供分派层取出出错字段的位置。"""

    def __init__(self, error: ValidationError) -> None:
        """保存原始校验错误，消息固定为“协议参数无效”。

        Args:
            error: pydantic给出的校验错误；分派层从中取出出错字段的位置。
        """
        super().__init__("协议参数无效")
        self.error = error


def _params[Params: ProtocolModel](model: type[Params], value: dict[str, JsonValue]) -> Params:
    """按参数合同解析`params`；校验失败转成`InvalidProtocolParams`。

    Args:
        model: 方法的参数合同。
        value: 请求Envelope里的`params`对象。

    Returns:
        校验通过的参数对象。

    Raises:
        InvalidProtocolParams: 参数没有通过合同校验（含出现未知字段）。
    """
    try:
        return validate_protocol_input(model, value)
    except ValidationError as error:
        raise InvalidProtocolParams(error) from None


def _product_version() -> str:
    """读取已安装的产品版本，写进握手结果的`server_info.version`。

    Returns:
        `harnessix`包的安装版本；从源码直接运行、没有安装元数据时返回固定的占位版本"0.0.0+source"。
    """
    try:
        return version("harnessix")
    except PackageNotFoundError:
        return "0.0.0+source"


def _connection_methods(service: AgentApplicationService) -> tuple[str, ...]:
    """一个连接可以调用的全部方法名，按字典序排列。

    Args:
        service: 应用服务；装配了Artifact读取端口时多提供`artifact/read`。

    Returns:
        协议的固定方法，加上可选的`artifact/read`。
    """
    optional = ("artifact/read",) if service.artifact_reader is not None else ()
    return tuple(sorted((*SERVER_METHODS, *optional)))


class AgentProtocolServer:
    """一个客户端连接的协议会话：维护连接状态，把每一帧变成零或一条Response。

    一个实例只服务一个连接，握手只能成功一次。它不做I/O：传输层把收到的帧交给`process_frame`，
    再把返回的帧写出。握手完成后`process_frame`可以并发调用。`close()`同时关闭应用服务。

    Attributes:
        service: 执行领域操作的应用服务。
        methods: 本连接可以调用的全部方法名，按字典序排列。
        limits: 资源上限；握手前是服务端自己的上限，握手成功后是与客户端协商的生效值。
        unavailable_mcp_servers: 服务进程启动时没有连上的MCP Server，写进握手结果。
        skipped_mcp_tools: 服务进程启动时连上的MCP Server跳过的工具，写进握手结果。
        state: 连接状态。
        client_instance_id: 握手时客户端给出的身份；握手前为`None`。
        item_deltas_enabled: 客户端是否接收实时增量。
        previews: 客户端声明并已生效的预览流。
    """

    def __init__(
        self,
        service: AgentApplicationService,
        *,
        limits: ProtocolLimits | None = None,
        unavailable_mcp_servers: tuple[UnavailableMcpServer, ...] = (),
        skipped_mcp_tools: tuple[SkippedMcpTool, ...] = (),
    ) -> None:
        """创建处于NEW状态的会话。

        Args:
            service: 应用服务；装配了Artifact读取端口时会多提供`artifact/read`方法。
            limits: 服务端愿意接受的资源上限，省略时用协议默认值。
            unavailable_mcp_servers: 服务进程启动时没有连上的MCP Server，写进握手结果。
            skipped_mcp_tools: 服务进程启动时连上的MCP Server跳过的工具，写进握手结果。
        """
        self.service = service
        self.methods = _connection_methods(service)
        self.limits = limits or ProtocolLimits()
        self.unavailable_mcp_servers = unavailable_mcp_servers
        self.skipped_mcp_tools = skipped_mcp_tools
        self.state = ConnectionState.NEW
        self.client_instance_id: UUID | None = None
        self.item_deltas_enabled = False
        self.previews = NO_PREVIEWS

    def _error(
        self,
        request_id: JsonRpcId | None,
        rpc_code: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        path: tuple[str | int, ...] = (),
    ) -> bytes:
        """构造一条已编码的错误Response（见`frame_publication.error_frame`）。

        Args:
            request_id: 所回应请求的id；`None`表示无法确认请求身份。
            rpc_code: JSON-RPC数值错误码。
            code: 稳定错误码。
            message: 可以展示的错误文案。
            retryable: 原样重试是否可能成功。
            path: 参数校验失败时出错字段的位置；其他错误为空元组。

        Returns:
            一行编码好的错误Response（含行尾换行）。
        """
        return error_frame(request_id, rpc_code, code, message, retryable=retryable, path=path)

    def _notification(self, notification: JsonRpcNotification) -> None:
        """处理通知：只认`notifications/initialized`，且只在等待确认时把连接推进到READY。

        其他通知与其他状态下的确认都被忽略。

        Args:
            notification: 已通过入站保护的通知。

        Raises:
            ValidationError: 确认通知的参数没有通过`InitializedParams`校验（必须是空对象）；
                连接状态不变。
        """
        if notification.method == "notifications/initialized":
            if self.state is not ConnectionState.INITIALIZED_PENDING_ACK:
                return
            validate_protocol_input(InitializedParams, notification.params)
            self.state = ConnectionState.READY

    async def _dispatch(self, method: str, params: dict[str, JsonValue]) -> ProtocolModel:
        """按方法名解析参数并调用应用服务的对应方法；返回尚未编码的结果合同。

        按方法族分派：`thread/*`交给`_call_thread_method`，`turn/*`、`approval/*`、
        `question/*`交给`_call_turn_command`，`events/next`带上本连接协商的增量开关与预览流，
        `events/replay`与`artifact/read`直接调用。只在READY状态、方法已在`methods`里时调用。

        Args:
            method: 请求的方法名。
            params: 请求Envelope里的`params`对象。

        Returns:
            方法的结果合同对象。

        Raises:
            InvalidProtocolParams: 参数没有通过方法的参数合同。
            AgentServiceError: `method_not_found`，方法名没有对应的应用服务方法；
                以及应用服务抛出的错误。
        """
        assert self.client_instance_id is not None
        client = self.client_instance_id
        family = method.partition("/")[0]
        if family == "thread":
            return await _call_thread_method(self.service, client, method, params)
        if family in _TURN_COMMAND_FAMILIES:
            return await _call_turn_command(self.service, client, method, params)
        if method == "events/next":
            return await self.service.next_events(
                _params(EventsNextParams, params),
                include_deltas=self.item_deltas_enabled,
                previews=self.previews,
            )
        if method == "events/replay":
            return await self.service.replay_events(_params(EventsReplayParams, params))
        if method == "artifact/read":
            return await self.service.read_artifact(_params(ArtifactReadParams, params))
        raise AgentServiceError("method_not_found", "方法未实现")

    async def _handle_request(self, message: JsonRpcRequest) -> bytes | PreparedInitialization:
        """处理一个已通过入站保护的请求，返回编码好的Response或握手候选。

        `initialize`只准备握手候选（`PreparedInitialization`），由`_respond`在出站检查通过后提交；
        连接还不是READY时，其他方法回复`not_initialized`（-32012）；
        本连接没有的方法回复`method_not_found`（-32601）；
        分派中抛出的异常按`_failure_frame`映射成错误Response。所有Response都由外层统一做出站检查。

        Args:
            message: 已解码并通过入站保护的请求。

        Returns:
            编码好的Response，或`initialize`的握手候选。
        """
        if message.method == "initialize":
            return prepare_initialization(
                message,
                is_new=self.state is ConnectionState.NEW,
                limits=self.limits,
                methods=self.methods,
                artifact_pages=self.service.artifact_reader is not None,
                version=_product_version(),
                unavailable_mcp_servers=self.unavailable_mcp_servers,
                skipped_mcp_tools=self.skipped_mcp_tools,
            )
        if self.state is not ConnectionState.READY:
            return self._error(message.id, -32012, "not_initialized", "连接尚未完成初始化")
        if message.method not in self.methods:
            return self._error(message.id, -32601, "method_not_found", "协议方法不存在")
        try:
            result = await self._dispatch(message.method, message.params)
        except Exception as error:
            return _failure_frame(message.id, error)
        return _encode(
            JsonRpcSuccessResponse(
                id=message.id, result=result.model_dump(mode="json", by_alias=True)
            )
        )

    async def process_frame(self, frame: bytes) -> tuple[bytes, ...]:
        """处理一条入站帧，返回要写回客户端的帧。

        握手结果只有在它的Response通过出站检查之后才写入连接状态；检查失败时连接保持NEW。
        业务处理中的失败都变成一条错误Response，不向调用方抛出。

        步骤：
        1. 连接已经开始关闭：合法通知不回应，其余一律回复`server_closing`（`closing_response`）。
        2. 解码帧：失败时回复解码错误，id为null。
        3. 入站公开数据保护（`admit_message`）：被拒绝的通知不回应，被拒绝的请求回复错误。
        4. 保护期间连接开始关闭：通知不回应，请求回复id为null的`server_closing`。
        5. 通知交给`_notification`；无效的通知直接丢弃。
        6. 请求交给`_respond`：分派、出站检查，握手请求还要提交握手结果。

        Args:
            frame: 客户端发来的一行字节。

        Returns:
            通知（含被拒绝的通知）返回空元组；请求返回恰好一条Response。无法确认请求身份时
            （帧无法解析、id未通过公开数据保护、连接正在关闭），错误Response的id为null。
        """
        # 第1步：连接已经开始关闭。
        if self._is_closing():
            return closing_response(frame, max_message_bytes=self.limits.max_message_bytes)
        # 第2步：解码帧。
        try:
            message = decode_client_frame(frame, max_message_bytes=self.limits.max_message_bytes)
        except ProtocolDecodeError as error:
            # 解析/关闭控制帧仅含固定字段，无原id、键、正文或第三方诊断。
            return (self._error(None, error.rpc_code, error.code, error.message),)
        # 第3步：入站公开数据保护。
        rejected = await admit_message(self.service.runtime, message)
        if rejected is not None:
            return rejected
        # 第4步：入站保护会等待，连接在等待期间开始关闭时，不再处理这条通知或请求。
        if self._is_closing():
            return (
                ()
                if isinstance(message, JsonRpcNotification)
                else (self._error(None, -32015, "server_closing", "服务端正在关闭"),)
            )
        # 第5步：通知交给`_notification`。
        if isinstance(message, JsonRpcNotification):
            # 通知没有Response，参数无效的通知只能丢弃。
            with suppress(ValidationError, TypeError, ValueError):
                self._notification(message)
            return ()
        # 第6步：请求。
        return await self._respond(message)

    async def _respond(self, message: JsonRpcRequest) -> tuple[bytes, ...]:
        """处理一个请求，对它的Response做出站检查；握手Response通过检查后才提交握手结果。

        `_handle_request`抛出的任何异常都变成`internal_error`（-32603），原始异常不公开。
        握手的Response按握手协商出的上限检查，其余Response按连接当前的上限检查。

        Args:
            message: 已通过入站保护的请求。

        Returns:
            恰好一条Response：出站检查通过时是原Response（握手时是提交握手后的Response），
            未通过时是替代的错误Response。
        """
        try:
            candidate = await self._handle_request(message)
        except Exception:
            candidate = self._error(
                message.id, -32603, "internal_error", "服务端内部错误；原始异常未公开"
            )
        original = candidate.frame if isinstance(candidate, PreparedInitialization) else candidate
        output_limit = (
            candidate.limits if isinstance(candidate, PreparedInitialization) else self.limits
        )
        published, accepted = await publish_frame(
            self.service.runtime,
            original,
            message.id,
            max_message_bytes=output_limit.max_message_bytes,
        )
        if accepted and isinstance(candidate, PreparedInitialization):
            return await self._commit_initialization(message, candidate, published)
        return (published,)

    async def _commit_initialization(
        self, message: JsonRpcRequest, candidate: PreparedInitialization, published: bytes
    ) -> tuple[bytes, ...]:
        """把已通过出站检查的握手结果写入连接状态，返回握手的Response。

        出站检查会等待，连接可能在这期间开始关闭，或被并发的另一个`initialize`抢先完成握手：
        前者返回id为null的`server_closing`，后者返回`already_initialized`，两者都不改变连接状态。
        提交本身不含`await`，所以提交过程中不会被取消打断，连接状态要么全部更新、要么保持NEW。

        Args:
            message: `initialize`请求。
            candidate: `prepare_initialization`准备的握手候选。
            published: 已通过出站检查的握手Response帧。

        Returns:
            恰好一条Response：成功时是`published`，否则是上述错误之一。
        """
        if self._is_closing():
            return (self._error(None, -32015, "server_closing", "服务端正在关闭"),)
        if self.state is not ConnectionState.NEW:
            conflict_response, _ = await publish_frame(
                self.service.runtime,
                self._error(message.id, -32600, "already_initialized", "连接已经执行初始化"),
                message.id,
                max_message_bytes=self.limits.max_message_bytes,
            )
            return (conflict_response,)
        # 无await提交已保护候选；失败/取消时原NEW、身份、能力和协商限额均不变。
        self.client_instance_id = candidate.client_instance_id
        self.item_deltas_enabled = candidate.item_deltas_enabled
        self.previews = candidate.previews
        self.limits = candidate.limits
        self.state = ConnectionState.INITIALIZED_PENDING_ACK
        return (published,)

    def _is_closing(self) -> bool:
        """判断连接是否已经开始关闭（CLOSING）或已经关闭（CLOSED）。

        Returns:
            状态是CLOSING或CLOSED时返回真；否则返回假。
        """
        return self.state in {ConnectionState.CLOSING, ConnectionState.CLOSED}

    async def close(self) -> None:
        """关闭连接并关闭应用服务（它会等待或取消后台Turn）；结束后状态为CLOSED，可以重复调用。

        进入时立即把状态置为CLOSING，此后到达的帧都回复`server_closing`；
        应用服务关闭完成后置为CLOSED。
        """
        if self.state is ConnectionState.CLOSED:
            return
        self.state = ConnectionState.CLOSING
        await self.service.close()
        self.state = ConnectionState.CLOSED


# 作用于Turn、需要客户端身份的命令所属的方法族（方法名`/`之前的部分）。
_TURN_COMMAND_FAMILIES = frozenset({"turn", "approval", "question"})


async def _call_thread_method(
    service: AgentApplicationService, client: UUID, method: str, params: dict[str, JsonValue]
) -> ProtocolModel:
    """调用`thread/*`方法；创建、分叉与归档带上客户端身份，用于命令幂等。

    Args:
        service: 应用服务。
        client: 握手时确定的客户端身份。
        method: `thread/`族的方法名。
        params: 请求Envelope里的`params`对象。

    Returns:
        方法的结果合同对象（`ThreadResult`或`ThreadListResult`）。

    Raises:
        InvalidProtocolParams: 参数没有通过方法的参数合同。
        AgentServiceError: `method_not_found`，`thread/`族里没有这个方法；以及应用服务抛出的错误。
    """
    if method == "thread/create":
        return await service.create_thread(client, _params(ThreadCreateParams, params))
    if method == "thread/get":
        return await service.get_thread(_params(ThreadGetParams, params))
    if method == "thread/list":
        return await service.list_threads(_params(ThreadListParams, params))
    if method == "thread/resume":
        return await service.resume_thread(_params(ThreadResumeParams, params))
    if method == "thread/fork":
        return await service.fork_thread(client, _params(ThreadForkParams, params))
    if method == "thread/archive":
        return await service.archive_thread(client, _params(ThreadArchiveParams, params))
    raise AgentServiceError("method_not_found", "方法未实现")


async def _call_turn_command(
    service: AgentApplicationService, client: UUID, method: str, params: dict[str, JsonValue]
) -> ProtocolModel:
    """调用作用于Turn的命令（`turn/*`、`approval/respond`、`question/respond`），带上客户端身份。

    Args:
        service: 应用服务。
        client: 握手时确定的客户端身份。
        method: 方法名。
        params: 请求Envelope里的`params`对象。

    Returns:
        命令执行后的`TurnResult`。

    Raises:
        InvalidProtocolParams: 参数没有通过方法的参数合同。
        AgentServiceError: `method_not_found`，这三个方法族里没有这个方法；以及应用服务抛出的错误。
    """
    if method == "turn/start":
        return await service.start_turn(client, _params(TurnStartParams, params))
    if method == "turn/retry":
        return await service.retry_turn(client, _params(TurnRetryParams, params))
    if method == "turn/resume":
        return await service.resume_turn(client, _params(TurnResumeParams, params))
    if method == "turn/cancel":
        return await service.cancel_turn(client, _params(TurnCancelParams, params))
    if method == "turn/steer":
        return await service.steer_turn(client, _params(TurnSteerParams, params))
    if method == "approval/respond":
        return await service.respond_approval(client, _params(ApprovalRespondParams, params))
    if method == "question/respond":
        return await service.respond_question(client, _params(QuestionRespondParams, params))
    raise AgentServiceError("method_not_found", "方法未实现")


def _failure_frame(request_id: JsonRpcId, error: Exception) -> bytes:
    """把业务分派中抛出的异常映射成一条已编码的错误Response。

    映射规则（按顺序匹配）：
    - `InvalidProtocolParams`：-32602 `invalid_params`，`path`为出错字段的位置；
    - `UnexpectedQueryError`：-32603，沿用它的错误码与消息；
    - `AgentServiceError`：`idempotency_conflict`为-32011，其余为-32010，沿用错误码、
      消息与是否可重试；
    - `KernelError`：-32010，沿用错误码、消息与是否可重试；
    - 其他异常：-32603 `internal_error`，原始异常不公开。

    Args:
        request_id: 所回应请求的id。
        error: 分派中抛出的异常。

    Returns:
        一行编码好的错误Response。
    """
    if isinstance(error, InvalidProtocolParams):
        return error_frame(
            request_id, -32602, "invalid_params", "协议参数无效", path=validation_path(error.error)
        )
    if isinstance(error, UnexpectedQueryError):
        return error_frame(request_id, -32603, error.code, error.message)
    if isinstance(error, AgentServiceError):
        rpc_code = -32011 if error.code == "idempotency_conflict" else -32010
        return error_frame(
            request_id, rpc_code, error.code, error.message, retryable=error.retryable
        )
    if isinstance(error, KernelError):
        return error_frame(request_id, -32010, error.code, str(error), retryable=error.retryable)
    return error_frame(request_id, -32603, "internal_error", "服务端内部错误；原始异常未公开")
