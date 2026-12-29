"""流式回复中途静默过久时重试；心跳算有响应，工具调用开始之后不再限制。"""

import asyncio
from collections.abc import AsyncIterator

import httpx2
import pytest

from harnessix.models.silence import AttentiveTransport

_IDLE_S = 0.2
_CALL = b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c"}]}}]}\n\n'
_CLAUDE_CALL = b'data: {"content_block":{"type": "tool_use","id":"c"}}\n\n'


class _Paced(httpx2.AsyncByteStream):
    """按（停顿秒数，字节）逐段发送。"""

    def __init__(self, *parts: tuple[float, bytes]) -> None:
        self.parts = parts

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for pause_s, part in self.parts:
            await asyncio.sleep(pause_s)
            yield part


async def _received(*parts: tuple[float, bytes]) -> bytes:
    inner = httpx2.MockTransport(lambda _: httpx2.Response(200, stream=_Paced(*parts)))
    async with httpx2.AsyncClient(transport=AttentiveTransport(inner, _IDLE_S)) as client:
        async with client.stream("GET", "http://model/") as response:
            return b"".join([part async for part in response.aiter_bytes()])


async def test_long_silence_is_a_read_timeout() -> None:
    with pytest.raises(httpx2.ReadTimeout):
        await _received((0, b"data: 1\n\n"), (3 * _IDLE_S, b"data: 2\n\n"))


async def test_heartbeats_count_as_activity() -> None:
    beats = [(_IDLE_S / 4, b": keep-alive\n\n")] * 8
    assert (await _received(*beats, (0, b"data: 1\n\n"))).endswith(b"data: 1\n\n")


@pytest.mark.parametrize("call", [_CALL, _CLAUDE_CALL], ids=["openai", "anthropic"])
async def test_arguments_may_arrive_late(call: bytes) -> None:
    """有的服务等参数写完才一次发出，写大文件时要静默几分钟。"""
    assert (await _received((0, call), (3 * _IDLE_S, b"rest"))).endswith(b"rest")


async def test_text_that_mentions_a_call_does_not_lift_the_limit() -> None:
    text = rb'data: {"content":"write {\"tool_calls\": [{}]}"}'
    with pytest.raises(httpx2.ReadTimeout):
        await _received((0, text), (3 * _IDLE_S, b"rest"))


async def test_waiting_for_the_first_byte_is_limited_too() -> None:
    async def stuck(_: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(3 * _IDLE_S)
        return httpx2.Response(200)

    transport = AttentiveTransport(httpx2.MockTransport(stuck), _IDLE_S)
    async with httpx2.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx2.ReadTimeout):
            await client.get("http://model/")
