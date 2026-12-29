"""SDK 与子进程之间的传输：配对响应、限制并发、关闭，以及服务端异常退出。"""

import asyncio
import json
import sys

import pytest

from harnessix.sdk.agent_client import AgentClient, AgentSDKError, SubprocessAgentTransport


async def test_subprocess_transport_rejects_oversized_response_frame() -> None:
    child = (
        "import json,sys; "
        "request=json.loads(sys.stdin.buffer.readline()); "
        "print(json.dumps({'jsonrpc':'2.0','id':request['id'],'result':{'text':'x'*5000}}),"
        "flush=True)"
    )
    transport = SubprocessAgentTransport(
        (sys.executable, "-c", child),
        max_message_bytes=4096,
    )

    with pytest.raises(AgentSDKError) as error:
        await transport.exchange(b'{"jsonrpc":"2.0","id":1,"method":"x","params":{}}\n')

    assert error.value.code == "invalid_response"
    await transport.close()


async def test_subprocess_notification_does_not_wait_for_response() -> None:
    child = (
        "import json,sys; "
        "json.loads(sys.stdin.buffer.readline()); "
        "request=json.loads(sys.stdin.buffer.readline()); "
        "print(json.dumps({'jsonrpc':'2.0','id':request['id'],'result':{}}),flush=True)"
    )
    transport = SubprocessAgentTransport((sys.executable, "-c", child))
    await transport.notify(b'{"jsonrpc":"2.0","method":"ready","params":{}}\n')
    responses = await transport.exchange(b'{"jsonrpc":"2.0","id":7,"method":"ping","params":{}}\n')
    assert json.loads(responses[0]) == {"jsonrpc": "2.0", "id": 7, "result": {}}
    await transport.close()


async def test_subprocess_transport_routes_out_of_order_responses() -> None:
    child = "\n".join(
        (
            "import json, sys",
            "first = json.loads(sys.stdin.buffer.readline())",
            "second = json.loads(sys.stdin.buffer.readline())",
            "for request in (second, first):",
            "    response = {'jsonrpc': '2.0', 'id': request['id'], "
            "'result': {'method': request['method']}}",
            "    print(json.dumps(response), flush=True)",
        )
    )
    transport = SubprocessAgentTransport((sys.executable, "-c", child))
    client = AgentClient(transport)
    first = asyncio.create_task(client._send("first", {}))
    await asyncio.sleep(0)
    second = asyncio.create_task(client._send("second", {}))

    assert await asyncio.gather(first, second) == [
        {"method": "first"},
        {"method": "second"},
    ]
    await client.close()


async def test_subprocess_transport_fails_all_pending_on_malformed_response() -> None:
    child = "\n".join(
        (
            "import sys",
            "sys.stdin.buffer.readline()",
            "sys.stdin.buffer.readline()",
            "print('not-json', flush=True)",
        )
    )
    transport = SubprocessAgentTransport((sys.executable, "-c", child))
    first = asyncio.create_task(
        transport.exchange(b'{"jsonrpc":"2.0","id":1,"method":"first","params":{}}\n')
    )
    await asyncio.sleep(0)
    second = asyncio.create_task(
        transport.exchange(b'{"jsonrpc":"2.0","id":2,"method":"second","params":{}}\n')
    )
    errors = await asyncio.gather(first, second, return_exceptions=True)

    assert all(isinstance(error, AgentSDKError) for error in errors)
    assert {error.code for error in errors if isinstance(error, AgentSDKError)} == {
        "invalid_response"
    }
    await transport.close()


