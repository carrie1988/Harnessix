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
    """作为`json.loads`的`parse_constant`回调，拒绝`NaN`、`Infinity`、`-Infinity`：
    它们不是合法JSON，
    Python的解析器默认却会接受。

    Args:
        value: 解析器遇到的常量文本。

    Raises:
        ValueError: 总是抛出；`_decode_response`把它转成`invalid_response`。
    """
    raise ValueError(f"不支持的JSON常量：{value}")


def _reject_response_duplicate_pairs(
    pairs: list[tuple[str, JsonValue]],
) -> dict[str, JsonValue]:
    """作为`json.loads`的`object_pairs_hook`回调，拒绝含重复字段的对象：默认解析取最后一个值，
    重复字段可以让两端对同一帧理解不同。

    Args:
        pairs: 解析器按出现顺序给出的一个对象的全部（字段名，值）对。

    Returns:
        由这些字段构成的字典，字段顺序与原文一致。

    Raises:
        ValueError: 同一字段名出现两次及以上。
    """
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON对象包含重复字段")
        result[key] = value
    return result


def _validate_response_json_budget(value: JsonValue, *, depth: int = 1) -> None:
    """递归核对已解析JSON值的嵌套深度与集合大小；越界时抛`ValueError`。

    服务端的应答同样不可信：先限定规模，再交给合同校验。嵌套不超过64层；对象字段数、
    单个字段名的长度（Unicode字符数）与数组长度都不超过`MAX_PROTOCOL_COLLECTION`。

    Args:
        value: `json.loads`的解析结果或其中的一个子值。
        depth: `value`所在的层数，顶层是1；递归时由本函数加1传入。

    Raises:
        ValueError: 任一项越界。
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

    Args:
        frame: 服务端发回的一行字节。
        max_message_bytes: 允许的最大字节数（含行尾换行）；握手后取协商值。

    Returns:
        成功Response或失败Response。

    Raises:
        AgentSDKError: `invalid_response`——帧为空或超长、不是UTF-8、含多行、
            不是恰好带有`result`或`error`之一的JSON对象（含重复字段、非有限数值、嵌套或集合越界），
            或不符合Envelope合同。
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
    """把一帧解码成UTF-8文本，并确认它非空、不超长且只有一行（行尾的回车与换行可有可无）。

    Args:
        frame: 服务端发回的一行字节。
        max_message_bytes: 允许的最大字节数。

    Returns:
        解码后的文本（保留行尾换行）。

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

    值必须是恰好带有`result`或`error`之一的对象；先重新序列化成规范JSON，
    再按对应合同严格解析（不接受未知字段）。

    Args:
        value: 已解析的JSON值。

    Returns:
        有`result`时为成功Response，有`error`时为失败Response。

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
    """取第一处校验失败的字段位置，只保留字段名与下标；不带输入值，避免把服务端数据写进错误。

    Args:
        error: 结果合同校验失败时的错误。

    Returns:
        第一处错误的位置（字段名字符串与整数下标，布尔值被去掉）；没有错误详情时为空元组。
    """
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
    """按结果合同校验`result`：忽略合同里没有的字段，
    已知字段严格校验（见`validate_server_output`），
    使旧SDK能读取新服务端增加了可选字段的结果。

    Args:
        model: 方法的结果合同类型。
        value: 成功Response里的`result`值。

    Returns:
        校验后的结果合同对象。

    Raises:
        AgentSDKError: `invalid_result`——结果不符合合同（`path`指出第一处出错的字段）或无法按协议解
            析。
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
