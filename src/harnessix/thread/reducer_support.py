"""Reducer共用的查询与守卫：未结算调用、Turn查找、事件拒绝、恢复效果与未知效果的判断。

`require`是全部归约器表达“事件不满足规则”的唯一出口：条件不成立时抛出`KernelError("invalid_event")`，
调用方原样传出，不修补、不跳过事件。`pending_calls`给出“下一个结果必须属于谁”的顺序约束，供Turn与
Item归约器共用。

本模块的函数只读Thread投影，不提交状态，也不执行外部副作用。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.thread.models import (
    Item,
    ItemStatus,
    Thread,
    ToolCallContent,
    ToolResultContent,
    Turn,
)


def require(condition: bool, message: str) -> None:
    """断言一条归约前提；条件不成立时以`KernelError("invalid_event", message)`拒绝当前事件。

    归约器只读入参、返回新对象，所以拒绝发生时调用方手里的Thread仍是归约前的状态。

    Args:
        condition: 前提是否成立；为False时拒绝事件。
        message: 拒绝时写入`KernelError`的中文说明，指出事件违反了哪条规则。

    Raises:
        KernelError: `condition`为False时抛出，错误码`invalid_event`，消息为`message`。
    """
    if not condition:
        raise KernelError("invalid_event", message)


def is_recovery_effect(content: ToolResultContent) -> bool:
    """判断Tool Result携带的Trusted Action效果证据是否来自恢复路径（`origin == "recovery"`）。

    恢复路径的证据是进程重启后观察到的结果，不是本次执行产生的：Item归约器允许它在`EXECUTING_TOOLS`
    之外写入成功结果，Turn归约器不允许带它的Turn以`COMPLETED`结束。

    Args:
        content: 要检查的Tool Result内容；`trusted_action`可以为None。

    Returns:
        `trusted_action`不为None且`origin`为`recovery`时为True，否则为False。
    """

    return content.trusted_action is not None and content.trusted_action.origin == "recovery"


def has_unknown_effect(items: Iterable[Item]) -> bool:
    """判断`items`里是否有效果未知（`outcome == "unknown"`）的Tool Result。

    效果未知表示工具可能已经产生副作用，但结果不确定。含这类结果的Turn不能以`COMPLETED`或
    `CANCELLED`结束（`turn_reducer`），也不能作为Turn Retry的来源
    （`reducer._require_retry_source`），以免重复执行已经生效的副作用。

    Args:
        items: 要检查的Item序列，通常是一个Turn的全部Item；任何状态的Item都参与判断。

    Returns:
        至少有一个内容为`ToolResultContent`且`outcome`为`unknown`的Item时为True；空序列返回False。
    """
    return any(
        isinstance(item.content, ToolResultContent) and item.content.outcome == "unknown"
        for item in items
    )


def is_before_turn_deadline(turn: Turn, moment: datetime) -> bool:
    """判断`moment`是否早于Turn的时间预算截止点。

    截止点 = `turn.created_at` + `turn.budget.timeout_seconds` 秒。

    Args:
        turn: 提供创建时间与时间预算的Turn。
        moment: 要比较的带时区时刻，通常是正在归约的事件的`occurred_at`。

    Returns:
        `moment`严格早于截止点时为True；恰好等于或晚于截止点时为False。
    """
    return moment < turn.created_at + timedelta(seconds=turn.budget.timeout_seconds)


def get_turn(thread: Thread, turn_id: UUID) -> Turn:
    """按Turn ID在Thread里查找Turn。

    Args:
        thread: 要查找的Thread。
        turn_id: 要找的Turn ID。

    Returns:
        `thread.turns`里`turn_id`相同的那个Turn（Turn ID在Thread内唯一）。

    Raises:
        KernelError: Thread里没有该Turn时抛出，错误码`turn_not_found`。
    """
    for turn in thread.turns:
        if turn.turn_id == turn_id:
            return turn
    raise KernelError("turn_not_found", "Turn 不存在")


def pending_calls(turn: Turn) -> list[ToolCallContent]:
    """返回Turn里已完成、但还没有已结束结果的普通工具调用，按调用在Turn里的顺序排列。

    “普通工具调用”指`ToolCallContent` Item，且Item状态为`COMPLETED`（仍在`STARTED`的调用不算）；
    目录拒绝（`ToolCallRejectionContent`）不在其中。调用的Tool Result Item已经以`COMPLETED`、
    `FAILED`或`CANCELLED`结束时算已结算；结果只开始、仍在`STARTED`时调用仍算未结算。Reducer要求结果按这个
    顺序写入：下一个普通Tool Result、审批请求或提问只能属于返回列表的第一个调用。

    Args:
        turn: 要检查的Turn。

    Returns:
        未结算的普通工具调用内容列表；全部已结算或没有调用时为空列表。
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