async def test_subprocess_transport_bounds_cancelled_and_pending_requests() -> None:
    child = "\n".join(
        (
            "import json, sys",
            "for index in range(2):",
            "    request = json.loads(sys.stdin.buffer.readline())",
            "    if index == 0:",
            "        sys.stderr.write('received\\n'); sys.stderr.flush()",
            "        release = json.loads(sys.stdin.buffer.readline())",
            "        assert release['method'] == 'release'",
            "    response = {'jsonrpc': '2.0', 'id': request['id'], 'result': {'index': index}}",
            "    print(json.dumps(response), flush=True)",
        )
    )
    transport = SubprocessAgentTransport(
        (sys.executable, "-c", child),
        max_pending_requests=1,
    )
    first = asyncio.create_task(
        transport.exchange(b'{"jsonrpc":"2.0","id":1,"method":"first","params":{}}\n')
    )
    async with asyncio.timeout(5):
        while transport.snapshot().stderr_tail_bytes == 0:  # noqa: ASYNC110 - 子进程确认无可订阅事件
            await asyncio.sleep(0.01)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(
        transport.exchange(b'{"jsonrpc":"2.0","id":2,"method":"second","params":{}}\n')
    )
    await asyncio.sleep(0)
    assert not second.done()
    snapshot = transport.snapshot()
    assert snapshot.abandoned_requests == 1
    assert snapshot.pending_requests == 0
    assert snapshot.max_pending_requests == 1

    await transport.notify(b'{"jsonrpc":"2.0","method":"release","params":{}}\n')
    response = await asyncio.wait_for(second, timeout=1)
    assert json.loads(response[0])["result"] == {"index": 1}
    assert transport.snapshot().abandoned_requests == 0
    await transport.close()


async def test_subprocess_transport_close_continues_after_caller_cancel() -> None:
    child = "import sys,time; sys.stdin.buffer.readline(); time.sleep(0.2)"
    transport = SubprocessAgentTransport(
        (sys.executable, "-c", child),
        graceful_shutdown_timeout_seconds=1,
        terminate_timeout_seconds=1,
    )
    await transport.notify(b'{"jsonrpc":"2.0","method":"ready","params":{}}\n')

    closing = asyncio.create_task(transport.close())
    await asyncio.sleep(0)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    await asyncio.wait_for(transport.close(), timeout=1)
    assert transport.snapshot().state == "closed"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    (
        ({"max_pending_requests": 0}, "App Server传输限制无效"),
        ({"graceful_shutdown_timeout_seconds": 0}, "App Server关闭超时必须大于零"),
        ({"terminate_timeout_seconds": 0}, "App Server关闭超时必须大于零"),
    ),
)
def test_subprocess_transport_rejects_invalid_resource_limits(
    kwargs: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        SubprocessAgentTransport((sys.executable, "-c", "pass"), **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        # 服务端启动失败时自己报告的公开错误：把原因带给用户。
        (
            '{"code": "secret_unavailable", "message": "缺少模型的API Key", "retryable": false}',
            "App Server已退出：缺少模型的API Key（secret_unavailable）",
        ),
        # 其他内容（回溯、任意日志、形状不符的JSON）一律不外传。
        ("Traceback (most recent call last):\\n  secret-path", "App Server输出流已经关闭"),
        ('{"code": "x", "message": "m", "retryable": false, "detail": "/private"}', None),
        ('{"code": "Bad Code", "message": "m", "retryable": false}', None),
        ("", None),
    ],
)
async def test_a_server_that_exits_reports_its_own_public_error(
    stderr: str, expected: str | None
) -> None:
    # 真实服务端的stderr固定为UTF-8（cli._use_utf8_output）；替身按字节写，不随本机代码页变化。
    child = (
        f"import sys; sys.stderr.buffer.write(({stderr!r} + chr(10)).encode('utf-8')); sys.exit(2)"
    )
    transport = SubprocessAgentTransport((sys.executable, "-c", child))
    with pytest.raises(AgentSDKError) as closed:
        await transport.exchange(b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}\n')
    assert closed.value.code == "server_closed"
    if expected is not None:
        assert closed.value.message == expected
    else:
        assert "已退出：" not in closed.value.message
    await transport.close()
