"""Thread的归约入口：把有序事件逐条校验并归约为新的不可变Thread。

`apply_event`自己校验Thread级规则（首事件、序号连续、归档、活跃Turn唯一、各类ID唯一），再按载荷
类型分派给`turn_reducer`、`item_reducer`与`compaction_reducer`。在线提交与离线重放走同一个函数：
同一串事件总是归约出同一个Thread，不满足规则的事件以`KernelError("invalid_event")`拒绝。

不负责：事件的持久化与并发控制（`harnessix.session`），也不执行任何外部副作用。
"""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from harnessix.context.compaction_ledger_contracts import COMPACTION_OPEN, CompactionEvent
from harnessix.context.contracts import ContextPrepared
from harnessix.context.tool_result_view import history_items
from harnessix.domain.errors import KernelError
from harnessix.domain.usage import (
    ModelAttemptFinished,
    ModelAttemptStarted,
    ModelUsageObserved,
)
from harnessix.thread.compaction_reducer import activate_compaction_window, apply_compaction
from harnessix.thread.item_reducer import _finish_item, _start_item
from harnessix.thread.models import (
    TERMINAL_TURNS,
    AgentEvent,
    CompactionWindowActivated,
    ItemFinished,
    ItemStarted,
    ModelHistoryPrepared,
    Thread,
    ThreadArchived,
    ThreadArchiveRecord,
    ThreadCreated,
    ThreadForked,
    Turn,
    TurnStarted,
    TurnStateChanged,
    TurnStatus,
    Usage,
    UsageRecorded,
)
from harnessix.thread.reducer_support import get_turn as get_turn
from harnessix.thread.reducer_support import has_unknown_effect
from harnessix.thread.reducer_support import pending_calls as pending_calls
from harnessix.thread.reducer_support import require as require
from harnessix.thread.turn_reducer import (
    _apply_model_attempt_event,
    _change_state,
    _record_context_inspection,
    _record_model_history_inspection,
)

# 可以作为Turn Retry来源的终态：`FAILED`、`CANCELLED`与`INTERRUPTED`；`COMPLETED`的Turn不能重试。
_RETRYABLE_TURN_STATUSES = frozenset(
    {TurnStatus.FAILED, TurnStatus.CANCELLED, TurnStatus.INTERRUPTED}
)


def apply_event(thread: Thread | None, event: AgentEvent) -> Thread:
    """把一条事件归约到Thread上并返回新的Thread；在线提交和离线重放使用同一套校验。

    `thread`为None时，事件必须是序号 1 的ThreadCreated或ThreadForked。之后的事件按以下步骤归约：

    1. 事件属于同一Thread，序号等于上一条加 1，且不是第二次创建或Fork。
    2. ThreadArchived：Thread还没有归档且没有活跃Turn时写入归档记录。归档之后任何事件都被拒绝。
    3. 其余事件必须绑定Turn。TurnStarted在没有活跃Turn时新建Turn；其他Turn事件只能修改当前活跃
       Turn，并按载荷类型交给`turn_reducer`、`item_reducer`或`compaction_reducer`。
    4. Turn到达终态时`active_turn_id`随之清空；`sequence`与`updated_at`取这条事件的值。

    结果与输入的Thread、事件共享未变化的冻结子对象（ADR 0133）；不得原地修改其中的JSON容器。

    Args:
        thread: 已归约到上一条事件的Thread；归约首事件时为None。
        event: 下一条事件。

    Returns:
        归约后的Thread；输入的Thread不被修改。

    Raises:
        KernelError: `invalid_event`，事件不满足归约规则。
    """
    payload = event.payload
    if thread is None:
        return _create_thread(event)
    require(thread.thread_id == event.thread_id, "事件属于其他 Thread")
    require(event.sequence == thread.sequence + 1, "事件序号存在缺口或倒序")
    require(not isinstance(payload, ThreadCreated | ThreadForked), "Thread 不可重复创建或Fork")
    if isinstance(payload, ThreadArchived):
        return _archive_thread(thread, event, payload)
    require(thread.archive is None, "归档Thread不可修改")
    require(event.turn_id is not None, "Turn 事件缺少 turn_id")
    assert event.turn_id is not None
    thread_updates: dict[str, object] = {}
    if isinstance(payload, TurnStarted):
        turn = _start_turn(thread, event, event.turn_id, payload)
        turns = (*thread.turns, turn)
    else:
        turn, thread_updates = _apply_to_active_turn(thread, event, event.turn_id)
        turns = tuple(turn if t.turn_id == turn.turn_id else t for t in thread.turns)
    return thread.model_copy(
        update={
            "turns": turns,
            "active_turn_id": None if turn.status in TERMINAL_TURNS else turn.turn_id,
            "sequence": event.sequence,
            "updated_at": event.occurred_at,
            **thread_updates,
        }
    )


