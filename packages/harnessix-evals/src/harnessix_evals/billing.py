"""解析Provider计费上下文并形成领域观测。"""

from __future__ import annotations

from harnessix.domain.usage import ModelAttempt
from harnessix_evals.pricing import BillingContext


def resolve_billing_context(attempt: ModelAttempt, verified: BillingContext) -> BillingContext:
    """用模型响应报告的计费事实补全并核对宿主声明的计费上下文。

    仅对宿主明确声明的直连平台使用原生响应属性；不自动识别代理计费规则。

    流程：
    1. 两个输入都导出为 JSON 后重新解析，得到独立副本；
    2. 只有“请求 Provider 为`openai_chat`且宿主声明计费平台为`openai`”或“请求 Provider 为`anthropic`
       且宿主声明计费平台为`anthropic`”时才继续，否则原样返回宿主声明；
    3. 响应报告了服务等级且不是`auto`时，取它作为服务等级；
    4. Anthropic 直连时：响应报告了推理地域就取它作为区域；响应报告了 5 分钟或 1 小时缓存写入分项且
       缓存写入 Token 总数不为 0 时推断缓存写入时长：两项都报告、之和等于总数且总数大于 0 时，全部为
       1 小时写入取`1h`，全部为 5 分钟写入取`5m`，其余情况为`None`；推断为`None`而宿主声明了单一
       时长时拒绝；
    5. 每个推断出的值与宿主已声明的非空值不同时拒绝；
    6. 返回宿主声明与推断值合并后的上下文。

    Args:
        attempt: 一次模型请求的持久记录，提供 Provider、用量与响应计费元数据。
        verified: 可信宿主声明的计费上下文。

    Returns:
        合并后的计费上下文；不是直连平台时与`verified`相等。

    Raises:
        ValueError: 第 4 步无法证实宿主指定的单一缓存时长时消息为“已观测分项不能证实宿主指定的
            单一缓存 TTL”；第 5 步冲突时消息为“宿主计费上下文与响应事实冲突”。
    """
    attempt = ModelAttempt.model_validate_json(attempt.model_dump_json())
    verified = BillingContext.model_validate_json(verified.model_dump_json())
    direct_openai = attempt.provider == "openai_chat" and verified.billing_provider == "openai"
    direct_anthropic = attempt.provider == "anthropic" and verified.billing_provider == "anthropic"
    if not (direct_openai or direct_anthropic):
        return verified
    observed = attempt.billing
    updates: dict[str, object] = {}
    if observed.service_tier is not None and observed.service_tier != "auto":
        updates["service_tier"] = observed.service_tier
    if direct_anthropic:
        if observed.inference_geo is not None:
            updates["region"] = observed.inference_geo
        short, long = observed.cache_creation_5m_tokens, observed.cache_creation_1h_tokens
        total = attempt.usage.cache_creation_input_tokens
        if (short is not None or long is not None) and total != 0:
            ttl = None
            if short is not None and long is not None and total == short + long and total > 0:
                if short == 0:
                    ttl = "1h"
                elif long == 0:
                    ttl = "5m"
            if ttl is None and verified.cache_write_ttl is not None:
                raise ValueError("已观测分项不能证实宿主指定的单一缓存 TTL")
            updates["cache_write_ttl"] = ttl
    for field, value in updates.items():
        current = getattr(verified, field)
        if current is not None and current != value:
            raise ValueError("宿主计费上下文与响应事实冲突")
    return BillingContext.model_validate({**verified.model_dump(), **updates})
