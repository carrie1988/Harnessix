"""告诉模型它是谁：模型名与服务商来自用户配置。没有说明时，模型会按训练数据自称是别家的模型。"""

from collections.abc import Sequence
from urllib.parse import urlsplit

from harnessix.product_config.contracts import ModelProfile, ProviderDefinition
from harnessix.product_config.vendors import VENDORS, endpoint_host

# 接口主机名对应的服务商名称。
_VENDOR_NAMES = {urlsplit(vendor.base_url).hostname: vendor.name for vendor in VENDORS}


def model_identity(chain: Sequence[ModelProfile], providers: Sequence[ProviderDefinition]) -> str:
    """生成身份说明，发给模型，因此使用英文。

    Args:
        chain: 主模型与备用模型，按使用顺序排列。
        providers: 配置中的模型服务。

    Returns:
        说明。
    """
    addresses = {provider.provider_id: provider.base_url for provider in providers}
    first, *others = (_served_by(item.model, addresses[item.provider_id]) for item in chain)
    fallback = f" If it is unavailable, requests fall back to {', then '.join(others)}."
    return (
        f"Requests in this session go to {first}.{fallback if others else ''} You are running"
        " inside Harnessix Code, a coding agent. When asked which model or company you are, answer"
        " from this configuration; never claim to be a model or vendor that it does not name."
    )


def _served_by(model: str, base_url: str) -> str:
    """说明一个模型由谁提供。

    Args:
        model: 模型名。
        base_url: 接口地址。

    Returns:
        例如 `the model "qwen3.8-flash" served by 阿里云百炼 (dashscope.aliyuncs.com)`。
    """
    host = endpoint_host(base_url)
    vendor = _VENDOR_NAMES.get(host)
    return f'the model "{model}" served by {f"{vendor} ({host})" if vendor else host}'
