"""Trusted Action效果证据的归约校验；`item_reducer`写入Tool Result时调用。"""

from __future__ import annotations

from harnessix.thread.approvals import approval_for, trusted_action_invocation_id
from harnessix.thread.models import (
    ItemStatus,
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer_support import require


def validate_trusted_action_effect(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    result: ToolResultContent,
) -> None:
    """核对Tool Result上的Trusted Action效果属于该调用；结果不带该效果时直接通过。

    Plan ID必须由调用身份导出且等于结果的action_id；调用有审批时审批须已完成且计划一致；执行来源
    （而非恢复来源）的效果只能在EXECUTING_TOOLS发布。

    Raises:
        KernelError: `invalid_event`，效果与调用、审批或Turn阶段不一致。
    """

    effect = result.trusted_action
    if effect is None:
        return
    require(
        effect.plan_id == trusted_action_invocation_id(thread.thread_id, turn.turn_id, call)
        and result.action_id == effect.plan_id,
        "Trusted Action效果身份与调用不一致",
    )
    approval = approval_for(turn, call)
    if approval is not None:
        require(
            isinstance(approval.content, TrustedActionApprovalRequestContent)
            and approval.status == ItemStatus.COMPLETED
            and approval.content.plan_id == effect.plan_id
            and approval.content.plan_fingerprint == effect.plan_fingerprint,
            "Trusted Action效果与审批计划不匹配",
        )
    require(
        effect.origin == "recovery" or turn.status == TurnStatus.EXECUTING_TOOLS,
        "Trusted Action执行效果只能在执行状态发布",
    )
