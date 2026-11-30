"""模型Provider适配：提取并校验Provider返回的计费元数据。"""

from __future__ import annotations

from harnessix.domain.billing import ResponseBillingMetadata


def merge_billing(
    previous: ResponseBillingMetadata,
    *,
    service_tier: object = None,
    inference_geo: object = None,
    cache_creation: object = None,
) -> ResponseBillingMetadata:
    """把一次响应里新出现的计费元数据合并到已有元数据上，并校验结果是已有元数据的后继。

    只合并非None的值；cache_creation给出5分钟与1小时缓存的创建Token。

    Args:
        previous: 本次响应到目前为止已知的计费元数据。
        service_tier: 服务端报告的服务档位；None表示本次快照没有报告。
        inference_geo: 服务端报告的推理地域（Anthropic）；None表示没有报告。
        cache_creation: Anthropic用量里的缓存创建明细对象，读取`ephemeral_5m_input_tokens`与
            `ephemeral_1h_input_tokens`（Provider报告的Token数）；None表示没有报告。

    Returns:
        合并后的计费元数据；没有新值时与`previous`内容相同。

    Raises:
        ValueError: cache_creation不是对象，或新值不合合同、与已有元数据冲突。
    """
    values = previous.model_dump()
    updates = {"service_tier": service_tier, "inference_geo": inference_geo}
    if cache_creation is not None:
        if not isinstance(cache_creation, dict):
            raise ValueError("缓存 TTL 明细必须为对象")
        updates.update(
            cache_creation_5m_tokens=cache_creation.get("ephemeral_5m_input_tokens"),
            cache_creation_1h_tokens=cache_creation.get("ephemeral_1h_input_tokens"),
        )
    values.update({field: value for field, value in updates.items() if value is not None})
    result = ResponseBillingMetadata.model_validate(values)
    result.validate_successor(previous)
    return result
