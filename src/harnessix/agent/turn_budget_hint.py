"""按账本实际用量推算剩余可负担请求数；只用于模型可见提示，不参与准入或预付。

推算结果对应`ModelRequest.affordable_requests`（见`docs/modules/models.md`“可负担请求提示”）。
当前产品代码没有调用`affordable_request_hint`，只有`tests/agent/test_affordable_request_hint.py`
使用它。
"""

from __future__ import annotations

from harnessix.agent.turn_budget_compaction import require_request_slots
from harnessix.thread.models import Turn

# 推算结果的上限（请求次数）；与`ModelRequest.affordable_requests`字段的上限`le=1000`一致，
# 推算值超过它时按它封顶，保证结果总能通过请求合同的校验。
MAX_AFFORDABLE_REQUESTS = 1000


def affordable_request_hint(turn: Turn) -> int | None:
    """推算剩余Token预算按上一次请求的尺寸还够发几次请求；无可信用量时不推断。

    流程：
    1. 取本Turn用量完整的已完成主模型尝试；没有，或任何记账尝试（含压缩摘要尝试）用量不完整时
       返回None；
    2. 以最近一次的实际输入 + 输出（Provider报告的 Token 数，至少 1）为单次尺寸；输入或输出
       缺失时返回None；
    3. 结果 = min(剩余Token预算 ÷ 单次尺寸, 剩余主请求槽位, `MAX_AFFORDABLE_REQUESTS`)。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        可负担的请求次数，0 到`MAX_AFFORDABLE_REQUESTS`；没有可信用量时为None。

    Raises:
        KernelError: 由`require_request_slots`抛出：主请求槽位已耗尽（`budget_exceeded`），或有
            压缩记录标记了`unaccounted_request_possible`（未知费用的停止错误）。用量未知的尝试
            已在第 1 步返回None，不会走到这里。
    """
    completed = tuple(
        attempt
        for attempt in turn.model_attempts
        if attempt.status == "completed" and attempt.usage.completeness == "complete"
    )
    if not completed or any(
        attempt.usage.completeness != "complete" for attempt in turn.accounted_attempts
    ):
        return None
    # 最近一次用量完整的成功请求的用量，作为单次请求的尺寸。
    last = completed[-1].usage
    if last.input_tokens is None or last.output_tokens is None:
        return None
    size = max(1, last.input_tokens + last.output_tokens)
    # 剩余的累计Token预算（Provider报告的 Token 数），不小于 0。
    remaining = max(0, turn.budget.max_tokens - turn.usage.total_tokens)
    return min(remaining // size, require_request_slots(turn), MAX_AFFORDABLE_REQUESTS)
