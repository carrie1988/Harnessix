"""原JSON-RPC封套准入和出站字节保护；固定控制错误不回显未检查字段。"""

from __future__ import annotations

import json

from harnessix.agent.input_publication import INPUT_FAILURE_CODES
from harnessix.agent.runtime import AgentRuntime
from harnessix.domain.errors import KernelError
from harnessix.protocol.codec import ProtocolDecodeError, decode_client_frame
from harnessix.protocol.contracts import (
    JsonRpcError,
    JsonRpcErrorData,
    JsonRpcErrorResponse,
    JsonRpcId,
    JsonRpcNotification,
    JsonRpcRequest,
    ProtocolModel,
)

# 出站保护失败时可以原样告诉客户端的错误码；其余失败一律报public_output_protection_failed。
OUTPUT_FAILURE_CODES = frozenset(
    {
        "public_output_secret_leak",
        "public_output_secret_unavailable",
        "public_output_limit",
        "public_output_timeout",
        "public_output_protection_failed",
    }
)


def encode(message: ProtocolModel) -> bytes:
    """按既有UTF8与单行合同编码原DTO，不替换身份、字段或正文。"""
    return (
        json.dumps(
            message.model_dump(mode="json", by_alias=True),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


def error_frame(
    request_id: JsonRpcId | None,
    rpc_code: int,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    path: tuple[str | int, ...] = (),
) -> bytes:
    """构造既有错误封套；动态错误必须通过出站保护，控制失败使用固定字段。"""
    return encode(
        JsonRpcErrorResponse(
            id=request_id,
            error=JsonRpcError(
                code=rpc_code,
                message=message,
                data=JsonRpcErrorData(code=code, retryable=retryable, path=path),
            ),
        )
    )


async def admit_message(
    runtime: AgentRuntime, message: JsonRpcRequest | JsonRpcNotification
) -> tuple[bytes, ...] | None:
    """让一条已解码的入站消息通过公开数据保护：先单独检查请求id，再检查完整Envelope。

    id先行检查，是为了在Envelope被拒绝时仍能用一个已确认安全的id回应；id本身没有通过时回应的
    id为null。

    Returns:
        `None`表示放行；否则是代替正常处理要发回的帧——通知被拒绝时为空元组（不回应），
        请求被拒绝时是一条错误Response。
    """
    checked_id: JsonRpcId | None = None
    try:
        if isinstance(message, JsonRpcRequest):
            await runtime.validate_public_input({"id": message.id})
            checked_id = message.id
        await runtime.validate_public_input(message.model_dump(mode="json", by_alias=True))
    except KernelError as error:
        if isinstance(message, JsonRpcNotification):
            return ()
        code = (
            error.code
            if error.code in INPUT_FAILURE_CODES.values()
            else "public_input_protection_failed"
        )
        return (error_frame(checked_id, -32010, code, "协议输入未通过公开数据保护校验"),)
    return None


async def publish_frame(
    runtime: AgentRuntime, frame: bytes, checked_id: JsonRpcId, *, max_message_bytes: int
) -> tuple[bytes, bool]:
    """在写出之前检查一条已编码的Response：字节上限与公开数据保护。

    Args:
        runtime: 提供公开数据保护的Agent Runtime。
        frame: 待发出的Response的完整字节。
        checked_id: 已通过入站检查的请求id，用在替换的错误Response里。
        max_message_bytes: 本连接协商的消息字节上限。

    Returns:
        （实际应发出的帧，原帧是否被放行）。原帧超长（`response_too_large`）或未通过保护时，
        返回一条只含固定文案的错误Response与`False`。
    """
    if len(frame) > max_message_bytes:
        return error_frame(
            checked_id,
            -32010,
            "response_too_large",
            "响应超过协商字节上限，请减少分页条数或读取Artifact分页",
        ), False
    try:
        await runtime.validate_public_frame(frame)
    except KernelError as error:
        code = (
            error.code if error.code in OUTPUT_FAILURE_CODES else "public_output_protection_failed"
        )
        return error_frame(checked_id, -32010, code, "协议输出未通过公开数据保护校验"), False
    return frame, True


def closing_response(frame: bytes, *, max_message_bytes: int) -> tuple[bytes, ...]:
    """连接正在关闭时对一帧的固定回应：合法通知不回应，其余一律回`server_closing`。

    这时不再做公开数据保护与业务处理，所以回应的id固定为null，不回显帧里的任何内容。
    """
    try:
        message = decode_client_frame(frame, max_message_bytes=max_message_bytes)
        if isinstance(message, JsonRpcNotification):
            return ()
    except ProtocolDecodeError:
        pass
    return (error_frame(None, -32015, "server_closing", "服务端正在关闭"),)