def _create_thread(event: AgentEvent) -> Thread:
    """归约首事件：序号为 1、不绑定Turn的ThreadCreated或ThreadForked创建空Thread。

    ThreadForked的快照写入`fork_snapshot`。

    Args:
        event: 序号为 1 的首事件。

    Returns:
        新建的空Thread。
    """
    payload = event.payload
    require(event.sequence == 1, "首事件 sequence 必须为 1")
    require(isinstance(payload, ThreadCreated | ThreadForked), "首事件必须创建或Fork Thread")
    require(event.turn_id is None, "Thread 事件不能绑定 Turn")
    assert isinstance(payload, ThreadCreated | ThreadForked)
    return Thread(
        thread_id=event.thread_id,
        workspace=payload.workspace,
        sequence=1,
        fork_snapshot=payload.snapshot if isinstance(payload, ThreadForked) else None,
        created_at=event.occurred_at,
        updated_at=event.occurred_at,
    )


def _archive_thread(thread: Thread, event: AgentEvent, payload: ThreadArchived) -> Thread:
    """归约ThreadArchived：不绑定Turn、尚未归档且没有活跃Turn时写入归档记录。

    Args:
        thread: 归约到上一条事件的Thread。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: 归档载荷。

    Returns:
        带归档记录的Thread。
    """
    require(event.turn_id is None, "归档事件不能绑定Turn")
    require(thread.archive is None, "Thread已经归档")
    require(thread.active_turn_id is None, "活跃Turn结束前不能归档Thread")
    return thread.model_copy(
        update={
            "archive": ThreadArchiveRecord(
                archived_event_sequence=event.sequence,
                archived_at=event.occurred_at,
                reason=payload.reason,
            ),
            "sequence": event.sequence,
            "updated_at": event.occurred_at,
        }
    )


def _start_turn(thread: Thread, event: AgentEvent, turn_id: UUID, payload: TurnStarted) -> Turn:
    """归约TurnStarted：Thread没有活跃Turn、Turn ID与`request_id`都未被已有Turn占用时新建Turn。

    Args:
        thread: 归约到上一条事件的Thread。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        turn_id: 事件绑定的Turn ID。
        payload: TurnStarted载荷。

    Returns:
        新建的Turn。
    """
    require(thread.active_turn_id is None, "同一 Thread 已存在活跃 Turn")
    require(all(t.turn_id != turn_id for t in thread.turns), "Turn ID 已存在")
    require(
        all(t.request_id != payload.request_id for t in thread.turns),
        "request_id 已绑定其他 Turn",
    )
    if payload.retry_of_turn_id is not None:
        _require_retry_source(thread, event, payload)
    return Turn(
        turn_id=turn_id,
        request_id=payload.request_id,
        request_fingerprint=payload.request_fingerprint,
        retry_of_turn_id=payload.retry_of_turn_id,
        execution_mode=payload.execution_mode,
        budget=payload.budget,
        trace_context=payload.trace_context,
        created_at=event.occurred_at,
    )


def _require_retry_source(thread: Thread, event: AgentEvent, payload: TurnStarted) -> None:
    """检查Turn Retry的来源（v17起）：只能重试最新的Turn，它以`_RETRYABLE_TURN_STATUSES`之一结束，
    且没有留下效果未知的工具结果。

    Args:
        thread: 归约到上一条事件的Thread。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: 带重试来源的TurnStarted载荷。
    """
    require(event.schema_version >= 17, "Turn Retry来源需要Agent Event v17")
    require(bool(thread.turns), "Turn Retry来源不存在")
    source = thread.turns[-1]
    require(source.turn_id == payload.retry_of_turn_id, "只能重试最新Turn")
    require(source.status in _RETRYABLE_TURN_STATUSES, "Turn Retry来源状态不可重试")
    require(not has_unknown_effect(source.items), "存在未知工具效果，禁止Turn Retry")


def _apply_to_active_turn(
    thread: Thread, event: AgentEvent, turn_id: UUID
) -> tuple[Turn, dict[str, object]]:
    """把Turn级事件归约到当前活跃Turn上。

    事件必须绑定当前活跃Turn，且Turn不在终态。Turn有开放的Compaction时，只接受Compaction账本事件
    和转入`CANCELLING`的状态迁移。

    Returns:
        更新后的Turn，以及需要同时写回Thread的字段（只有发布活动窗口时非空）。

    Args:
        thread: 归约到上一条事件的Thread。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        turn_id: 事件绑定的Turn ID。
    """
    payload = event.payload
    require(thread.active_turn_id == event.turn_id, "不能修改非活跃 Turn")
    turn = get_turn(thread, turn_id)
    require(turn.status not in TERMINAL_TURNS, "终态不可重开")
    if any(c.status in COMPACTION_OPEN for c in turn.compactions):
        is_cancelling_turn = (
            isinstance(payload, TurnStateChanged) and payload.status == TurnStatus.CANCELLING
        )
        require(
            isinstance(payload, CompactionEvent) or is_cancelling_turn,
            "开放压缩期间只能推进摘要账本或取消",
        )
    if isinstance(payload, CompactionWindowActivated):
        window = activate_compaction_window(thread, turn, event, payload)
        window_updates: dict[str, object] = {
            "compaction_windows": (*thread.compaction_windows, window),
            "active_compaction_window_id": window.window_id,
        }
        return turn, window_updates
    return _reduce_turn_payload(thread, turn, event), {}


