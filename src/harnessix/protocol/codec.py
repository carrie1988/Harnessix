"""公共Agent Protocol：把客户端发来的一行字节严格解码为JSON-RPC Request或Notification。

入站帧不可信：长度、UTF-8、单行、重复字段、非有限数值、嵌套深度与集合大小都在这里先行拒绝，
之后才交给Envelope合同校验。失败一律转成只带固定文案的`ProtocolDecodeError`，不回显原始输入。

本模块不负责：方法参数的校验（见`contracts`与App Server的分派）、公开数据保护、出站编码。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import JsonValue, ValidationError

from harnessix.protocol.contracts import (
    MAX_PROTOCOL_COLLECTION,
    JsonRpcNotification,
    JsonRpcRequest,
)

# 未握手时一帧的字节上限（1 MiB），与`ProtocolLimits.max_message_bytes`的默认值相同；
# 握手后由调用方传入协商值。
DEFAULT_MAX_MESSAGE_BYTES = 1_048_576
# JSON值的最大嵌套层数；更深的输入在合同校验之前拒绝，避免校验阶段的深递归。
MAX_JSON_DEPTH = 64


@dataclass(frozen=True, slots=True)
class ProtocolDecodeError(ValueError):
    """可安全映射为JSON-RPC错误的入站帧失败。

    Attributes:
        rpc_code: JSON-RPC错误码：-32700（无法解析）或-32600（不是合法请求）。
        code: 稳定的机器可读标识：`parse_error`或`invalid_request`。
        message: 固定的公开文案，不含原始帧的任何内容。
    """

    rpc_code: int
    code: str
    message: str

    def __str__(self) -> str:
        return self.message


def _reject_constant(value: str) -> None:
    """拒绝`NaN`、`Infinity`、`-Infinity`：它们不是合法JSON，Python的解析器默认却会接受。"""
    raise ValueError(f"不支持的JSON常量：{value}")


def _reject_duplicate_pairs(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    """拒绝含重复字段的对象：默认解析取最后一个值，两端可能对同一帧得出不同的理解。"""
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON对象包含重复字段")
        result[key] = value
    return result


def _bounded_json(value: JsonValue, *, depth: int = 1) -> None:
    """递归核对已解析JSON值的嵌套深度与集合大小；越界时抛`ValueError`。

    嵌套不超过`MAX_JSON_DEPTH`；对象字段数、字段名长度与数组长度都不超过`MAX_PROTOCOL_COLLECTION`。
    """
    if depth > MAX_JSON_DEPTH:
        raise ValueError("JSON递归深度超过限制")
    if isinstance(value, dict):
        if len(value) > MAX_PROTOCOL_COLLECTION:
            raise ValueError("JSON对象字段数量超过限制")
        for key, child in value.items():
            if len(key) > MAX_PROTOCOL_COLLECTION:
                raise ValueError("JSON对象字段名超过限制")
            _bounded_json(child, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > MAX_PROTOCOL_COLLECTION:
            raise ValueError("JSON数组长度超过限制")
        for child in value:
            _bounded_json(child, depth=depth + 1)


def decode_client_frame(
    frame: bytes,
    *,
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
) -> JsonRpcRequest | JsonRpcNotification:
    """把一条入站帧解码为Request（带`id`）或Notification（不带`id`）。

    只校验JSON-RPC Envelope；`params`保持为原始JSON对象，由方法分派按各自的参数合同校验。
    协议不开放JSON-RPC Batch：顶层不是对象的帧被拒绝。

    Args:
        frame: 一行UTF-8 JSON，行尾换行可有可无；中间不得再有换行。
        max_message_bytes: 这一帧允许的最大字节数，握手后传入协商值。

    Returns:
        通过Envelope校验的`JsonRpcRequest`或`JsonRpcNotification`。

    Raises:
        ProtocolDecodeError: `rpc_code=-32600`（`invalid_request`）——帧为空或超长、含多行、
            顶层不是对象、Envelope不符合合同；`rpc_code=-32700`（`parse_error`）——不是有效UTF-8，
            或JSON无法解析（含重复字段、非有限数值、嵌套或集合大小越界）。
    """

    if not frame or len(frame) > max_message_bytes:
        raise ProtocolDecodeError(-32600, "invalid_request", "协议帧长度无效")
    try:
        text = frame.decode("utf-8")
    except UnicodeDecodeError:
        raise ProtocolDecodeError(-32700, "parse_error", "协议帧不是有效UTF-8") from None
    if "\n" in text.rstrip("\r\n") or not text.strip():
        raise ProtocolDecodeError(-32600, "invalid_request", "一帧只能包含一个JSON对象")
    try:
        value = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_constant,
        )
        _bounded_json(value)
    except (json.JSONDecodeError, RecursionError, ValueError):
        raise ProtocolDecodeError(-32700, "parse_error", "JSON解析失败") from None
    if not isinstance(value, Mapping):
        raise ProtocolDecodeError(-32600, "invalid_request", "JSON-RPC Batch未开放")
    try:
        if "id" in value:
            return JsonRpcRequest.model_validate(value)
        return JsonRpcNotification.model_validate(value)
    except ValidationError:
        raise ProtocolDecodeError(-32600, "invalid_request", "JSON-RPC Envelope无效") from None
