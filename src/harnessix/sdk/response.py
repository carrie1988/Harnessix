"""严格解码不可信Agent Protocol Response并归一Result校验错误。"""

from __future__ import annotations

import json

from pydantic import JsonValue, ValidationError

from harnessix.protocol.contracts import (
    MAX_PROTOCOL_COLLECTION,
    JsonRpcErrorResponse,
    JsonRpcSuccessResponse,
    ProtocolModel,
    validate_server_output,
)
from harnessix.sdk.errors import AgentSDKError

# Response里JSON值的最大嵌套层数，与服务端解码入站帧时的上限相同。
_MAX_RESPONSE_JSON_DEPTH = 64


def _reject_response_constant(value: str) -> None:
    """拒绝`NaN`、`Infinity`、`-Infinity`：它们不是合法JSON，Python的解析器默认却会接受。"""
    raise ValueError(f"不支持的JSON常量：{value}")


def _reject_response_duplicate_pairs(
    pairs: list[tuple[str, JsonValue]],
) -> dict[str, JsonValue]:
    """拒绝含重复字段的对象：默认解析取最后一个值，重复字段可以让两端对同一帧理解不同。"""
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON对象包含重复字段")
        result[key] = value
    return result


def _validate_response_json_budget(value: JsonValue, *, depth: int = 1) -> None:
    """递归核对已解析JSON值的嵌套深度与集合大小；越界时抛`ValueError`。

    服务端的应答同样不可信：先限定规模，再交给合同校验。
    """
    if depth > _MAX_RESPONSE_JSON_DEPTH:
        raise ValueError("JSON递归深度超过限制")
    if isinstance(value, dict):
        if len(value) > MAX_PROTOCOL_COLLECTION:
            raise ValueError("JSON对象字段数量超过限制")
        for key, child in value.items():
            if len(key) > MAX_PROTOCOL_COLLECTION:
                raise ValueError("JSON对象字段名超过限制")
            _validate_response_json_budget(child, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > MAX_PROTOCOL_COLLECTION:
            raise ValueError("JSON数组长度超过限制")
        for child in value:
            _validate_response_json_budget(child, depth=depth + 1)


def _decode_response(
    frame: bytes,
    *,
    max_message_bytes: int,
) -> JsonRpcSuccessResponse | JsonRpcErrorResponse:
    """把服务端发回的一帧严格解码成成功或失败Response。

    只校验Envelope；成功Response的`result`由`_validate_result`按各方法的结果合同再校验。

    Raises:
        AgentSDKError: `invalid_response`——帧为空或超长、不是UTF-8、含多行、不是恰好带有
            `result`或`error`之一的JSON对象，或不符合Envelope合同。
    """

    text = _single_line_text(frame, max_message_bytes=max_message_bytes)
    try:
        value = json.loads(
            text,
            object_pairs_hook=_reject_response_duplicate_pairs,
            parse_constant=_reject_response_constant,
        )
        _validate_response_json_budget(value)
        return _parse_envelope(value)
    except (json.JSONDecodeError, RecursionError, ValidationError, ValueError):
        raise AgentSDKError("invalid_response", "App Server Response不符合协议合同") from None


def _single_line_text(frame: bytes, *, max_message_bytes: int) -> str:
    """把一帧解码成UTF-8文本，并确认它非空、不超长且只有一行（行尾的换行可有可无）。

    Raises:
        AgentSDKError: `invalid_response`，任何一项不满足。
    """
    if not frame or len(frame) > max_message_bytes:
        raise AgentSDKError("invalid_response", "App Server Response长度无效")
    try:
        text = frame.decode("utf-8")
    except UnicodeDecodeError:
        raise AgentSDKError("invalid_response", "App Server Response不是有效UTF-8") from None
    if "\n" in text.rstrip("\r\n") or not text.strip():
        raise AgentSDKError("invalid_response", "App Server Response不是单个JSON对象")
    return text


def _parse_envelope(value: JsonValue) -> JsonRpcSuccessResponse | JsonRpcErrorResponse:
    """把已解析、已限定规模的JSON值按Envelope合同解析成成功或失败Response。

    值必须是恰好带有`result`或`error`之一的对象；先重新序列化成规范JSON，再按对应合同解析。

    Raises:
        ValueError: 不是对象，或`result`与`error`同时出现、都不出现。
        ValidationError: 不符合Envelope合同。
    """
    if not isinstance(value, dict):
        raise ValueError("Response不是JSON对象")
    has_result = "result" in value
    has_error = "error" in value
    if has_result == has_error:
        raise ValueError("Response必须且只能包含result或error")
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    if has_result:
        return JsonRpcSuccessResponse.model_validate_json(encoded)
    return JsonRpcErrorResponse.model_validate_json(encoded)


def _result_validation_path(error: ValidationError) -> tuple[str | int, ...]:
    """取第一处校验失败的字段位置，只保留字段名与下标；不带输入值，避免把服务端数据写进错误。"""
    details = error.errors(include_url=False, include_context=False, include_input=False)
    if not details:
        return ()
    return tuple(
        part
        for part in details[0].get("loc", ())
        if isinstance(part, str) or isinstance(part, int) and not isinstance(part, bool)
    )


def _validate_result[ProtocolOutput: ProtocolModel](
    model: type[ProtocolOutput], value: object
) -> ProtocolOutput:
    """按结果合同校验`result`：忽略合同里没有的字段，已知字段严格校验。

    Raises:
        AgentSDKError: `invalid_result`——结果不符合合同（`path`指出第一处出错的字段）或无法
            按协议解析。
    """

    try:
        return validate_server_output(model, value)
    except ValidationError as error:
        raise AgentSDKError(
            "invalid_result",
            "App Server Result不符合协议合同",
            path=_result_validation_path(error),
        ) from None
    except (TypeError, ValueError):
        raise AgentSDKError("invalid_result", "App Server Result无法按协议解析") from None
