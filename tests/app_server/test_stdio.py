"""标准输入输出上的服务端：逐行收发，长轮询不挡住其他请求，对方异常时能够结束。"""

import asyncio
import io
import json
import os
import threading
from collections.abc import Buffer, Callable, Iterator
from uuid import uuid4

import pytest

from harnessix.app_server.server import ConnectionState
from harnessix.app_server.stdio import run_stdio
from harnessix.protocol.contracts import EventsNextParams, ThreadCreateParams
from tests.app_server.wire import INITIALIZED, handshake, request
from tests.helpers import wait_until


class Pipe:
    """一直打开的标准输入。"""

    def __init__(self) -> None:
        read, write = os.pipe()
        self.reader = os.fdopen(read, "rb", buffering=0)
        self.writer = os.fdopen(write, "wb", buffering=0)

    def close(self) -> None:
        self.writer.close()
        self.reader.close()


@pytest.fixture
def pipe() -> Iterator[Pipe]:
    opened = Pipe()
    yield opened
    opened.close()


def answered(output: io.BytesIO) -> dict[object, dict[str, object]]:
    """已经写出的响应，按请求编号。"""
    responses = [json.loads(line) for line in output.getvalue().splitlines()]
    return {response["id"]: response for response in responses}


async def poll(product, wait_ms: int) -> bytes:
    """新建会话，编码一个等待新事件的请求。"""
    creation = ThreadCreateParams(request_id="create", workspace=str(product.workspace))
    created = (await product.service.create_thread(creation, client=uuid4())).thread
    params = EventsNextParams(
        thread_id=created.thread_id, after_cursor=created.cursor, wait_ms=wait_ms
    )
    return request("events/next", params.model_dump(mode="json", by_alias=True), request_id=2)


async def test_requests_are_answered_line_by_line_until_eof(product) -> None:
    incoming = io.BytesIO(handshake() + INITIALIZED + request("thread/list", {}, request_id=2))
    outgoing = io.BytesIO()
    server = product.server()
    await run_stdio(server, incoming, outgoing)
    assert server.state is ConnectionState.CLOSED
    responses = answered(outgoing)
    assert list(responses) == [1, 2]
    assert responses[2]["result"] == {"threads": [], "nextCursor": None}


async def test_a_long_poll_does_not_block_other_requests(product, pipe) -> None:
    outgoing, server = io.BytesIO(), product.server()
    running = asyncio.create_task(run_stdio(server, pipe.reader, outgoing))
    waiting = await poll(product, 30_000)
    pipe.writer.write(
        handshake() + INITIALIZED + waiting + request("thread/list", {}, request_id=3)
    )
    await wait_until(lambda: 3 in answered(outgoing))
    assert 2 not in answered(outgoing)
    pipe.writer.close()
    await asyncio.wait_for(running, timeout=2)
    assert server.state is ConnectionState.CLOSED


async def test_the_negotiated_number_of_pending_requests_is_respected(product, pipe) -> None:
    outgoing, server = io.BytesIO(), product.server()
    running = asyncio.create_task(run_stdio(server, pipe.reader, outgoing))
    waiting = await poll(product, 300)
    pipe.writer.write(
        handshake(limits={"maxPendingRequests": 1})
        + INITIALIZED
        + waiting
        + request("thread/list", {}, request_id=3)
    )
    await wait_until(lambda: 1 in answered(outgoing))
    await asyncio.sleep(0.05)
    assert list(answered(outgoing)) == [1]
    await wait_until(lambda: 3 in answered(outgoing))
    assert list(answered(outgoing)) == [1, 2, 3]
    pipe.writer.close()
    await asyncio.wait_for(running, timeout=2)


async def test_a_client_that_stops_reading_is_disconnected(product) -> None:
    release = threading.Event()

    def blocked(_: Buffer) -> int:
        release.wait(timeout=5)
        return 0

    frames = b"".join(request("thread/list", {}, request_id=n) for n in range(2, 20))
    incoming = io.BytesIO(handshake(limits={"maxOutboundMessages": 8}) + INITIALIZED + frames)
    server = product.server()
    running = run_stdio(server, incoming, writing(blocked), outbound_timeout_seconds=0.01)
    try:
        with pytest.raises(TimeoutError, match="stdio出站写入未在期限内完成"):
            await asyncio.wait_for(running, timeout=2)
    finally:
        release.set()
    assert server.state is ConnectionState.CLOSED


async def test_a_broken_output_closes_the_server_while_input_is_open(product, pipe) -> None:
    def broken(_: Buffer) -> int:
        raise OSError("标准输出已经断开")

    server = product.server()
    running = asyncio.create_task(run_stdio(server, pipe.reader, writing(broken)))
    pipe.writer.write(handshake())
    with pytest.raises(OSError, match="标准输出已经断开"):
        await asyncio.wait_for(running, timeout=2)
    assert server.state is ConnectionState.CLOSED


def writing(write: Callable[[Buffer], int]) -> io.BytesIO:
    """写入行为由测试指定的标准输出。"""

    class Output(io.BytesIO):
        def write(self, value: Buffer) -> int:
            return write(value)

    return Output()
