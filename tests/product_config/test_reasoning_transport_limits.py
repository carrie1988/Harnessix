"""服务端默认思考的云端模型由向导写入思考型传输限额（0.10.0b8）；运行时按配置字面使用等待时间。"""

from __future__ import annotations

from harnessix.product_config.product_contracts import ConfigurationDraft
from harnessix.product_config.wizard import build_product_config, reasons_by_default
from harnessix.product_runtime.provider_bundle import default_provider_factory

BAILIAN = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def _profile(base_url: str, model: str):
    draft = ConfigurationDraft.model_validate(
        {"provider_kind": "openai_chat", "base_url": base_url, "model": model}
    )
    config = build_product_config(draft)
    return config.providers[0], config.profiles[0]


def test_bailian_qwen38_gets_reasoning_transport_limits_without_thinking_parameters() -> None:
    for model in ("qwen3.8-flash", "qwen3.8-max"):
        assert reasons_by_default(BAILIAN, model)
        provider, profile = _profile(BAILIAN, model)
        # 2026-11-10 macOS实测：写文件工具参数整段静默生成25秒以上，30秒空闲读取会误判断线。
        assert profile.io_timeout_seconds == 180.0
        assert profile.timeout_seconds == 900.0
        assert profile.max_output_tokens == 32_768
        # 只放宽传输限额，不改请求：不声明思考协议，也不发送思考开关。
        assert provider.thinking_protocol is None
        assert profile.thinking is None


def test_other_cloud_models_keep_the_default_limits() -> None:
    for base_url, model in (
        ("https://api.openai.com/v1", "gpt-test"),
        (BAILIAN, "qwen-plus"),
    ):
        assert not reasons_by_default(base_url, model)
        _, profile = _profile(base_url, model)
        assert profile.io_timeout_seconds == 30
        assert profile.timeout_seconds == 120
        assert profile.max_output_tokens == 4096


def test_configured_timeouts_take_effect_literally() -> None:
    # 负责人2026-11-30决定：配置按字面生效。此前旧向导写下的30秒/120秒在默认思考的模型上被运行时
    # 静默放宽成180秒/900秒，用户显式写30秒/120秒也会被改掉。
    provider, profile = _profile(BAILIAN, "qwen3.8-flash")
    for io_timeout, timeout in ((30.0, 120.0), (60.0, 120.0), (180.0, 900.0)):
        chosen = profile.model_copy(
            update={"io_timeout_seconds": io_timeout, "timeout_seconds": timeout}
        )
        built = default_provider_factory(provider, chosen, "sk-test-key")
        assert (built.config.io_timeout_seconds, built.config.timeout_seconds) == (
            io_timeout,
            timeout,
        )
        assert built.config.max_output_tokens == chosen.max_output_tokens
