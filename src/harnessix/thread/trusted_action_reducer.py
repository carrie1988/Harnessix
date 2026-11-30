"""Trusted Action效果证据的归约校验；`item_reducer`写入Tool Result时调用。

Trusted Action（v20起）的效果证据记在Tool Result的`trusted_action`字段里。本模块只核对证据与调用、
审批和Turn阶段的绑定，不执行Action，也不判断结论是否成功（成功结论的证据要求见
`item_reducer._require_typed_success_evidence`）。
"""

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

    流程：
    1. 效果的`plan_id`必须等于由Thread ID、Turn ID与调用身份导出的Plan ID
       （`trusted_action_invocation_id`），且等于结果的`action_id`。
    2. 调用有审批时，审批必须是已完成的Trusted Action审批，计划ID与计划指纹都与效果相同。
    3. 执行来源（而非恢复来源）的效果只能在`EXECUTING_TOOLS`发布。

    Args:
        thread: 归约到上一条事件的Thread，提供Thread ID。
        turn: 当前活跃Turn，提供Turn ID与审批Item。
        call: 结果所属的工具调用，即当前第一个未结算调用。
        result: 要开始的Tool Result内容；`trusted_action`为None时不做任何检查。

    Raises:
        KernelError: `invalid_event`，效果与调用、审批或Turn阶段不一致。
        ValueError: 结果带效果、而调用没有`tool_fingerprint`时，由`trusted_action_invocation_id`
            原样传出（不是`KernelError`）。
    """

    effect = result.trusted_action
    if effect is None:
        return
    # 防止把另一个调用的Action效果挪到这个调用上：Plan ID由持久调用身份唯一导出。
    require(
        effect.plan_id == trusted_action_invocation_id(thread.thread_id, turn.turn_id, call)
        and result.action_id == effect.plan_id,
        "Trusted Action效果身份与调用不一致",
    )
    approval = approval_for(turn, call)
    if approval is not None:
        # 防止效果对应的计划与被批准的计划不同，或在审批决定持久化之前发布效果。
        require(
            isinstance(approval.content, TrustedActionApprovalRequestContent)
            and approval.status == ItemStatus.COMPLETED
            and approval.content.plan_id == effect.plan_id
            and approval.content.plan_fingerprint == effect.plan_fingerprint,
            "Trusted Action效果与审批计划不匹配",
        )
    # 执行路径的效果只能在执行工具阶段产生；恢复路径的效果不受此限制。
    require(
        effect.origin == "recovery" or turn.status == TurnStatus.EXECUTING_TOOLS,
        "Trusted Action执行效果只能在执行状态发布",
    )
