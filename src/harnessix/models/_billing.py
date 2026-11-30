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
