"""有界HTTP传输：在SDK解析之前限制响应的总字节、分片数、SSE帧大小与帧数，并保证响应流被关闭。

同时向流静默计时（`_provider_io.StreamSilence`）通告传输活动：只计字节到达，不接触内容。
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from contextvars import ContextVar
from typing import Protocol

import httpx

from harnessix.models.config import ModelHTTPConfig


class ByteStream(Protocol):
    """被包装的响应字节流：可异步迭代，可关闭。"""

    def __aiter__(self) -> AsyncIterator[bytes]: ...
    async def aclose(self) -> None:
        """关闭底层流。"""
        ...


# 逐帧校验回调：参数是SSE事件名与data（多行data以换行相连），不合规时抛出InvalidWireData。
FrameValidator = Callable[[bytes, bytes], None]

# 一次模型请求的传输活动回调（ADR 0166）：适配器只在执行这次请求的子Task里设置；传输层在请求交给
# 下层发送时与响应每收到一批字节时调用，不接触内容。
TRANSFER_ACTIVITY: ContextVar[Callable[[], None] | None] = ContextVar(
    "harnessix_transfer_activity", default=None
)


class InvalidWireData(ValueError):
    """只携带固定诊断，不包含不可信服务端数据。"""


class BoundedStream(httpx.AsyncByteStream):
    """边转发边按SSE规则切帧并检查上限的响应字节流；seen_done记录是否见到[DONE]终结符。

    迭代结束或出错时总会关闭底层流（SDK读取HTTP错误正文时也一样）。
    """

    def __init__(
        self,
        source: ByteStream,
        config: ModelHTTPConfig,
        *,
        validate_frame: FrameValidator | None = None,
        on_receive: Callable[[], None] | None = None,
    ) -> None:
        self._source = source
        self._config = config
        self.seen_done = False
        self._closed = False
        self._validate_frame = validate_frame
        self._on_receive = on_receive

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async with aclosing(self._iterate()) as iterator:
                async for chunk in iterator:
                    yield chunk
        finally:
            # SDK 在读取 HTTP 错误 body 时可能尚未返回 AsyncStream；这里也必须收口。
            await self.aclose()

    async def _iterate(self) -> AsyncGenerator[bytes, None]:
        """原样转发字节块，同时按LF、CRLF或CR切行、按空行切帧并检查各项上限。

        每帧交给逐帧校验；[DONE]终结符必须独占一帧，之后不能再有数据。不缓存整个响应。

        Raises:
            InvalidWireData: 超过上限、终结符格式无效或终结符之后还有数据。
        """
        total = chunks = frames = frame_size = 0
        line = bytearray()
        data_lines: list[bytes] = []
        event_name = b""
        previous_cr = False
        async for chunk in self._received():
            total += len(chunk)
            chunks += 1
            if total > self._config.max_response_bytes or chunks > self._config.max_chunks:
                raise InvalidWireData("响应超过传输上限")
            # 在 SDK SSE 解码前限制 frame；支持 LF、CRLF 和 CR，不缓存整个响应。
            for byte in chunk:
                if previous_cr and byte == 10:
                    previous_cr = False
                    continue
                previous_cr = byte == 13
                frame_size += 1
                if frame_size > self._config.max_frame_bytes:
                    raise InvalidWireData("SSE frame 超过上限")
                if byte not in (10, 13):
                    line.append(byte)
                    continue
                if not line:
                    frames += 1
                    if frames > self._config.max_chunks:
                        raise InvalidWireData("SSE frame 数超过上限")
                    data = b"\n".join(data_lines)
                    if self._validate_frame is not None and data:
                        self._validate_frame(event_name, data)
                    if data and self.seen_done:
                        raise InvalidWireData("传输终结符之后出现额外数据")
                    if data.startswith(b"[DONE]") and data != b"[DONE]":
                        raise InvalidWireData("传输终结符格式无效")
                    if data == b"[DONE]":
                        self.seen_done = True
                    data_lines.clear()
                    event_name = b""
                    frame_size = 0
                elif line.startswith(b"data:"):
                    value = bytes(line[5:])
                    data_lines.append(value[1:] if value.startswith(b" ") else value)
                elif line.startswith(b"event:"):
                    value = bytes(line[6:])
                    event_name = value[1:] if value.startswith(b" ") else value
                line.clear()
            yield chunk

    async def _received(self) -> AsyncGenerator[bytes, None]:
        async for chunk in self._source:
            if self._on_receive is not None:
                self._on_receive()
            yield chunk

    async def aclose(self) -> None:
        """关闭底层流；可重复调用。"""
        if not self._closed:
            await self._source.aclose()
            self._closed = True


class BoundedTransport(httpx.AsyncBaseTransport):
    """Chat Completions的HTTP传输包装：通告传输活动，拒绝压缩或非流式响应，换上有界流。

    SSE响应另做逐帧校验。
    """

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        config: ModelHTTPConfig,
        *,
        validate_frame: FrameValidator | None = None,
    ) -> None:
        self._inner = inner
        self._config = config
        self._validate_frame = validate_frame

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """发送请求并包装响应流；有界流另放在response.extensions["harnessix_stream"]，供读完后检查[DONE]。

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
        if not isinstance(response.stream, httpx.AsyncByteStream):
            await response.aclose()
            raise InvalidWireData("响应不是异步流")
        bounded = BoundedStream(
            response.stream,
            self._config,
            validate_frame=self._validate_frame
            if response.headers.get("content-type", "").split(";")[0].strip().lower()
            == "text/event-stream"
            else None,
            on_receive=activity,
        )
        response.stream = bounded
        response.extensions["harnessix_stream"] = bounded
        return response

    async def aclose(self) -> None:
        """关闭底层传输。"""
        await self._inner.aclose()
