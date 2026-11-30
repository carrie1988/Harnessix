"""有界HTTP传输：在SDK解析之前限制响应的总字节、分片数、SSE帧大小与帧数，并保证响应流被关闭。

同时向流静默计时（`_provider_io.StreamSilence`）通告传输活动：只计字节到达，不接触内容。

上限来自`ModelHTTPConfig`：`max_response_bytes`（总字节）、`max_chunks`（字节块个数，同时也是SSE帧
个数）、`max_frame_bytes`（单帧字节数）。任一项超限时抛出`InvalidWireData`；SDK可能把它包成自己的
错误，无论是否被包装，适配器都把这次尝试归为不可重试的`invalid_provider_output`。这里不设时间期限：读取静默由
`StreamSilence`判断，总期限由适配器判断。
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

    def __aiter__(self) -> AsyncIterator[bytes]:
        """按到达顺序迭代响应字节块。

        Returns:
            响应字节块的异步迭代器。
        """
        ...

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
    """只携带固定诊断，不包含不可信服务端数据。

    传输层、帧校验与流状态机在线上数据不符合协议或超过上限时抛出；适配器把它（或以它为cause的
    SDK错误）归为不可重试的`invalid_provider_output`。消息文字固定，不拼接服务端内容。
    """


class BoundedStream(httpx.AsyncByteStream):
    """边转发边按SSE规则切帧并检查上限的响应字节流；seen_done记录是否见到[DONE]终结符。

    迭代结束或出错时总会关闭底层流（SDK读取HTTP错误正文时也一样）。

    由`BoundedTransport`（Chat）或`_anthropic_http.AnthropicByteStream`（Anthropic）为每个响应创建一个，
    只迭代一次。

    Attributes:
        seen_done: 是否已见到独占一帧的`[DONE]`终结符；Chat适配器读完流后据此判断流是否完整结束。
    """

    def __init__(
        self,
        source: ByteStream,
        config: ModelHTTPConfig,
        *,
        validate_frame: FrameValidator | None = None,
        on_receive: Callable[[], None] | None = None,
    ) -> None:
        """包装一个响应字节流。

        Args:
            source: 底层响应字节流。
            config: 提供`max_response_bytes`、`max_chunks`与`max_frame_bytes`三项上限。
            validate_frame: 逐帧校验回调；None表示不校验帧内容（非SSE响应），仍检查上限。
            on_receive: 每收到一个字节块时调用的传输活动回调；None表示不通告。
        """
        self._source = source
        self._config = config
        self.seen_done = False
        # 为真表示底层流已关闭；`aclose`据此保证只关闭一次。
        self._closed = False
        self._validate_frame = validate_frame
        self._on_receive = on_receive

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """原样转发经过检查的字节块；迭代正常结束、出错或被提前关闭时都关闭底层流。

        Yields:
            底层流的字节块，内容不变。

        Raises:
            InvalidWireData: 见`_iterate`。
        """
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

        流程（每个字节块）：
        1. 累计总字节数与字节块个数，超过`max_response_bytes`或`max_chunks`时拒绝；
        2. 逐字节切行：CR后紧跟的LF与CR合并为一个行结束符；每个字节（不含被合并的LF）计入当前帧
           大小，超过`max_frame_bytes`时拒绝；
        3. 遇到空行即一帧结束：帧数超过`max_chunks`时拒绝；把各`data:`行以换行相连得到帧数据，
           非空时交给逐帧校验；`[DONE]`之后出现非空帧、或以`[DONE]`开头但不等于`[DONE]`时拒绝；
        4. 非空行只识别`data:`与`event:`两种字段（冒号后的一个空格去掉），其余行（注释、`id:`等）
           忽略；
        5. 检查通过后原样交出这个字节块。

        Yields:
            底层流的字节块，内容不变。

        Raises:
            InvalidWireData: 超过上限、终结符格式无效或终结符之后还有数据；逐帧校验抛出的错误原样
                传出。
        """
        # 累计的总字节数、字节块数、帧数，以及当前帧已读的字节数（含行结束符）。
        total = chunks = frames = frame_size = 0
        # 当前行已读到的字节（不含行结束符）。
        line = bytearray()
        # 当前帧里各`data:`行的值。
        data_lines: list[bytes] = []
        # 当前帧的`event:`值；没有时为空。
        event_name = b""
        # 上一个字节是否是CR；为真时紧跟的LF属于同一个行结束符。
        previous_cr = False
        async for chunk in self._received():
            # 第 1 步：总字节数与字节块个数。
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
                # 第 3 步：空行结束一帧。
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
                # 第 4 步：只识别`data:`与`event:`字段。
                elif line.startswith(b"data:"):
                    value = bytes(line[5:])
                    data_lines.append(value[1:] if value.startswith(b" ") else value)
                elif line.startswith(b"event:"):
                    value = bytes(line[6:])
                    event_name = value[1:] if value.startswith(b" ") else value
                line.clear()
            yield chunk

    async def _received(self) -> AsyncGenerator[bytes, None]:
        """迭代底层流，每收到一个字节块先通告一次传输活动。

        Yields:
            底层流的字节块。
        """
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

    由`OpenAIChatProvider`构造时创建，包在底层传输（直连、本机代理或注入的传输）外面，交给SDK的
    HTTP客户端；错误响应（非SSE）也经过有界流，读取错误正文同样受字节上限约束。
    """

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        config: ModelHTTPConfig,
        *,
        validate_frame: FrameValidator | None = None,
    ) -> None:
        """包装底层传输。

        Args:
            inner: 实际发送请求的底层传输。
            config: 提供响应上限，交给每个`BoundedStream`。
            validate_frame: SSE响应的逐帧校验回调；None表示不校验帧内容。
        """
        self._inner = inner
        self._config = config
        self._validate_frame = validate_frame

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """发送请求并包装响应流；有界流另放在response.extensions["harnessix_stream"]，供读完后检查[DONE]。

        流程：
        1. 有传输活动回调时先调用一次（请求交给下层发送，静默计时从这里开始）；
        2. 交给底层传输发送；
        3. `Content-Encoding`不是`identity`、或响应体不是异步流时关闭响应并拒绝；
        4. 换上有界流；只有`Content-Type`是`text/event-stream`时才启用逐帧校验。

        Args:
            request: SDK构造的HTTP请求。

        Returns:
            响应体已换成`BoundedStream`的响应。

        Raises:
            InvalidWireData: 响应被压缩或不是异步流；响应已关闭。
        """
        # 第 1、2 步：通告传输活动后交给底层传输发送。
        activity = TRANSFER_ACTIVITY.get()
        if activity is not None:
            activity()
        response = await self._inner.handle_async_request(request)
        # 第 3 步：压缩响应无法在解压前限制字节数，非异步流无法逐块检查，都先关闭再拒绝。
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            raise InvalidWireData("不接受压缩响应")
        if not isinstance(response.stream, httpx.AsyncByteStream):
            await response.aclose()
            raise InvalidWireData("响应不是异步流")
        # 第 4 步：换上有界流。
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
