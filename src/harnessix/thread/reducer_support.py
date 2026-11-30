"""Reducer共用的查询与守卫：未结算调用、Turn查找、事件拒绝，以及旧Process Action投影的一致性校验。

只读Thread投影，不提交状态，也不执行外部副作用。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.domain.models import (
    ALLOWED_ACTION_TRANSITIONS,
    ActionStatus,
    ApprovalOutcome,
)
from harnessix.thread.approvals import approval_for, approval_matches
from harnessix.thread.models import (
    PROCESS_RESOLVED_STATUSES,
    Item,
    ItemStatus,
    ProcessActionEffect,
    ProcessActionStateContent,
    ProcessApprovalRequestContent,
    Thread,
    ToolCallContent,
    ToolResultContent,
    Turn,
    TurnStatus,
)


def require(condition: bool, message: str) -> None:
    """条件不成立时以`KernelError("invalid_event", message)`拒绝当前事件。"""
    if not condition:
        raise KernelError("invalid_event", message)


def is_recovery_effect(content: ToolResultContent) -> bool:
    """判断专用或统一副作用证据是否来自恢复路径。

    Args:
        content: Tool Result内容。

    Returns:
        任一效果证据来自恢复路径时为True。
    """

    return (
        (content.patch is not None and content.patch.origin == "recovery")
        or (content.patch_batch is not None and content.patch_batch.origin == "recovery")
        or (content.trusted_action is not None and content.trusted_action.origin == "recovery")
    )


def has_unknown_effect(items: Iterable[Item]) -> bool:
    """items里是否有效果未知（outcome=unknown）的Tool Result；这样的Turn不能算完成，也不能重试。

    Args:
        items: 一组Item。

    Returns:
        有效果未知的Tool Result时为True。
    """
    return any(
        isinstance(item.content, ToolResultContent) and item.content.outcome == "unknown"
        for item in items
    )


def is_before_turn_deadline(turn: Turn, moment: datetime) -> bool:
    """moment是否早于Turn的时间预算截止点（创建时间加`budget.timeout_seconds`）。

    Args:
        turn: 要检查的Turn。
        moment: 要比较的时间。

    Returns:
        早于截止点时为True。
    """
    return moment < turn.created_at + timedelta(seconds=turn.budget.timeout_seconds)


def get_turn(thread: Thread, turn_id: UUID) -> Turn:
    """按ID取Thread里的Turn。

    Raises:
        KernelError: `turn_not_found`，Thread里没有该Turn。
    """
    for turn in thread.turns:
        if turn.turn_id == turn_id:
            return turn
    raise KernelError("turn_not_found", "Turn 不存在")


def pending_calls(turn: Turn) -> list[ToolCallContent]:
    """返回Turn里已完成、但还没有已完成结果的普通工具调用，按调用顺序排列。

    目录拒绝不在其中；结果只开始未完成的调用仍算未结算。Reducer要求结果按这个顺序写入：下一个
    普通Tool Result只能属于第一个未结算调用。
    """
    settled = {
        item.content.call_id
        for item in turn.items
        if isinstance(item.content, ToolResultContent) and item.status != ItemStatus.STARTED
    }
    return [
        item.content
        for item in turn.items
        if isinstance(item.content, ToolCallContent)
        and item.status == ItemStatus.COMPLETED
        and item.content.call_id not in settled
    ]


def _find_process_approval(turn: Turn, call: ToolCallContent) -> Item | None:
    """返回调用的审批Item，只有它是旧Process审批时才返回。

    Args:
        turn: 要查找的Turn。
        call: 工具调用。

    Returns:
        Process审批Item；没有审批或审批不是Process类型时为None。
    """
    item = approval_for(turn, call)
    return (
        item
        if item is not None and isinstance(item.content, ProcessApprovalRequestContent)
        else None
    )


def _list_process_effects(turn: Turn, call: ToolCallContent) -> list[ProcessActionEffect]:
    """按顺序列出调用已完成的Process Action状态观察里的效果。

    Args:
        turn: 要查找的Turn。
        call: 工具调用。

    Returns:
        效果列表；没有观察时为空列表。
    """
    return [
        item.content.effect
        for item in turn.items
        if isinstance(item.content, ProcessActionStateContent)
        and item.content.call_id == call.call_id
        and item.status == ItemStatus.COMPLETED
    ]


def _is_action_status_reachable(source: ActionStatus, target: ActionStatus) -> bool:
    """target能否从source沿ALLOWED_ACTION_TRANSITIONS经一步或多步到达；source自身不算。

    Args:
        source: 起点状态。
        target: 目标状态。

    Returns:
        可以到达时为True。
    """
    pending = list(ALLOWED_ACTION_TRANSITIONS.get(source, frozenset()))
    visited = set(pending)
    while pending:
        current = pending.pop()
        if current == target:
            return True
        for following in ALLOWED_ACTION_TRANSITIONS.get(current, frozenset()):
            if following not in visited:
                visited.add(following)
                pending.append(following)
    return False


def _validate_process_state(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    content: ProcessActionStateContent,
) -> None:
    """校验一条旧Process Action状态观察。

    要求：Turn在WAITING_ACTION且Action审批已决定并仍与调用匹配；观察绑定同一计划与Action；拒绝决定
    对应DENIED；已有结论后不再追加；新状态能从上一条观察（首条从审批投影的状态）到达。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 当前第一个未结算的工具调用。
        content: Process Action状态观察内容。
    """
    approval = _find_process_approval(turn, call)
    require(
        turn.status == TurnStatus.WAITING_ACTION
        and approval is not None
        and approval.status == ItemStatus.COMPLETED,
        "Process状态只能观察已决定的等待Action",
    )
    assert approval is not None and isinstance(approval.content, ProcessApprovalRequestContent)
    projection = approval.content
    require(
        projection.decision is not None and approval_matches(thread, turn, call, projection),
        "Process状态缺少匹配的Action审批投影",
    )
    effect = content.effect
    require(
        content.call_id == call.call_id
        and (
            effect.plan_fingerprint,
            effect.action_id,
            effect.action_fingerprint,
        )
        == (
            projection.plan.approval_fingerprint,
            projection.plan.action_id,
            projection.plan.action_fingerprint,
        ),
        "Process状态与调用计划不匹配",
    )
    assert projection.decision is not None
    require(
        (projection.decision.outcome == ApprovalOutcome.REJECTED)
        == (effect.status is ActionStatus.DENIED),
        "Process状态与Action审批决定不一致",
    )
    previous = _list_process_effects(turn, call)
    require(
        not previous or previous[-1].status not in PROCESS_RESOLVED_STATUSES,
        "Process终止状态不可追加观察",
    )
    source = previous[-1].status if previous else projection.action_status
    require(
        _is_action_status_reachable(source, effect.status)
        or (
            not previous and source == effect.status and effect.status in PROCESS_RESOLVED_STATUSES
        ),
        "Process状态观察倒退、重复或不属于原Action生命周期",
    )


def _validate_process_result(turn: Turn, call: ToolCallContent, content: ToolResultContent) -> None:
    """校验旧Process调用的Tool Result与最后一条Action结论一致。

    取消等待时没有结论，只允许写入保留原Action身份、outcome=unknown、错误为uncertain_effect的结果。
    与Process无关的调用直接通过。其余情况要求：Action审批已完成并带有决定；最后一条Action观察已是
    终止状态；结果携带的Action证据等于这条观察；结论按`_PROCESS_OUTCOME_BY_STATUS`由Action状态决定。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 当前第一个未结算的工具调用。
        content: 要开始的Tool Result内容。
    """
    approval = _find_process_approval(turn, call)
    if approval is None and content.process is None:
        return
    if approval is not None and turn.status == TurnStatus.CANCELLING and content.process is None:
        _require_cancelled_wait_result(approval, content)
        return
    require(
        approval is not None
        and approval.status == ItemStatus.COMPLETED
        and isinstance(approval.content, ProcessApprovalRequestContent)
        and approval.content.decision is not None,
        "Process结果缺少已决定的Action审批投影",
    )
    effects = _list_process_effects(turn, call)
    require(
        bool(effects) and effects[-1].status in PROCESS_RESOLVED_STATUSES, "Process结果缺少终止观察"
    )
    require(content.process is not None, "Process结果缺少Action终止证据")
    assert effects and content.process is not None
    require(
        content.process == effects[-1] and content.action_id == effects[-1].action_id,
        "Process结果与Action终止观察不一致",
    )
    expected = _PROCESS_OUTCOME_BY_STATUS[effects[-1].status.value]
    require(content.outcome == expected, "Process结果结论与Action状态不一致")


# Action终止状态对应的Tool Result结论：拒绝与失败都记为failed，需要人工介入的结论按未知效果记。
_PROCESS_OUTCOME_BY_STATUS = {
    "denied": "failed",
    "succeeded": "succeeded",
    "failed": "failed",
    "unknown": "unknown",
    "manual_intervention": "unknown",
}


def _require_cancelled_wait_result(approval: Item, content: ToolResultContent) -> None:
    """检查取消Process等待时写入的结果。

    结果必须保留原Action身份，`outcome`为`unknown`，错误码为`uncertain_effect`，且不带输出、Patch效果、
    整组效果或Diff Artifact。

    Args:
        approval: 调用的Process审批Item。
        content: 要开始的Tool Result内容。
    """
    assert isinstance(approval.content, ProcessApprovalRequestContent)
    require(
        content.outcome == "unknown"
        and content.action_id == approval.content.plan.action_id
        and content.error is not None
        and content.error.code == "uncertain_effect"
        and content.output is None
        and content.patch is None
        and content.patch_batch is None
        and content.diff_artifact is None,
        "取消Process等待必须保留原Action身份并保守标记未知效果",
    )
