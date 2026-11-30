"""Chat流及终态失败：内部封闭原因与原尝试账本的低敏投影，不保存响应正文。

`_chat_stream`与传输层在线上数据不符合协议时抛出带封闭原因的`ChatProtocolError`；`openai_chat`把
失败归类后，用`diagnostic_failure`把原因写进尝试结束事件的失败消息（`chat_protocol/v1:<原因>`或
`chat_transport/v1:<原因>`）。诊断只来自封闭枚举，不含服务端返回的任何文本，错误码、类别与是否
可重试保持原样。
"""

from __future__ import annotations

from enum import StrEnum

import httpx
from openai import APIConnectionError, APIError, APIStatusError

from harnessix.domain.usage import ModelAttemptFinished
from harnessix.models._bounded_http import InvalidWireData


# Chat流协议错误的封闭原因；写入尝试失败消息作诊断（chat_protocol/v1:<原因>），不携带服务端原文。
class ChatProtocolReason(StrEnum):
    # SSE帧的事件名不是空、`message`或`error`（`_chat_stream.validate_frame`）。
    FRAME_EVENT_UNSUPPORTED = "frame_event_unsupported"
    # SSE帧的数据不符合`ChatCompletionChunk`的严格Schema（`validate_frame`）。
    FRAME_SCHEMA_INVALID = "frame_schema_invalid"
    # 后续分片的响应ID或模型名与第一个分片不同。
    RESPONSE_IDENTITY_CHANGED = "response_identity_changed"
    # 已接受用量之后又收到分片；用量必须是最后一个分片。
    CHUNK_AFTER_USAGE = "chunk_after_usage"
    # 分片的`service_tier`与已知的计费元数据冲突（`merge_billing`拒绝）。
    BILLING_METADATA_INVALID = "billing_metadata_invalid"
    # 用量出现在`finish_reason`之前，计数为负，总数不等于输入加输出，或带choice的分片在
    # `finish_reason`之后带用量。
    USAGE_SHAPE_OR_ORDER_INVALID = "usage_shape_or_order_invalid"
    # 用量明细（缓存读写、推理Token）不满足`UsageObservation`的约束。
    USAGE_DETAILS_INVALID = "usage_details_invalid"
    # 分片不是恰好一个`index`为 0 的choice，或在`finish_reason`之后仍有带choice的分片。
    CHOICE_SHAPE_OR_ORDER_INVALID = "choice_shape_or_order_invalid"
    # 增量的角色既不是空也不是`assistant`，或带旧式的`function_call`。
    MESSAGE_TYPE_UNSUPPORTED = "message_type_unsupported"
    # 工具调用的`index`为负，或不小于`Budget.max_tool_calls_per_step`。
    TOOL_INDEX_LIMIT_EXCEEDED = "tool_index_limit_exceeded"
    # 端点能力不允许并行工具调用，响应里却出现第二个调用。
    PARALLEL_TOOL_CALLS_DISABLED = "parallel_tool_calls_disabled"
    # 同一`index`的调用ID在给出非空值之后又变成另一个非空值。
    TOOL_ID_CHANGED = "tool_id_changed"
    # 同一`index`的工具名在给出非空值之后又变成另一个非空值。
    TOOL_NAME_CHANGED = "tool_name_changed"
    # 正文与工具参数的Unicode字符数合计超过`Budget.max_output_chars`。
    OUTPUT_CHAR_LIMIT_EXCEEDED = "output_char_limit_exceeded"
    # 工具调用ID超过 256 个字符。
    TOOL_ID_LIMIT_EXCEEDED = "tool_id_limit_exceeded"
    # 流结束时没有见到`[DONE]`，或还没有收到`finish_reason`或用量。
    COMPLETION_INCOMPLETE = "completion_incomplete"
    # `finish_reason`不是`stop`、`tool_calls`、`length`或`content_filter`。
    FINISH_REASON_UNSUPPORTED = "finish_reason_unsupported"
    # 以`stop`结束却有工具调用，或以`tool_calls`结束却没有工具调用。
    FINISH_TOOL_MISMATCH = "finish_tool_mismatch"
    # 工具调用的`index`不是从 0 起连续编号（开启参数修复时不检查）。
    TOOL_INDEX_GAP = "tool_index_gap"
    # 响应结束时某个工具调用没有ID。
    TOOL_ID_MISSING = "tool_id_missing"
    # 两个工具调用的ID相同。
    TOOL_ID_DUPLICATE = "tool_id_duplicate"
    # 0.10.0b26起不再产生：没有可用名称的调用只拒绝该次调用（ADR 0157）；历史记录里仍有这个原因。
    TOOL_NAME_UNKNOWN = "tool_name_unknown"
    # 工具调用的类型不是`function`，或到响应结束时仍没有类型。
    TOOL_TYPE_INVALID = "tool_type_invalid"


