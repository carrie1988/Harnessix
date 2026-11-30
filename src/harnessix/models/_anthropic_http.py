"""Anthropic响应的传输层校验：在SDK解析之前限制响应大小，并逐帧严格校验SSE事件。

与Chat的`BoundedTransport`作用相同，区别是基于`httpx2`，且每个响应都按`MessageFrames`逐帧校验：
SDK会忽略未知的SSE事件、在解析时补写`type`并把布尔用量转成整数，这些信息必须在SDK之前检查。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import httpx2

from harnessix.models._anthropic_stream import validate_event
from harnessix.models._bounded_http import TRANSFER_ACTIVITY, BoundedStream, InvalidWireData
from harnessix.models._json import strict_json
from harnessix.models.config import AnthropicConfig


class MessageFrames:
    """在 SDK 忽略未知 SSE 事件或补写 type 前检查原始帧。

    每个响应流新建一个（`AnthropicByteStream`），按帧到达顺序调用`validate`。

    Attributes:
        stopped: 是否已见到`message_stop`帧；为真之后任何帧都被拒绝。
    """

    def __init__(self) -> None:
        """建立尚未见到`message_stop`的校验状态。"""
        self.stopped = False

    def validate(self, name: bytes, data: bytes) -> None:
        """校验一帧：事件名在允许集合内且等于JSON的type，非ping/error事件按SDK类型严格校验。

        message_stop之后不再接受任何帧。

        Args:
            name: SSE事件名；允许`message_start`、`message_delta`、`message_stop`、
                `content_block_start`、`content_block_delta`、`content_block_stop`、`ping`、`error`。
            data: 帧数据，必须是严格JSON对象，且`type`等于事件名。

        Raises:
            InvalidWireData: 事件名不在允许集合内、已见到`message_stop`、数据不是对象或`type`与
                事件名不同，以及`strict_json`拒绝的重复键与非有限数值。
            ValueError: 数据不是合法JSON（`strict_json`），或事件不符合SDK的流事件类型（pydantic的
                `ValidationError`）。
        """
        allowed = {
            b"message_start",
            b"message_delta",
            b"message_stop",
            b"content_block_start",
            b"content_block_delta",
            b"content_block_stop",
            b"ping",
            b"error",
        }
        if self.stopped or name not in allowed:
            raise InvalidWireData("不支持的 SSE 事件或终态后数据")
        value = strict_json(data)
        if not isinstance(value, dict) or value.get("type") != name.decode("ascii"):
            raise InvalidWireData("SSE 事件名称与 JSON type 不一致")
        if name not in {b"ping", b"error"}:
            # SDK 默认解析会把 bool Usage 转成 int；必须在信息丢失前严格验证。
            validate_event(value)
        if name == b"message_stop":
            self.stopped = True


class AnthropicByteStream(httpx2.AsyncByteStream):
    """把Anthropic响应字节流包进有界流，并对每一帧做`MessageFrames`校验。"""

    def __init__(
        self,
        source: httpx2.AsyncByteStream,
        config: AnthropicConfig,
        *,
        on_receive: Callable[[], None] | None = None,
    ) -> None:
        """为一个响应建立有界流与独立的帧校验状态。

        Args:
            source: 底层响应字节流。
            config: 提供响应上限（见`BoundedStream`）。
            on_receive: 每收到一个字节块时调用的传输活动回调；None表示不通告。
        """
        self._bounded = BoundedStream(
            source, config, validate_frame=MessageFrames().validate, on_receive=on_receive
        )

    def __aiter__(self) -> AsyncIterator[bytes]:
        """迭代经过上限检查与逐帧校验的字节块（见`BoundedStream`）。

        Returns:
            字节块的异步迭代器。
        """
        return self._bounded.__aiter__()

    async def aclose(self) -> None:
        """关闭底层响应流。"""
        await self._bounded.aclose()


class AnthropicTransport(httpx2.AsyncBaseTransport):
    """Anthropic请求的HTTP传输包装：通告传输活动，拒绝压缩或非流式响应，并换上逐帧校验的有界流。

    由`AnthropicProvider`构造时创建，包在底层传输外面交给SDK的HTTP客户端。
    """

    def __init__(self, inner: httpx2.AsyncBaseTransport, config: AnthropicConfig) -> None:
        """包装底层传输。

        Args:
            inner: 实际发送请求的底层传输。
            config: 提供响应上限。
        """
        self._inner = inner
        self._config = config

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """发送请求并包装响应流。

        流程与`BoundedTransport.handle_async_request`相同，区别是无论`Content-Type`如何都启用逐帧
        校验，且不在响应扩展里另存有界流。

        Args:
            request: SDK构造的HTTP请求。

        Returns:
            响应体已换成`AnthropicByteStream`的响应。

        Raises:
            InvalidWireData: 响应被压缩或不是异步流；响应已关闭。
        """
        activity = TRANSFER_ACTIVITY.get()
        if activity is not None:
            activity()
        response = await self._inner.handle_async_request(request)
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            raise InvalidWireData("不接受压缩响应")
        if not isinstance(response.stream, httpx2.AsyncByteStream):
            await response.aclose()
            raise InvalidWireData("响应不是异步流")
        response.stream = AnthropicByteStream(response.stream, self._config, on_receive=activity)
        return response

    async def aclose(self) -> None:
        """关闭底层传输。"""
        await self._inner.aclose()
