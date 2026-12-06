"""新增一种模型协议只需在`harnessix.models`登记：产品装配、配置校验与冒烟验收的代码不需要改动。

测试在两张登记表（`PROVIDER_KIND_TRAITS`、`PROVIDER_CONSTRUCTORS`）里临时加入第三种协议`echo`：一个只有
共用连接字段的配置类，一个不发请求的适配器。然后走产品与冒烟验收的真实代码路径，确认它们按登记工作。

合同字段的`ProviderKind`字面量类型在类定义时已经固化，测试用`model_copy(update=...)`把已校验对象的
协议种类换成`echo`；真实新增协议时给`ProviderKind`加一个取值即可，不需要这一步。
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from types import MappingProxyType

import pytest

from harnessix.domain.cancellation import CancelToken
from harnessix.models import config as model_config
from harnessix.models import provider_registry
from harnessix.models.config import LoopbackProxyUrl, ModelHTTPConfig, ProviderKindTraits
from harnessix.models.contracts import ModelRequest, ProviderEvent
from harnessix.product_config.contracts import ProductConfigV2
from harnessix.product_config.product_contracts import ConfigurationDraft
from harnessix.product_config.wizard import build_product_config
from harnessix.product_runtime.provider_bundle import default_provider_factory
from harnessix.smoke.contracts import SmokeConfig

ENVIRONMENT_PROXY = "http://proxy.corp.example:8080"


class EchoConfig(ModelHTTPConfig):
    """第三种协议的连接配置：共用连接字段之外只有各协议都要声明的本机代理字段。"""

    proxy_url: LoopbackProxyUrl = None


class EchoProvider:
    """第三种协议的适配器：记录构造参数，不发请求。"""

    def __init__(self, config: ModelHTTPConfig, api_key: str | None, proxy: str | None) -> None:
        self.config = config
        self.api_key = api_key
        self.proxy = proxy
        self.closed = False

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncGenerator[ProviderEvent, None]:
        return
        yield

    async def __aenter__(self) -> EchoProvider:
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.closed = True


@pytest.fixture
def echo_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """新增协议的全部登记：一条静态特征，一条构造函数。"""
    traits = ProviderKindTraits(
        display_name="Echo",
        config_model=EchoConfig,
        sdk_module="echo_sdk",
        custom_headers_env="ECHO_CUSTOM_HEADERS",
        chat_completions=False,
    )
    monkeypatch.setattr(
        model_config,
        "PROVIDER_KIND_TRAITS",
        MappingProxyType({**model_config.PROVIDER_KIND_TRAITS, "echo": traits}),
    )
    monkeypatch.setattr(
        provider_registry,
        "PROVIDER_CONSTRUCTORS",
        MappingProxyType({**provider_registry.PROVIDER_CONSTRUCTORS, "echo": EchoProvider}),
    )


def _anthropic_config() -> ProductConfigV2:
    fields = {
        "provider_kind": "anthropic",
        "base_url": "https://api.anthropic.com",
        "model": "fixture-model",
    }
    return build_product_config(ConfigurationDraft.model_validate(fields))


def test_product_runtime_builds_the_new_kind_from_the_shared_connection_fields(
    echo_kind: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", ENVIRONMENT_PROXY)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    config = _anthropic_config()
    definition = config.providers[0].model_copy(update={"kind": "echo"})
    profile = config.profiles[0]

    provider = default_provider_factory(definition, profile, "sk-test-key")

    assert isinstance(provider, EchoProvider)
    assert provider.api_key == "sk-test-key"
    assert provider.proxy == ENVIRONMENT_PROXY
    assert isinstance(provider.config, EchoConfig)
    assert provider.config.base_url == definition.base_url
    assert provider.config.model == profile.model
    assert provider.config.max_output_tokens == profile.max_output_tokens
    assert provider.config.max_attempts == profile.max_attempts


def test_option_checks_name_the_new_kind_in_their_messages(echo_kind: None) -> None:
    definition = _anthropic_config().providers[0]
    with_chat_option = definition.model_copy(update={"kind": "echo", "omit_tool_choice": True})

    with pytest.raises(
        ValueError, match="^Echo不能配置OpenAI输出Token、思考协议、工具选择或紧凑工具结果参数$"
    ):
        with_chat_option.provider_options()
    assert definition.model_copy(update={"kind": "echo"}).provider_options().kind == "echo"


def test_smoke_builds_the_config_class_of_the_new_kind(echo_kind: None) -> None:
    smoke = SmokeConfig(
        provider="anthropic",
        base_url="https://smoke.invalid/v1",
        model="fixture-model",
        api_key_env="HARNESSIX_SMOKE_TEST_KEY",
    ).model_copy(update={"provider": "echo"})

    built = smoke.provider_config()

    assert isinstance(built, EchoConfig)
    assert built.model == "fixture-model"
    assert built.max_attempts == 1
    assert smoke.validate_provider_option() is smoke