class ChatProtocolError(InvalidWireData):
    """固定异常正文及准确Enum类型；供应商文本不能充当诊断原因。

    `_chat_stream`在分片不符合协议时抛出；它是`InvalidWireData`的子类，`openai_chat`据此把失败归为
    不可重试的`invalid_provider_output`，并用`reason`写诊断。
    """

    def __init__(self, reason: ChatProtocolReason) -> None:
        """记下封闭原因；异常正文固定为“Chat终态不符合协议”。

        Args:
            reason: 协议错误的原因，必须恰好是`ChatProtocolReason`的成员（子类或字符串都不行）。

        Raises:
            ValueError: `reason`的类型不是`ChatProtocolReason`。
        """
        if type(reason) is not ChatProtocolReason:
            raise ValueError("Chat协议诊断原因类型无效")
        super().__init__("Chat终态不符合协议")
        self._reason = reason

    @property
    def reason(self) -> ChatProtocolReason:
        """协议错误的封闭原因。"""
        return self._reason


# Chat传输失败的封闭原因（chat_transport/v1:<原因>），只由异常类型或408/409状态得出。
class ChatTransportReason(StrEnum):
    # `httpx.ConnectTimeout`：建立TCP连接或TLS握手超时。
    HTTPX_CONNECT_TIMEOUT = "httpx_connect_timeout"
    # `httpx.ReadTimeout`：读取超时，包括`StreamSilence`判定的流式静默超时。
    HTTPX_READ_TIMEOUT = "httpx_read_timeout"
    # `httpx.WriteTimeout`：发送请求体超时。
    HTTPX_WRITE_TIMEOUT = "httpx_write_timeout"
    # `httpx.PoolTimeout`：等待连接池空闲连接超时。
    HTTPX_POOL_TIMEOUT = "httpx_pool_timeout"
    # `httpx.ConnectError`：连接没有建立。
    HTTPX_CONNECT_FAILURE = "httpx_connect_failure"
    # `httpx.ReadError`：读取响应时连接出错。
    HTTPX_READ_FAILURE = "httpx_read_failure"
    # `httpx.WriteError`：发送请求时连接出错。
    HTTPX_WRITE_FAILURE = "httpx_write_failure"
    # `httpx.ProxyError`：经代理连接失败。
    HTTPX_PROXY_FAILURE = "httpx_proxy_failure"
    # `httpx.ProtocolError`及其子类`LocalProtocolError`、`RemoteProtocolError`：HTTP协议错误。
    HTTPX_PROTOCOL_FAILURE = "httpx_protocol_failure"
    # 异常恰好是内置`TimeoutError`：可能是总期限，也可能是底层超时，类型不足以区分来源。
    TIMEOUT_ORIGIN_UNKNOWN = "timeout_origin_unknown"
    # 服务端返回HTTP 408。
    HTTP_STATUS_408 = "http_status_408"
    # 服务端返回HTTP 409。
    HTTP_STATUS_409 = "http_status_409"


