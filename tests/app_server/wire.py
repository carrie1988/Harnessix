"""直接收发协议帧，用来核对 SDK 不会发出的内容。"""

import json
from uuid import uuid4

from harnessix.app_server.server import AgentProtocolServer

# 客户端对握手的确认。
INITIALIZED = b'{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}\n'


def request(method: str, params: dict[str, object], *, request_id: object = 1) -> bytes:
    """编码一个请求。"""
    message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    return json.dumps(message, ensure_ascii=False).encode() + b"\n"


def handshake(**options: object) -> bytes:
    """编码握手请求。"""
    params = {
        "protocolVersion": "2.0",
        "clientInfo": {"name": "test", "version": "1"},
        "clientInstanceId": str(uuid4()),
        **options,
    }
    return request("initialize", params)


async def exchange(server: AgentProtocolServer, frame: bytes) -> dict[str, object]:
    """发送一帧并解码唯一的响应。"""
    (response,) = await server.process_frame(frame)
    return json.loads(response)


async def make_ready(server: AgentProtocolServer, **options: object) -> None:
    """完成握手。"""
    assert "result" in await exchange(server, handshake(**options))
    assert await server.process_frame(INITIALIZED) == ()


def error_code(response: dict[str, object]) -> str:
    """取出错误响应的错误码。"""
    return response["error"]["data"]["code"]