def _reduce_turn_payload(thread: Thread, turn: Turn, event: AgentEvent) -> Turn:
    """按载荷类型把事件交给对应的Turn级归约函数，返回更新后的Turn；未列出的载荷类型不改变Turn。

    Thread范围内的ID唯一性（Item ID、模型尝试ID）在这里检查，因为各归约函数只看得到当前Turn。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。

    Returns:
        更新后的Turn。
    """
    payload = event.payload
    if isinstance(payload, TurnStateChanged):
        return _change_state(thread, turn, event, payload)
    if isinstance(payload, ItemStarted):
        require(_is_item_id_unused(thread, payload.item_id), "Item ID 在 Thread 内重复")
        return _start_item(thread, turn, event, payload)
    if isinstance(payload, ItemFinished):
        return _finish_item(turn, event, payload)
    if isinstance(payload, ModelAttemptStarted | ModelUsageObserved | ModelAttemptFinished):
        if isinstance(payload, ModelAttemptStarted):
            is_attempt_id_unused = all(
                a.attempt_id != payload.attempt_id
                for t in thread.turns
                for a in t.accounted_attempts
            )
            require(is_attempt_id_unused, "尝试 ID 在 Thread 内重复")
        return _apply_model_attempt_event(turn, event)
    if isinstance(payload, CompactionEvent):
        return apply_compaction(thread, turn, event)
    if isinstance(payload, ContextPrepared):
        return _record_context_inspection(turn, payload)
    if isinstance(payload, ModelHistoryPrepared):
        return _record_model_history_inspection(thread, turn, payload)
    if isinstance(payload, UsageRecorded):
        return _record_usage(turn, payload)
    return turn


def _is_item_id_unused(thread: Thread, item_id: UUID) -> bool:
    """`item_id`既不在模型历史（含Fork继承的Item）里，也不在本Thread任何Turn的Item里。

    Args:
        thread: 归约到上一条事件的Thread。
        item_id: 新Item的ID。

    Returns:
        ID没有被用过时为True。
    """
    return all(item.item_id != item_id for item in history_items(thread)) and all(
        item.item_id != item_id for turn_in_thread in thread.turns for item in turn_in_thread.items
    )


def _record_usage(turn: Turn, payload: UsageRecorded) -> Turn:
    """归约UsageRecorded：在`CALLING_MODEL`记下当前模型步骤的完整响应用量，每个步骤只记一次。

    步骤有模型尝试时，用量已在尝试观测时逐次计入Turn，这里只核对它与最后一次（成功的）尝试一致；
    步骤没有尝试记录时，直接把响应用量加到Turn上。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        payload: UsageRecorded载荷。

    Returns:
        记下响应用量的Turn。
    """
    require(turn.status == TurnStatus.CALLING_MODEL, "用量只能在模型步骤内记录")
    require(payload.step == turn.model_steps, "用量不属于当前模型步骤")
    require(payload.step > turn.usage_step, "用量重复记账")
    attempts = [a for a in turn.model_attempts if a.step == payload.step]
    if attempts:
        last = attempts[-1]
        require(last.status == "completed", "模型响应完成前必须结算成功尝试")
        require(
            payload.usage.input_tokens == last.usage.input_tokens
            and payload.usage.output_tokens == last.usage.output_tokens,
            "响应用量与尝试事实不一致",
        )
        usage = turn.usage
    else:
        usage = Usage(
            input_tokens=turn.usage.input_tokens + payload.usage.input_tokens,
            output_tokens=turn.usage.output_tokens + payload.usage.output_tokens,
        )
    return turn.model_copy(update={"usage_step": payload.step, "usage": usage})


def replay(events: Iterable[AgentEvent]) -> Thread:
    """从首事件起按序重放完整事件序列，返回最终的Thread。

    除逐条归约的校验外，还拒绝重复的event_id，并在结束时要求每个目录拒绝都已配对结果——逐条归约
    允许暂未配对的前缀，完整历史不允许。

    Raises:
        KernelError: `invalid_event`，事件重复或不满足归约规则；`empty_transcript`，没有任何事件。
    """
    thread: Thread | None = None
    seen: set[UUID] = set()
    for event in events:
        require(event.event_id not in seen, "重放事件 ID 重复")
        seen.add(event.event_id)
        thread = apply_event(thread, event)
    if thread is None:
        raise KernelError("empty_transcript", "Transcript 为空")
    from harnessix.thread.tool_rejections import require_closed_rejections

    require_closed_rejections(thread)
    return thread