# httpx异常的精确类型到传输失败原因的映射；按`type(异常)`查找，未列出的子类不匹配，诊断保持原样。
_HTTPX_TRANSPORT_REASONS = {
    httpx.ConnectTimeout: ChatTransportReason.HTTPX_CONNECT_TIMEOUT,
    httpx.ReadTimeout: ChatTransportReason.HTTPX_READ_TIMEOUT,
    httpx.WriteTimeout: ChatTransportReason.HTTPX_WRITE_TIMEOUT,
    httpx.PoolTimeout: ChatTransportReason.HTTPX_POOL_TIMEOUT,
    httpx.ConnectError: ChatTransportReason.HTTPX_CONNECT_FAILURE,
    httpx.ReadError: ChatTransportReason.HTTPX_READ_FAILURE,
    httpx.WriteError: ChatTransportReason.HTTPX_WRITE_FAILURE,
    httpx.ProxyError: ChatTransportReason.HTTPX_PROXY_FAILURE,
    httpx.ProtocolError: ChatTransportReason.HTTPX_PROTOCOL_FAILURE,
    httpx.LocalProtocolError: ChatTransportReason.HTTPX_PROTOCOL_FAILURE,
    httpx.RemoteProtocolError: ChatTransportReason.HTTPX_PROTOCOL_FAILURE,
}


def _transport_reason(error: Exception) -> ChatTransportReason | None:
    """从异常类型（只看一层cause）或408/409状态得出传输失败原因；无法确定时返回None。

    流程：
    1. 带HTTP状态的SDK错误：状态码必须是整数且与响应对象上的状态一致，408/409给出对应原因，
       其余状态返回None；
    2. 异常恰好是内置`TimeoutError`时给出`TIMEOUT_ORIGIN_UNKNOWN`；
    3. 其余情况取SDK连接错误的直接cause（或异常本身），按`_HTTPX_TRANSPORT_REASONS`精确匹配。

    Args:
        error: 一次流式尝试抛出的异常，已被归类为`transport`失败。

    Returns:
        传输失败原因；无法确定时为None（调用方保留原失败消息）。
    """
    if isinstance(error, APIStatusError):
        status = error.status_code
        if type(status) is not int or status != error.response.status_code:
            return None
        return {
            408: ChatTransportReason.HTTP_STATUS_408,
            409: ChatTransportReason.HTTP_STATUS_409,
        }.get(status)
    # 仅类型不能区分asyncio期限和底层TimeoutError；不据此推断来源。
    if type(error) is TimeoutError:
        return ChatTransportReason.TIMEOUT_ORIGIN_UNKNOWN
    cause = error.__cause__ if isinstance(error, APIConnectionError) else error
    # 只读取一层cause和已知原生类型；不追溯OS异常、上下文或供应商自由文本。
    if not isinstance(cause, httpx.TransportError):
        return None
    return _HTTPX_TRANSPORT_REASONS.get(type(cause))


def diagnostic_failure(error: Exception, attempt: ModelAttemptFinished) -> ModelAttemptFinished:
    """只细化原失败消息；保持原code、类别、重试和尝试身份。

    流程：
    1. 尝试没有失败时原样返回；
    2. 失败码是`provider_invalid_provider_output`时，取SDK错误的cause（或异常本身），只有它恰好是
       `ChatProtocolError`才写`chat_protocol/v1:<原因>`；
    3. 失败码是`provider_transport`时，按`_transport_reason`写`chat_transport/v1:<原因>`；
    4. 其余失败码、或无法确定原因时原样返回。
    诊断写成“Provider 返回结构化失败；<诊断>”替换原消息。

    Args:
        error: 这次尝试抛出的异常。
        attempt: 按失败分类构造的尝试结束事件（`_provider_io.finish_attempt`）。

    Returns:
        消息带诊断的尝试结束事件；不需要或无法细化时就是`attempt`本身。
    """
    if attempt.error is None:
        return attempt
    if attempt.error.code == "provider_invalid_provider_output":
        cause = error.__cause__ if isinstance(error, APIError) else error
        if type(cause) is not ChatProtocolError or type(cause.reason) is not ChatProtocolReason:
            return attempt
        diagnostic = f"chat_protocol/v1:{cause.reason.value}"
    elif attempt.error.code == "provider_transport":
        reason = _transport_reason(error)
        if reason is None:
            return attempt
        diagnostic = f"chat_transport/v1:{reason.value}"
    else:
        return attempt
    failure = attempt.error.model_copy(update={"message": f"Provider 返回结构化失败；{diagnostic}"})
    return attempt.model_copy(update={"error": failure})
