"""按官方牌价估算本轮费用上限；只覆盖已核对的模型，结果不是账单。

牌价核对于2026-11-10（百炼模型价格页、DeepSeek中文价格页、智谱API定价页）。公开协议没有缓存命中量，输入全部按
未命中价计算，实际费用通常更低。DeepSeek按高峰价计算；国内账户以人民币计费（余额接口返回CNY）。
只按核对过的确切型号匹配：带日期的版本可能另有价格（如百炼deepseek-v4-pro-0813的输出单价高于
deepseek-v4-pro），未登记的型号显示费用未知，避免给出偏低的“上限”。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Final, Literal

from harnessix.domain.errors import KernelError
from harnessix.product_config.codec import load_product_config
from harnessix.product_config.contracts import ProductConfigSnapshot
from harnessix.product_config.vendors import endpoint_host

# 牌价的计价单位：每百万Token；用Decimal避免金额的二进制舍入误差。
_MILLION: Final = Decimal(1_000_000)
# 产品面向中国用户，金额一律以人民币显示；只登记以人民币计费的已核对牌价。
_SYMBOLS: Final = {"CNY": "¥"}
# 费用上限越过这些档位（元）时，状态栏提醒用户可以取消。
_REMINDERS: Final = {"CNY": tuple(Decimal(item) for item in (5, 20, 50, 100, 200))}


@dataclass(frozen=True, slots=True)
class ListPrice:
    """每百万Token的牌价，来自`_LIST_PRICES`里已核对的确切型号。

    Attributes:
        currency: 币种，只有`CNY`（人民币）。
        input_per_million: 每百万输入Token的价格（元），按未命中缓存的价格登记。
        output_per_million: 每百万输出Token的价格（元）；DeepSeek按高峰价登记。
    """

    currency: Literal["CNY"]
    input_per_million: Decimal
    output_per_million: Decimal


@dataclass(frozen=True, slots=True)
class CostUpperBound:
    """按牌价算出的费用上限：币种与金额；`text()`给出状态栏文案。

    由`cost_upper_bound`创建；不扣缓存折扣，所以实际账单通常更低。

    Attributes:
        currency: 币种，只有`CNY`。
        amount: 金额（元），未舍入。
    """

    currency: Literal["CNY"]
    amount: Decimal

    def text(self, *, estimated: bool = False) -> str:
        """生成费用上限文案；越过提醒档位后提示用户可以取消。含进行中请求的估算时写“≈”。

        Args:
            estimated: 为真表示金额含进行中请求的估算，写“≈”；否则写“≤”。

        Returns:
            “费用≤¥0.1234”（金额保留4位小数）；金额不低于某个提醒档位时追加
            “ · 已超过 ¥<最高的已越过档位>，可按 Ctrl+X 取消”。
        """

        symbol = _SYMBOLS[self.currency]
        # 上限按牌价且不扣缓存折扣估算，实际账单通常更低；说明见用户手册，状态栏只放数字。
        base = f"费用{'≈' if estimated else '≤'}{symbol}{self.amount:.4f}"
        crossed = [item for item in _REMINDERS[self.currency] if self.amount >= item]
        return f"{base} · 已超过 {symbol}{crossed[-1]}，可按 Ctrl+X 取消" if crossed else base


# 阿里云百炼接口主机（`endpoint_host`把业务空间专属域名也归一到这里）。
_DASHSCOPE: Final = "dashscope.aliyuncs.com"
# DeepSeek官方接口主机。
_DEEPSEEK: Final = "api.deepseek.com"
# 智谱接口主机。
_ZHIPU: Final = "open.bigmodel.cn"
# 已核对的牌价，按（接口主机，确切型号）登记；价格是每百万Token的人民币金额。
_LIST_PRICES: Final[dict[tuple[str, str], ListPrice]] = {
    (_DEEPSEEK, "deepseek-flash"): ListPrice("CNY", Decimal("2"), Decimal("8")),
    # 旧模型名仍可调用，由Flash模型提供服务并按Flash价格计费（DeepSeek价格页注1）。
    (_DEEPSEEK, "deepseek-v4-flash"): ListPrice("CNY", Decimal("2"), Decimal("8")),
    (_DEEPSEEK, "deepseek-v4-pro"): ListPrice("CNY", Decimal("9"), Decimal("27")),
    (_DASHSCOPE, "deepseek-v4-pro"): ListPrice("CNY", Decimal("12"), Decimal("24")),
    (_DASHSCOPE, "deepseek-v4-pro-0813"): ListPrice("CNY", Decimal("9"), Decimal("27")),
    (_DASHSCOPE, "qwen3.8-max"): ListPrice("CNY", Decimal("12"), Decimal("36")),
    (_DASHSCOPE, "qwen3.8-max-0902"): ListPrice("CNY", Decimal("12"), Decimal("36")),
    (_DASHSCOPE, "qwen3.8-flash"): ListPrice("CNY", Decimal("0.8"), Decimal("2.7")),
    (_ZHIPU, "glm-5.3"): ListPrice("CNY", Decimal("8"), Decimal("28")),
    (_ZHIPU, "glm-5.3-flash"): ListPrice("CNY", Decimal("0.8"), Decimal("2.8")),
    (_ZHIPU, "glm-5.3-flashx"): ListPrice("CNY", Decimal("2"), Decimal("7")),
}


def list_price_for(base_url: str, model: str) -> ListPrice | None:
    """只返回确切型号的已核对牌价。

    Args:
        base_url: 接口地址；按`endpoint_host`取出的主机查表。
        model: 模型名，必须与登记的型号完全相同（不做前缀匹配）。

    Returns:
        已核对的牌价；主机或型号没有登记时为None（界面显示费用未知）。
    """

    return _LIST_PRICES.get((endpoint_host(base_url) or "", model))


def chain_list_price(config: Path, profile: str | None) -> ListPrice | None:
    """给出活动Profile的牌价；只有活动Profile没有回退链时才能确定价格，读不到配置时按未知处理。

    Args:
        config: 产品配置文件。
        profile: 指定的Profile；None表示配置里的默认Profile。

    Returns:
        唯一模型的已核对牌价；配置读不到、Profile链多于一个（回退后可能换模型）或型号没有登记时
        为None。
    """

    try:
        snapshot = load_product_config(config)
        if not isinstance(snapshot, ProductConfigSnapshot):
            return None
        chain = snapshot.config.profile_chain(profile)
    except (OSError, ValueError, KeyError, KernelError):
        return None
    if len(chain) != 1:
        return None
    provider = next(
        item for item in snapshot.config.providers if item.provider_id == chain[0].provider_id
    )
    return list_price_for(provider.base_url, chain[0].model)


def chain_model_name(config: Path, profile: str | None) -> str | None:
    """读出活动Profile的首选模型名，供状态栏与配置向导显示；读不到配置时返回None。

    Args:
        config: 产品配置文件。
        profile: 指定的Profile；None表示配置里的默认Profile。

    Returns:
        Profile链第一个Profile的模型名；配置读不到、格式不对或Profile不存在时为None。
    """

    try:
        snapshot = load_product_config(config)
        if not isinstance(snapshot, ProductConfigSnapshot):
            return None
        return snapshot.config.profile_chain(profile)[0].model
    except (OSError, ValueError, KeyError, IndexError, KernelError):
        return None


def cost_upper_bound(price: ListPrice, *, input_tokens: int, output_tokens: int) -> CostUpperBound:
    """按牌价计算给定用量的费用上限；输入全部按未命中缓存的单价计，所以实际费用通常更低。

    公式：金额（元）=（输入Token数×输入单价 + 输出Token数×输出单价）÷ 1,000,000。

    Args:
        price: 已核对的牌价。
        input_tokens: 输入用量，单位是Provider报告的Token数（请求进行中时可含估算值）。
        output_tokens: 输出用量，单位同上。

    Returns:
        同币种的费用上限。
    """
    amount = input_tokens * price.input_per_million + output_tokens * price.output_per_million
    return CostUpperBound(price.currency, amount / _MILLION)


def tokens_for_cost(price: ListPrice, amount: Decimal) -> int:
    """把金额上限按输入单价折算成累计Token；输入占绝大多数，输出的差额可以忽略。

    公式：Token数 = 金额 × 1,000,000 ÷ 输入单价，向下取整，至少为1。`exec --max-cost`用它把金额
    换成Turn预算的累计Token上限。

    Args:
        price: 已核对的牌价。
        amount: 金额上限（元）。

    Returns:
        累计Token上限，单位是Provider报告的Token数。
    """

    return max(1, int(amount * _MILLION / price.input_per_million))
