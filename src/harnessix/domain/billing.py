"""计费相关的响应元数据：Provider在响应里报告的服务档位、推理地域和缓存写入分项。

只记录观测到的原生事实，不推断平台或价格；价格绑定与费用估算在`models/pricing.py`和`models/costs.py`。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from pydantic import Field

from harnessix.domain.models import ContractModel

if TYPE_CHECKING:
    from harnessix.domain.usage import UsageObservation

# Provider原样报告的标签（服务档位、推理地域）允许的字符与长度。
BillingLabel = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:/-]+$")]
# 两类字段的演进规则不同：标签一旦出现就不能改变；计数是累计值，只能增大。
_LABELS = ("service_tier", "inference_geo")
_COUNTS = ("cache_creation_5m_tokens", "cache_creation_1h_tokens")


class ResponseBillingMetadata(ContractModel):
    """响应中观测到的原生事实，不推断平台/价格，不代表实际账单。"""

    service_tier: BillingLabel | None = None
    inference_geo: BillingLabel | None = None
    cache_creation_5m_tokens: int | None = Field(default=None, ge=0, strict=True)
    cache_creation_1h_tokens: int | None = Field(default=None, ge=0, strict=True)

    @property
    def observed(self) -> bool:
        """响应是否报告了任何计费属性。"""
        return any(getattr(self, field) is not None for field in (*_LABELS, *_COUNTS))

    def validate_successor(self, previous: ResponseBillingMetadata) -> None:
        """核对同一次尝试的后续观测没有改写或丢失已知事实。

        Raises:
            ValueError: 已知的档位或地域发生变化，或缓存写入累计值回退、丢失。
        """
        for field in _LABELS:
            before, after = getattr(previous, field), getattr(self, field)
            if before is not None and before != after:
                raise ValueError("已知响应计费属性不可改变或丢失")
        for field in _COUNTS:
            before, after = getattr(previous, field), getattr(self, field)
            if before is not None and (after is None or after < before):
                raise ValueError("缓存 TTL 累计分项不可回退或丢失")

    def validate_usage(self, usage: UsageObservation) -> None:
        """核对缓存写入的TTL分项不超过用量里已知的缓存写入总量。

        Raises:
            ValueError: 分项之和超过总量。
        """
        subtotal = (self.cache_creation_5m_tokens or 0) + (self.cache_creation_1h_tokens or 0)
        if (
            usage.cache_creation_input_tokens is not None
            and subtotal > usage.cache_creation_input_tokens
        ):
            raise ValueError("缓存 TTL 分项超过已知写入总量")
