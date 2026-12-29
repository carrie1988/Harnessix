"""写好回复的 OpenAI 兼容模型服务：供演示、验收和基准使用，不调用真实模型。

回复按 Chat Completions 的流式格式发送。
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from harnessix.product_config.contracts import (
    EnvironmentSecretSourceConfig,
    ModelCapabilities,
    ModelProfile,
    ProductConfigV2,
    ProviderDefinition,
    SecretReference,
)

# 产品配置从这个环境变量读取访问密钥，值可以是任意内容。
KEY_VARIABLE = "SCRIPTED_API_KEY"

# 一次工具调用：工具名与参数。
Step = tuple[str, dict[str, Any]]
# 根据请求内容决定下一次工具调用；返回 None 表示给出最后的回复。
Script = Callable[[dict[str, Any]], Step | None]


def in_order(steps: Sequence[Step]) -> Script:
    """依次给出各次工具调用：历史中已有几条模型回复，就轮到第几次。"""

    def script(request: dict[str, Any]) -> Step | None:
        done = sum(message.get("role") == "assistant" for message in request["messages"])
        return steps[done] if done < len(steps) else None

    return script


def start_scripted_model(script: Script, final: str = "Done.") -> tuple[ThreadingHTTPServer, str]:
    """在本机回环地址上提供服务。

    Args:
        script: 决定每次请求的回复。请求没有提供所选的工具时，改为给出最后的回复。
        final: 最后的回复。

    Returns:
        服务和它的地址。调用服务的 `shutdown()` 停止。
    """

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.loads(raw)
            step = script(body)
            offered = {tool["function"]["name"] for tool in body.get("tools", [])}
            if step is None or step[0] not in offered:
                delta, finish = {"role": "assistant", "content": final}, "stop"
            else:
                delta, finish = _tool_call(f"call_{len(body['messages'])}", *step), "tool_calls"
            self._stream(delta, finish, prompt_tokens=len(raw) // 4)

        def _stream(self, delta: dict[str, Any], finish: str, prompt_tokens: int) -> None:
            chunk = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m"}
            usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 10,
                "total_tokens": prompt_tokens + 10,
            }
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload in (
                {**chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
                {**chunk, "choices": [], "usage": usage},
            ):
                self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/v1"


def _tool_call(call_id: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """一次工具调用的流式片段。"""
    function = {"name": tool, "arguments": json.dumps(arguments)}
    call = {"index": 0, "id": call_id, "type": "function", "function": function}
    return {"role": "assistant", "tool_calls": [call]}


def scripted_config(url: str, *, context_window_tokens: int | None = None) -> ProductConfigV2:
    """只使用脚本化模型的产品配置。

    Args:
        url: 模型服务的地址。
        context_window_tokens: 模型的上下文长度；不提供时由 dcode 决定何时压缩。

    Returns:
        产品配置；访问密钥来自环境变量 `KEY_VARIABLE`。
    """
    secret = SecretReference(name="scripted", version="v1")
    provider = ProviderDefinition(
        provider_id="scripted", kind="openai_chat", base_url=url, credential=secret
    )
    profile = ModelProfile(
        profile_id="scripted",
        provider_id="scripted",
        model="scripted",
        capabilities=ModelCapabilities(),
        context_window_tokens=context_window_tokens,
    )
    source = EnvironmentSecretSourceConfig(secret=secret, environment_variable=KEY_VARIABLE)
    return ProductConfigV2(
        active_profile="scripted",
        secret_sources=(source,),
        providers=(provider,),
        profiles=(profile,),
    )
