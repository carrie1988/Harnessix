"""配置里的思考设置按字面生效：运行时不替旧配置补思考协议或强度（负责人2026-11-30决定）。

此前运行时会给没有思考强度的配置补上`medium`，并给没有思考协议的配置补上预设协议；后者让
`harnessix code configure --thinking-protocol none`写出的配置也被改成发送思考参数，与“不发送任何
思考参数”的含义冲突。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from harnessix.domain.cancellation import CancelToken
from harnessix.product_config.codec import load_product_config
from harnessix.product_runtime import provider_bundle as product_runtime
from harnessix.product_runtime.provider_bundle import (
    build_provider_bundle,
    environment_secret_provider,
    select_profile,
)
from harnessix.product_ui.configure_cli import configure_main
from tests.contracts.provider import model_request

# 思考参数在OpenAI Chat请求体顶层可能出现的全部键（见`models._chat_mapping`）。
_THINKING_KEYS = (
    "enable_thinking",
    "reasoning_effort",
    "thinking_budget",
    "thinking",
    "chat_template_kwargs",
)


def _configure(path: Path, *arguments: str) -> Path:
    configure_main(["--config", str(path), "--non-interactive", *arguments])
    return path


def _without_effort(path: Path, target: Path) -> Path:
    """去掉Profile的`thinking_effort`，得到“有思考协议、没有强度”的配置。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    data["profiles"][0].pop("thinking_effort", None)
    target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    target.chmod(0o600)
    return target


async def _first_request_body(path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """经产品装配的真实OpenAI Chat适配器发出一次请求，返回请求体（服务端回400即停）。"""
    sent: list[dict] = []

    def capture(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": "stop here", "type": "invalid"}})

    monkeypatch.setattr(
        product_runtime, "openai_proxy_transport", lambda _proxy: httpx.MockTransport(capture)
    )
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture-key-0123456789")
    snapshot = load_product_config(path)
    bundle = await build_provider_bundle(
        snapshot,
        select_profile(snapshot, None),
        environment_secret_provider(snapshot.config),
        audit=None,
    )
    async with bundle:
        [event async for event in bundle.stream(model_request(with_tools=True), CancelToken())]
    return sent[0]


async def test_thinking_protocol_none_sends_no_thinking_parameters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _configure(tmp_path / "none.json", "--vendor", "bailian", "--thinking-protocol", "none")
    capsys.readouterr()
    config = load_product_config(path).config
    assert config.providers[0].thinking_protocol is None
    assert config.profiles[0].thinking_effort is None

    body = await _first_request_body(path, monkeypatch)

    assert [key for key in _THINKING_KEYS if key in body] == []


async def test_a_config_without_effort_is_not_given_one_at_runtime(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    current = _configure(tmp_path / "current.json", "--vendor", "bailian")
    capsys.readouterr()
    path = _without_effort(current, tmp_path / "no-effort.json")

    body = await _first_request_body(path, monkeypatch)

    assert body.get("enable_thinking") is True
    assert "reasoning_effort" not in body


async def test_the_configured_effort_is_sent_as_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _configure(tmp_path / "current.json", "--vendor", "bailian")
    capsys.readouterr()
    assert load_product_config(path).config.profiles[0].thinking_effort == "medium"

    body = await _first_request_body(path, monkeypatch)

    assert body.get("enable_thinking") is True and body.get("reasoning_effort") == "medium"
