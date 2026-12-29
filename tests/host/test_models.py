"""由产品配置创建的模型：重试次数、代理与历史格式。只有网络是模拟的。"""

import asyncio

import httpx2
import pytest
from agentweft.adapters.langchain_models import LangChainModel
from agentweft.contracts import AgentWeftError, ErrorCode, ModelRequest
from langchain_core.messages import AIMessage, HumanMessage

from harnessix.host import models
from harnessix.product_config.contracts import ProductConfigV2
from harnessix.product_config.product_contracts import ConfigurationDraft
from harnessix.product_config.wizard import build_product_config


def _config(**changes: object) -> ProductConfigV2:
    draft = {
        "provider_kind": "openai_chat",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-v4-pro",
        **changes,
    }
    return build_product_config(ConfigurationDraft.model_validate(draft))


@pytest.mark.parametrize(
    ("retries", "max_attempts", "expected"), [(None, 2, 6), (None, 1, 6), (0, 3, 1), (2, 6, 3)]
)
async def test_the_configured_retries_are_used_as_written(
    monkeypatch: pytest.MonkeyPatch, retries: int | None, max_attempts: int, expected: int
) -> None:
    """配置 0 就是不重试，不受 Profile 的尝试次数影响。"""
    sent: list[httpx2.Request] = []

    def unavailable(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(503, json={"error": {"message": "busy", "type": "server_error"}})

    monkeypatch.setattr(models, "connection", lambda _: httpx2.MockTransport(unavailable))
    config = _config()
    profile = config.profiles[0].model_copy(
        update={"max_attempts": max_attempts, "retry_delay_seconds": 0.001}
    )
    model = models.chat_model(config.providers[0], profile, "sk-test-key", retries=retries)
    request = ModelRequest(
        model="m", messages=({"role": "user", "content": "hi"},), max_output_tokens=9, timeout_s=5
    )
    with pytest.raises(AgentWeftError):
        await LangChainModel(lambda _: model).complete(request)
    assert len(sent) == expected


@pytest.mark.parametrize("thinking", ["every_step", "off"])
def test_deepseek_gets_a_reasoning_field_in_every_earlier_reply(thinking: str) -> None:
    """思考时缺少这个字段，DeepSeek 会以 400 拒绝请求。"""
    config = _config(thinking_protocol="deepseek_thinking_type", thinking=thinking)
    model = models.chat_model(config.providers[0], config.profiles[0], "sk-test-key")
    history = [HumanMessage("一"), AIMessage("二"), HumanMessage("三")]
    messages = model._get_request_payload(history)["messages"]
    assert ("reasoning_content" in messages[1]) is (thinking == "every_step")
    assert "reasoning_content" not in messages[0]


@pytest.mark.parametrize(
    ("changes", "variables", "expected"),
    [
        ({}, {"HTTPS_PROXY": "http://10.0.0.1:8080"}, "http://10.0.0.1:8080"),
        ({"proxy_url": "http://127.0.0.1:7890"}, {}, "http://127.0.0.1:7890"),
        ({}, {"HTTPS_PROXY": "http://10.0.0.1:8080", "NO_PROXY": "deepseek.com"}, None),
        ({"base_url": "http://127.0.0.1:8000/v1"}, {"HTTP_PROXY": "http://10.0.0.1:8080"}, None),
        (
            {"proxy_url": "http://127.0.0.1:7890"},
            {"ALL_PROXY": "socks5://127.0.0.1:7891"},
            "http://127.0.0.1:7890",
        ),
    ],
    ids=["environment", "configured", "bypassed", "local", "socks"],
)
def test_requests_go_through_the_right_proxy(
    monkeypatch: pytest.MonkeyPatch,
    changes: dict,
    variables: dict,
    expected: str | None,
) -> None:
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    used = []
    monkeypatch.setattr(models, "connection", lambda proxy: used.append(proxy) or _nowhere())
    config = _config(**changes)
    models.chat_model(config.providers[0], config.profiles[0], "sk-test-key")
    assert used == [expected]


@pytest.mark.parametrize(
    ("silent_s", "total_s"), [(0.05, 30.0), (30.0, 0.05)], ids=["silence", "total"]
)
async def test_a_service_that_never_answers_is_given_up_in_the_configured_time(
    monkeypatch: pytest.MonkeyPatch, silent_s: float, total_s: float
) -> None:
    """静默时限与整次请求的时限都按用户写明的使用，哪个先到就用哪个。"""

    async def stuck(_: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(30)
        return httpx2.Response(200)

    monkeypatch.setattr(models, "connection", lambda _: httpx2.MockTransport(stuck))
    config = _config()
    limits = {"io_timeout_seconds": silent_s, "timeout_seconds": total_s}
    profile = config.profiles[0].model_copy(update=limits)
    model = models.chat_model(config.providers[0], profile, "sk-test-key", retries=0)
    request = ModelRequest(
        model="m", messages=({"role": "user", "content": "hi"},), max_output_tokens=9, timeout_s=60
    )
    async with asyncio.timeout(10):
        with pytest.raises(AgentWeftError) as given_up:
            await LangChainModel(lambda _: model).complete(request)
    assert given_up.value.code is ErrorCode.UPSTREAM_TIMEOUT


def _nowhere() -> httpx2.MockTransport:
    return httpx2.MockTransport(lambda _: httpx2.Response(200))
