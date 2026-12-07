"""初始化的纯候选构造；响应保护通过前不修改连接身份、能力或限额。"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError

from harnessix.app_server.frame_publication import encode, error_frame
from harnessix.app_server.preview_streams import NO_PREVIEWS, PreviewStreams
from harnessix.protocol.contracts import (
    AGENT_PROTOCOL_VERSION,
    ClientCapabilities,
    InitializeParams,
    InitializeResult,
    JsonRpcRequest,
    JsonRpcSuccessResponse,
    ProtocolLimits,
    ServerCapabilities,
    ServerInfo,
    SkippedMcpTool,
    UnavailableMcpServer,
    validate_protocol_input,
)


@dataclass(frozen=True, slots=True)
class PreparedInitialization:
    """尚未生效的握手结果：响应帧通过出站检查之后，由Server一次性写入连接状态。

    Attributes:
        frame: 已编码的`initialize`成功Response。
        client_instance_id: 客户端身份。
        item_deltas_enabled: 客户端是否接收实时增量。
        limits: 取双方较小值后的生效上限。
        previews: 客户端声明并已生效的预览流。
    """

    frame: bytes
    client_instance_id: UUID
    item_deltas_enabled: bool
    limits: ProtocolLimits
    previews: PreviewStreams = NO_PREVIEWS


def validation_path(error: ValidationError) -> tuple[str | int, ...]:
    """从pydantic校验错误里取出第一个出错字段的位置，作为错误Response的`data.path`。

    路径最多保留前64段，与`JsonRpcErrorData.path`的上限一致；路径本身仍须随整条Response经过出站保
    护。

    Args:
        error: 参数合同校验失败时的错误。

    Returns:
        第一个错误的位置（字段名字符串与数组下标整数组成的元组），最多64段；错误没有位置时为空元组。
    """
    first = error.errors(include_url=False, include_context=False)[0]
    return tuple(first.get("loc", ()))[:64]


def prepare_initialization(
    request: JsonRpcRequest,
    *,
    is_new: bool,
    limits: ProtocolLimits,
    methods: tuple[str, ...],
    artifact_pages: bool,
    version: str,
    unavailable_mcp_servers: tuple[UnavailableMcpServer, ...] = (),
    skipped_mcp_tools: tuple[SkippedMcpTool, ...] = (),
) -> bytes | PreparedInitialization:
    """校验`initialize`请求并算出握手结果；纯计算，不修改连接状态。

    Args:
        request: `initialize`请求。
        is_new: 连接是否还没有握手过。
        limits: 服务端自己的上限；生效值取它与客户端所提值中较小的。
        methods: 本连接可以调用的全部方法名。
        artifact_pages: 是否提供`artifact/read`。
        version: 产品版本，写入握手结果。
        unavailable_mcp_servers: 启动时没有连上的MCP Server，原样写入握手结果。
        skipped_mcp_tools: 连上了的MCP Server跳过的工具，原样写入握手结果。

    Returns:
        握手候选；或一条已编码的错误Response：`already_initialized`、`invalid_params`、
        `unsupported_protocol_version`。

    步骤：
    1. 连接已经握手过：返回`already_initialized`（-32600）。
    2. 按`InitializeParams`校验参数：失败时返回`invalid_params`（-32602），`path`为第一个出错
       字段的位置。
    3. 协议版本不是`AGENT_PROTOCOL_VERSION`：返回`unsupported_protocol_version`（-32602）。
    4. 协商生效上限（`_negotiate_limits`）与生效的预览流（`_enabled_previews`），组成握手结果。
       候选由调用方做出站检查，检查通过之后才写入连接状态。
    """
    if not is_new:
        return error_frame(request.id, -32600, "already_initialized", "连接已经执行初始化")
    try:
        params = validate_protocol_input(InitializeParams, request.params)
    except (ValidationError, TypeError, ValueError) as error:
        return error_frame(
            request.id,
            -32602,
            "invalid_params",
            "initialize参数无效",
            path=validation_path(error) if isinstance(error, ValidationError) else (),
        )
    if params.protocol_version != AGENT_PROTOCOL_VERSION:
        return error_frame(
            request.id,
            -32602,
            "unsupported_protocol_version",
            "不支持的Agent Protocol版本",
            path=("protocolVersion",),
        )
    effective = _negotiate_limits(limits, params.limits)
    previews = _enabled_previews(params.capabilities)
    result = InitializeResult(
        server_info=ServerInfo(version=version),
        capabilities=ServerCapabilities(
            methods=methods,
            artifact_pages=artifact_pages,
            item_deltas=params.capabilities.item_deltas,
            reasoning_deltas=previews.reasoning,
            generation_progress=previews.progress,
        ),
        limits=effective,
        unavailable_mcp_servers=unavailable_mcp_servers,
        skipped_mcp_tools=skipped_mcp_tools,
    )
    return PreparedInitialization(
        frame=encode(
            JsonRpcSuccessResponse(
                id=request.id, result=result.model_dump(mode="json", by_alias=True)
            )
        ),
        client_instance_id=params.client_instance_id,
        item_deltas_enabled=params.capabilities.item_deltas,
        limits=effective,
        previews=previews,
    )


def _negotiate_limits(server: ProtocolLimits, client: ProtocolLimits) -> ProtocolLimits:
    """协商生效上限：每一项取服务端上限与客户端所提上限中较小的那个。

    Args:
        server: 服务端自己的上限。
        client: 客户端在`initialize`里提出的上限（省略时是协议默认值）。

    Returns:
        逐字段取较小值后的生效上限。
    """
    return ProtocolLimits(
        max_message_bytes=min(server.max_message_bytes, client.max_message_bytes),
        max_pending_requests=min(server.max_pending_requests, client.max_pending_requests),
        max_outbound_messages=min(server.max_outbound_messages, client.max_outbound_messages),
        max_replay_events=min(server.max_replay_events, client.max_replay_events),
    )


def _enabled_previews(requested: ClientCapabilities) -> PreviewStreams:
    """计算客户端请求并且可以生效的预览流。

    思考预览与生成进度都复用正文Delta通道，只有客户端同时开启`item_deltas`才生效。

    Args:
        requested: 客户端在`initialize`里声明的能力。

    Returns:
        `reasoning`为`item_deltas`与`reasoning_deltas`都为真；
        `progress`为`item_deltas`与`generation_progress`都为真。
    """
    return PreviewStreams(
        reasoning=requested.item_deltas and requested.reasoning_deltas,
        progress=requested.item_deltas and requested.generation_progress,
    )
