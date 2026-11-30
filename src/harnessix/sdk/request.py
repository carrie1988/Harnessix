"""Agent SDK出站帧、协商前置门禁与Response关联。"""

from __future__ import annotations

import json
from typing import Protocol

from pydantic import JsonValue

from harnessix.protocol.contracts import (
    InitializeResult,
    JsonRpcErrorResponse,
    JsonRpcRequest,
    ProtocolLimits,
    ProtocolModel,
)
from harnessix.sdk.errors import AgentSDKError
from harnessix.sdk.response import _decode_response


class _ExchangeTransport(Protocol):
    """`exchange_agent_request`对Transport的最小要求（见`AgentTransport.exchange`）。"""

    async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
        """发送一条请求帧并返回收到的Response帧。

        Args:
            frame: 一条JSON-RPC请求帧。

        Returns:
            收到的Response帧；`exchange_agent_request`要求恰好一条。
        """
        ...


def _frame(message: ProtocolModel) -> bytes:
    """把一条协议消息编码成一行UTF-8 JSON：camelCase字段、紧凑分隔、不转义非ASCII、以换行结尾。

    Args:
        message: 要发出的请求或通知合同对象。

    Returns:
        以`\n`结尾的一行UTF-8字节。

    Raises:
        ValueError: 消息里含有非有限浮点数。
    """
    return (
        json.dumps(
            message.model_dump(mode="json", by_alias=True),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


def require_replay_limit(initialized: InitializeResult | None, limit: int) -> None:
    """核对事件页长：握手之后，请求的事件条数不得超过协商的`max_replay_events`；握手之前不核对。

    Args:
        initialized: 握手结果；`None`表示尚未握手。
        limit: 调用方请求的页长。

    Raises:
        AgentSDKError: `negotiated_limit_exceeded`——`limit`超过协商上限；请求不会发出。
    """
    if initialized is not None and limit > initialized.limits.max_replay_events:
        raise AgentSDKError(
            "negotiated_limit_exceeded",
            "请求Replay数量超过协商上限",
        )


async def exchange_agent_request(
    transport: _ExchangeTransport,
    method: str,
    params: dict[str, JsonValue],
    request_id: int,
    initialized: InitializeResult | None,
) -> JsonValue:
    """发出一条请求并返回它的`result`；写入Transport之前先按握手结果核对。

    Args:
        transport: 用来交换这条请求的Transport。
        method: 协议方法名。
        params: 线上形状（camelCase）的参数。
        request_id: 这条请求的JSON-RPC id，同一连接上不能与未结束的请求重复。
        initialized: 握手结果；握手之前（发送`initialize`时）为`None`，此时不核对方法，
            消息字节上限取协议默认值。

    Returns:
        成功Response里的`result`，尚未按结果合同校验。

    Raises:
        AgentSDKError: `method_not_negotiated`——方法不在握手结果的`methods`里；
            `negotiated_limit_exceeded`——请求帧超过协商的消息字节上限（两者都不会发出请求）；
            `invalid_response`——没有收到恰好一条Response、Response不合协议或id不符；
            服务端返回错误时，`code`、`retryable`与`path`取自错误Response。
    """

    # 发送前的两项协商核对：方法已协商，请求帧不超过消息字节上限。任一不满足都不发出请求。
    _require_negotiated_method(method, initialized)
    frame = _frame(JsonRpcRequest(id=request_id, method=method, params=params))
    message_limit = _message_limit(initialized)
    if len(frame) > message_limit:
        raise AgentSDKError("negotiated_limit_exceeded", "Request超过协商消息字节上限")
    # 收到后核对：恰好一条Response，Envelope合法，id与请求相同；错误Response转成`AgentSDKError`。
    responses = await transport.exchange(frame)
    if len(responses) != 1:
        raise AgentSDKError("invalid_response", "Request未收到唯一Response")
    response = _decode_response(responses[0], max_message_bytes=message_limit)
    if response.id != request_id:
        raise AgentSDKError("invalid_response", "Response身份不匹配")
    if isinstance(response, JsonRpcErrorResponse):
        error = response.error
        raise AgentSDKError(
            error.data.code,
            error.message,
            retryable=error.data.retryable,
            path=error.data.path,
        )
    return response.result


def _require_negotiated_method(method: str, initialized: InitializeResult | None) -> None:
    """要求方法在握手结果的`methods`里；`initialize`本身与握手之前的请求不核对。

    Args:
        method: 要发送的方法名。
        initialized: 握手结果；`None`表示尚未握手。

    Raises:
        AgentSDKError: `method_not_negotiated`。
    """
    if (
        method != "initialize"
        and initialized is not None
        and method not in initialized.capabilities.methods
    ):
        raise AgentSDKError("method_not_negotiated", "App Server未协商当前方法")


def _message_limit(initialized: InitializeResult | None) -> int:
    """返回一帧允许的最大字节数：握手之后取协商值，握手之前取协议默认值（1 MiB）。

    Args:
        initialized: 握手结果；`None`表示尚未握手。

    Returns:
        消息字节上限。
    """
    if initialized is None:
        return ProtocolLimits().max_message_bytes
    return initialized.limits.max_message_bytes
