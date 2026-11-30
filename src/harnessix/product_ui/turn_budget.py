"""产品客户端（TUI与exec）发起Turn时使用的默认预算。"""

from __future__ import annotations

from harnessix.product_ui.turn_checkpoint import INTERACTIVE_TIMEOUT_SECONDS
from harnessix.protocol.contracts import PublicBudget

# 运行时内核的Budget默认值（16步/10万Token/120秒）面向单元与持久化夹具；真实编码任务
# 平均需要数十步与数十万Token，产品客户端显式传入下列预算。墙钟包含等待人工审批的时间
# （终端界面另有安排，见interactive_turn_budget）。
# 无人值守运行的上限；累计Token含缓存命中、不等于费用，此前的100万会截断约三分之一的真实长任务。
PRODUCT_TURN_BUDGET = PublicBudget(
    max_steps=100,
    max_tokens=3_000_000,
    timeout_seconds=3_600.0,
    max_output_chars=65_536,
    max_tool_calls_per_step=32,
)

# 本地自托管端点没有价格，前缀缓存使累计输入多为重复读取（实测约80%命中缓存，200万约75步即耗尽）：
# 累计token上限放宽到600万，由步数与时限约束，步数与时限不变。
LOCAL_TURN_BUDGET = PRODUCT_TURN_BUDGET.model_copy(update={"max_tokens": 6_000_000})


# 交互模式下用户能看到费用并随时取消，累计Token不再作为任务上限；步数上限仍然生效。
# 单位是Provider报告的Token数（10亿，实际不会达到）。
UNCAPPED_TOKENS = 1_000_000_000


def turn_budget_for(pricing: str) -> PublicBudget:
    """给出无人值守运行的Turn预算：活动Profile全部是本地免费端点时放宽Token上限，否则用默认预算。

    Args:
        pricing: 活动Profile链的计价：`free`表示全部是本地自托管端点，其他值按费用未知处理。

    Returns:
        `free`时为`LOCAL_TURN_BUDGET`，否则为`PRODUCT_TURN_BUDGET`。
    """
    return LOCAL_TURN_BUDGET if pricing == "free" else PRODUCT_TURN_BUDGET


def interactive_turn_budget(pricing: str, *, cost_visible: bool) -> PublicBudget:
    """本地端点或费用可见时取消累计Token上限；费用未知的云模型保留上限。

    时限由界面的运行时间检查点负责（实际运行每满60分钟询问一次，等待审批不计），
    内核墙钟预算放到最大值，不再在第60分钟把任务判为失败。

    Args:
        pricing: 活动Profile链的计价：`free`表示全部是本地自托管端点。
        cost_visible: 活动模型有已核对的牌价、界面能显示费用时为真。

    Returns:
        时限为`INTERACTIVE_TIMEOUT_SECONDS`的产品预算；本地端点或费用可见时累计Token上限换成
        `UNCAPPED_TOKENS`，否则保留`PRODUCT_TURN_BUDGET`的300万。
    """

    interactive = PRODUCT_TURN_BUDGET.model_copy(
        update={"timeout_seconds": INTERACTIVE_TIMEOUT_SECONDS}
    )
    if pricing != "free" and not cost_visible:
        return interactive
    return interactive.model_copy(update={"max_tokens": UNCAPPED_TOKENS})
