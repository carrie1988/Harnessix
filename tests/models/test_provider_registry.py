"""Provider种类注册表：按协议种类构造适配器；适配器与代理传输在调用时才导入。"""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from harnessix.models import proxy as model_proxy
from harnessix.models.config import PROVIDER_KIND_TRAITS, PROVIDER_KINDS, provider_kind_traits
from harnessix.models.provider_registry import create_provider

KEY = "sk-test-key"
PROXY = "http://127.0.0.1:7890"


@pytest.fixture(autouse=True)
def no_custom_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """两种SDK的自定义Header变量会让凭据检查拒绝构造，测试进程里一律清掉。"""
    for traits in PROVIDER_KIND_TRAITS.values():
        monkeypatch.delenv(traits.custom_headers_env, raising=False)


def _config(kind: str):
    return provider_kind_traits(kind).config_model(model="fixture-model")


@pytest.mark.parametrize(
    ("kind", "adapter"),
    [("openai_chat", "OpenAIChatProvider"), ("anthropic", "AnthropicProvider")],
)
def test_each_kind_builds_its_own_adapter_with_the_given_config(kind: str, adapter: str) -> None:
    provider = create_provider(kind, _config(kind), api_key=KEY)
    try:
        assert type(provider).__name__ == adapter
        assert provider.config == _config(kind)
    finally:
        asyncio.run(provider.aclose())


@pytest.mark.parametrize(
    ("kind", "other", "expected"),
    [
        ("openai_chat", "anthropic", "OpenAIChatConfig"),
        ("anthropic", "openai_chat", "AnthropicConfig"),
    ],
)
def test_a_config_of_another_kind_is_rejected(kind: str, other: str, expected: str) -> None:
    with pytest.raises(TypeError, match=expected):
        create_provider(kind, _config(other), api_key=KEY)


def test_an_unregistered_kind_is_a_key_error() -> None:
    with pytest.raises(KeyError):
        create_provider("unregistered", _config("openai_chat"), api_key=KEY)


def test_the_proxy_address_goes_through_the_transport_builder_of_that_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str | None]] = []
    builders = {"openai_chat": "openai_proxy_transport", "anthropic": "anthropic_proxy_transport"}

    def recording(name: str):
        original = getattr(model_proxy, name)

        def build(proxy: str | None) -> object:
            seen.append((name, proxy))
            return original(proxy)

        return build

    for name in builders.values():
        monkeypatch.setattr(model_proxy, name, recording(name))
    for kind in PROVIDER_KINDS:
        for proxy in (None, PROXY):
            provider = create_provider(kind, _config(kind), api_key=KEY, proxy=proxy)
            asyncio.run(provider.aclose())

    assert seen == [(builders[kind], proxy) for kind in PROVIDER_KINDS for proxy in (None, PROXY)]


def test_importing_the_registry_loads_no_adapter_and_no_sdk() -> None:
    """注册表模块本身不加载任何SDK；构造一种协议只加载这种协议的适配器。"""
    program = (
        "import sys\n"
        "import harnessix.models.provider_registry as registry\n"
        "from harnessix.models.config import OpenAIChatConfig\n"
        "watched = ('openai', 'anthropic', 'httpx2', 'harnessix.models.openai_chat',"
        " 'harnessix.models.anthropic')\n"
        "print(sorted(name for name in watched if name in sys.modules))\n"
        f"registry.create_provider('openai_chat', OpenAIChatConfig(model='m'), api_key='{KEY}')\n"
        "print(sorted(name for name in watched if name in sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True, timeout=120
    )

    assert result.stdout.splitlines() == ["[]", "['harnessix.models.openai_chat', 'openai']"]
