"""哪些user_message是Harnessix自动发出的说明（ADR 0173，Beta Issue #46）。

宿主说明落为普通的用户消息Item（模型历史里它们就是用户消息），身份由各自的模块按Turn与步骤
派生、重放确定。这里汇总全部派生规则，按身份判定，不看正文前缀：用户自己输入同样的文字仍是用户。
旧会话的说明身份规则相同，升级后导出与事件同样能区分。新增一种宿主说明时须在这里登记
（`tests/agent/test_host_notice_identity.py`核对每个调用`host_notice_events`的模块都已登记）。
"""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
from uuid import UUID

from harnessix.agent.cancelled_turn_notice import cancelled_turn_notice_item_id
from harnessix.agent.completion_guard import completion_notice_item_id
from harnessix.agent.request_notes import (
    BudgetLevel,
    budget_note_item_id,
    catalog_note_item_id,
    limits_note_item_id,
)
from harnessix.agent.session_baseline import baseline_loss_item_id, session_baseline_item_id
from harnessix.agent.step_notices import step_notice_item_id
from harnessix.agent.truncation_recovery import (
    recovery_notice_item_id,
    truncated_call_notice_item_id,
)

# Budget.max_steps的上限：每步至多一条的说明按步骤（或序号）派生，至多这么多条。
MAX_NOTICE_STEPS = 1000
# 按（Turn身份，步骤号或序号）派生身份的说明：完成守卫补发、回复恢复补发、截断调用补发、
# 工具步骤说明与目录说明；判定时对步骤号0到`MAX_NOTICE_STEPS`逐一派生。
_PER_STEP: tuple[Callable[[UUID, int], UUID], ...] = (
    completion_notice_item_id,
    recovery_notice_item_id,
    truncated_call_notice_item_id,
    step_notice_item_id,
    catalog_note_item_id,
)
# 每个Turn至多一条、只按Turn身份派生的说明：会话基线说明、基线丢失补发、取消后说明与上限说明。
# 预算关口说明按（Turn身份，关口）派生，在`_notice_ids`里单独展开。
_PER_TURN: tuple[Callable[[UUID], UUID], ...] = (
    session_baseline_item_id,
    baseline_loss_item_id,
    cancelled_turn_notice_item_id,
    limits_note_item_id,
)


def is_host_notice(turn_id: UUID | None, item_id: UUID) -> bool:
    """判断这条Item是不是本Turn里Harnessix自动发出的说明。

    只按身份判定，不看正文：用户自己输入与说明相同的文字仍算用户发言。

    Args:
        turn_id: Item所在Turn的身份；None表示Item不属于任何Turn，一律不是说明。
        item_id: 要判断的Item身份。

    Returns:
        `item_id`是本Turn任一已登记宿主说明的派生身份时为True，否则为False。
    """
    return turn_id is not None and item_id in _notice_ids(turn_id)


@lru_cache(maxsize=256)
def _notice_ids(turn_id: UUID) -> frozenset[UUID]:
    """列出一个Turn里全部可能的宿主说明身份。

    每个按步骤派生的规则展开步骤号0到`MAX_NOTICE_STEPS`，共约5000个身份；结果按Turn缓存
    （最多256个Turn），同一Turn的多条Item只计算一次。

    Args:
        turn_id: Turn身份。

    Returns:
        该Turn全部按步骤、按Turn与按预算关口派生的说明身份。
    """
    per_step = (
        derive(turn_id, step) for derive in _PER_STEP for step in range(MAX_NOTICE_STEPS + 1)
    )
    per_turn = (derive(turn_id) for derive in _PER_TURN)
    budget = (budget_note_item_id(turn_id, level) for level in BudgetLevel)
    return frozenset((*per_step, *per_turn, *budget))
