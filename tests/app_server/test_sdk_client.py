"""SDK 客户端对握手、响应与协商上限的校验，服务端由写好的回复代替。"""

import json
from uuid import uuid4

import pytest

from harnessix.protocol.contracts import (
    InitializeResult,
    ProtocolLimits,
    ServerCapabilities,
    ServerInfo,
    ThreadCreateParams,
)
from harnessix.sdk.agent_client import AgentClient, AgentSDKError


class _ReplyTransport:
    def __init__(self, result: object, *, notify_error: AgentSDKError | None = None) -> None:
        self.result = result
        self.notify_error = notify_error
        self.exchange_calls = 0
        self.notify_calls = 0
        self.close_calls = 0

    async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
        self.exchange_calls += 1
        request = json.loads(frame)
        return (
            json.dumps(
                {"jsonrpc": "2.0", "id": request["id"], "result": self.result},
                separators=(",", ":"),
            ).encode()
            + b"\n",
        )

    async def notify(self, frame: bytes) -> None:
        del frame
        self.notify_calls += 1
        if self.notify_error is not None:
            raise self.notify_error

    async def close(self) -> None:
        self.close_calls += 1


@pytest.mark.parametrize(
    "response",
    (
        b'{"jsonrpc":"2.0","id":true,"result":{}}\n',
        b'{"jsonrpc":"1.0","id":1,"result":{}}\n',
        b'{"jsonrpc":"2.0","id":1,"result":{},"future":true}\n',
        b'{"jsonrpc":"2.0","id":1,"result":{},"error":{}}\n',
        b'{"jsonrpc":"2.0","id":1,"id":1,"result":{}}\n',
        b'{"jsonrpc":"2.0","id":1,"result":NaN}\n',
    ),
)
async def test_sdk_rejects_invalid_response_envelopes(response: bytes) -> None:
    class InvalidEnvelopeTransport:
        async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
            del frame
            return (response,)

        async def notify(self, frame: bytes) -> None:
            del frame

        async def close(self) -> None:
            return None

    client = AgentClient(InvalidEnvelopeTransport())
    with pytest.raises(AgentSDKError) as error:
        await client._send("thread/list", {})
    assert error.value.code == "invalid_response"


async def test_sdk_rejects_response_over_json_depth_budget() -> None:
    nested: object = None
    for _ in range(65):
        nested = {"nested": nested}
    response = json.dumps({"jsonrpc": "2.0", "id": 1, "result": nested}).encode() + b"\n"

    class DeepResponseTransport:
        async def exchange(self, frame: bytes) -> tuple[bytes, ...]:
            del frame
            return (response,)

        async def notify(self, frame: bytes) -> None:
            del frame

        async def close(self) -> None:
            return None

    client = AgentClient(DeepResponseTransport())
    with pytest.raises(AgentSDKError) as error:
        await client._send("thread/list", {})
    assert error.value.code == "invalid_response"


async def test_sdk_normalizes_invalid_result_contract() -> None:
    transport = _ReplyTransport({"threads": [], "nextCursor": 7})
    client = AgentClient(transport)

    with pytest.raises(AgentSDKError) as error:
        await client.list_threads()

    assert error.value.code == "invalid_result"
    assert error.value.path == ("nextCursor",)


async def test_initialize_notification_failure_makes_connection_unusable() -> None:
    result = InitializeResult(
        server_info=ServerInfo(version="0.9.1-test"),
        capabilities=ServerCapabilities(methods=("thread/list",)),
        limits=ProtocolLimits(),
    ).model_dump(mode="json", by_alias=True)
    transport = _ReplyTransport(
        result,
        notify_error=AgentSDKError("server_closed", "初始化通知发送失败"),
    )
    client = AgentClient(transport)

    with pytest.raises(AgentSDKError) as first:
        await client.initialize()
    assert first.value.code == "server_closed"
    assert transport.close_calls == 1

    with pytest.raises(AgentSDKError) as second:
        await client.initialize()
    assert second.value.code == "handshake_failed"
    assert transport.exchange_calls == 1


async def test_sdk_rejects_unadvertised_method_before_transport_write() -> None:
    result = InitializeResult(
        server_info=ServerInfo(version="0.9.1-test"),
        capabilities=ServerCapabilities(methods=("thread/get",)),
        limits=ProtocolLimits(),
    ).model_dump(mode="json", by_alias=True)
    transport = _ReplyTransport(result)
    client = AgentClient(transport)
    await client.initialize()

    with pytest.raises(AgentSDKError) as error:
        await client.list_threads()

    assert error.value.code == "method_not_negotiated"
    assert transport.exchange_calls == 1


async def test_sdk_enforces_negotiated_replay_and_message_limits_before_write() -> None:
    result = InitializeResult(
        server_info=ServerInfo(version="0.9.1-test"),
        capabilities=ServerCapabilities(methods=("events/replay", "turn/start")),
        limits=ProtocolLimits(max_message_bytes=4096, max_replay_events=4),
    ).model_dump(mode="json", by_alias=True)
    transport = _ReplyTransport(result)
    client = AgentClient(transport)
    await client.initialize()

    with pytest.raises(AgentSDKError) as replay_error:
        await client.replay_events(uuid4(), limit=5)
    assert replay_error.value.code == "negotiated_limit_exceeded"

    with pytest.raises(AgentSDKError) as message_error:
        await client.start_turn(uuid4(), "x" * 5000, request_id="large")
    assert message_error.value.code == "negotiated_limit_exceeded"
    assert transport.exchange_calls == 1


def test_thread_create_rejects_relative_or_nul_workspace() -> None:
    with pytest.raises(ValueError):
        ThreadCreateParams(request_id="relative", workspace="relative")
    with pytest.raises(ValueError):
        ThreadCreateParams(request_id="nul", workspace="/tmp/a\x00b")
