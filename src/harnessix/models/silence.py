"""限制流式回复中途静默的时间，避免连接已经失效却一直等待。

在传输层按字节计算，因此服务为保持连接发送的心跳也算有响应。工具调用开始之后不再限制：有的服务会等参数
写完才一次发出，写一个大文件要静默几分钟（ADR 0166），此时只受整次请求的时限约束。
"""

import asyncio
import re
from collections.abc import AsyncIterator

import httpx2

# 两种接口中工具调用的开头。回复正文中的引号会转义，不会误判。
_CALL_STARTED = re.compile(rb'"tool_calls"\s*:\s*\[\s*\{|"type"\s*:\s*"tool_use"')


class AttentiveTransport(httpx2.AsyncBaseTransport):
    """静默过久时按读取超时处理的传输层。"""

    def __init__(self, inner: httpx2.AsyncBaseTransport, idle_s: float) -> None:
        """指定实际的传输层。

        Args:
            inner: 发送请求的传输层。
            idle_s: 最多静默多少秒。
        """
        self._inner = inner
        self._idle_s = idle_s

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """发送请求，等待首个字节的时间同样受限。

        Args:
            request: 请求。

        Returns:
            服务的响应，正文在读取时逐段限时。

        Raises:
            httpx2.ReadTimeout: 等待首个字节的时间超过上限。
        """
        try:
            async with asyncio.timeout(self._idle_s):
                response = await self._inner.handle_async_request(request)
        except TimeoutError as error:
            raise _silent(self._idle_s) from error
        assert isinstance(response.stream, httpx2.AsyncByteStream)
        response.stream = _AttentiveStream(response.stream, self._idle_s)
        return response

    async def aclose(self) -> None:
        """关闭实际的传输层。"""
        await self._inner.aclose()


class _AttentiveStream(httpx2.AsyncByteStream):
    """逐段接收回复，每一段都限时。"""

    def __init__(self, inner: httpx2.AsyncByteStream, idle_s: float) -> None:
        """指定实际的回复。

        Args:
            inner: 回复。
            idle_s: 最多静默多少秒。
        """
        self._inner = inner
        self._idle_s = idle_s

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """逐段返回正文。开始接收工具调用后不再限时。

        Yields:
            一段正文。

        Raises:
            httpx2.ReadTimeout: 两段之间的时间超过上限。
        """
        parts = aiter(self._inner)
        limit: float | None = self._idle_s
        while True:
            try:
                async with asyncio.timeout(limit):
                    part = await anext(parts)
            except StopAsyncIteration:
                return
            except TimeoutError as error:
                raise _silent(self._idle_s) from error
            if _CALL_STARTED.search(part):
                limit = None
            yield part

    async def aclose(self) -> None:
        """释放连接。"""
        await self._inner.aclose()


def _silent(idle_s: float) -> httpx2.ReadTimeout:
    """生成静默过久的异常。

    Args:
        idle_s: 静默的秒数。

    Returns:
        异常，与传输层自己的读取超时相同，会被重试。
    """
    return httpx2.ReadTimeout(f"模型服务 {idle_s:g} 秒没有返回新内容")
