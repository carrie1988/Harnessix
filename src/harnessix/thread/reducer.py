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
    ToolResultContent,
    Turn,
    TurnStarted,
    TurnStateChanged,
    TurnStatus,
    Usage,
    UsageRecorded,
)
from harnessix.thread.reducer_support import get_turn as get_turn
from harnessix.thread.reducer_support import pending_calls as pending_calls
from harnessix.thread.reducer_support import require as require
from harnessix.thread.turn_reducer import (
    _change_state,
    _model_attempt,
    _prepare_context,
    _prepare_model_history,
)


def apply_event(thread: Thread | None, event: AgentEvent) -> Thread:
    """把一条事件归约到Thread上并返回新的Thread；在线提交和离线重放使用同一套校验。

    `thread`为None时，事件必须是序号1的ThreadCreated或ThreadForked。之后的事件序号必须连续；
    Turn事件只能修改当前活跃Turn，Turn到达终态时`active_turn_id`随之清空。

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
    require(thread.thread_id == event.thread_id, "事件属于其他 Thread")
    require(event.sequence == thread.sequence + 1, "事件序号存在缺口或倒序")
    require(not isinstance(payload, ThreadCreated | ThreadForked), "Thread 不可重复创建或Fork")
    if isinstance(payload, ThreadArchived):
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
    require(thread.archive is None, "归档Thread不可修改")
    require(event.turn_id is not None, "Turn 事件缺少 turn_id")
    assert event.turn_id is not None
    thread_updates: dict[str, object] = {}
    if isinstance(payload, TurnStarted):
        require(thread.active_turn_id is None, "同一 Thread 已存在活跃 Turn")
        require(all(t.turn_id != event.turn_id for t in thread.turns), "Turn ID 已存在")
        require(
            all(t.request_id != payload.request_id for t in thread.turns),
            "request_id 已绑定其他 Turn",
        )
        if payload.retry_of_turn_id is not None:
            require(event.schema_version >= 17, "Turn Retry来源需要Agent Event v17")
            require(bool(thread.turns), "Turn Retry来源不存在")
            source = thread.turns[-1]
            require(source.turn_id == payload.retry_of_turn_id, "只能重试最新Turn")
            require(
                source.status in {TurnStatus.FAILED, TurnStatus.CANCELLED, TurnStatus.INTERRUPTED},
                "Turn Retry来源状态不可重试",
            )
            require(
                not any(
                    isinstance(item.content, ToolResultContent)
                    and item.content.outcome == "unknown"
                    for item in source.items
                ),
                "存在未知工具效果，禁止Turn Retry",
            )
        turn = Turn(
            turn_id=event.turn_id,
            request_id=payload.request_id,
            request_fingerprint=payload.request_fingerprint,
            retry_of_turn_id=payload.retry_of_turn_id,
            execution_mode=payload.execution_mode,
            budget=payload.budget,
            trace_context=payload.trace_context,
            created_at=event.occurred_at,
        )
        turns = (*thread.turns, turn)
    else:
        require(thread.active_turn_id == event.turn_id, "不能修改非活跃 Turn")
        turn = get_turn(thread, event.turn_id)
        require(turn.status not in TERMINAL_TURNS, "终态不可重开")
        if any(c.status in COMPACTION_OPEN for c in turn.compactions):
            require(
                isinstance(payload, CompactionEvent)
                or (
                    isinstance(payload, TurnStateChanged)
                    and payload.status == TurnStatus.CANCELLING
                ),
                "开放压缩期间只能推进摘要账本或取消",
            )
        if isinstance(payload, TurnStateChanged):
            turn = _change_state(thread, turn, event, payload)
        elif isinstance(payload, ItemStarted):
            require(
                all(item.item_id != payload.item_id for item in history_items(thread))
                and all(
                    item.item_id != payload.item_id
                    for turn_in_thread in thread.turns
                    for item in turn_in_thread.items
                ),
                "Item ID 在 Thread 内重复",
            )
            turn = _start_item(thread, turn, event, payload)
        elif isinstance(payload, ItemFinished):
            turn = _finish_item(turn, event, payload)
        elif isinstance(payload, ModelAttemptStarted | ModelUsageObserved | ModelAttemptFinished):
            if isinstance(payload, ModelAttemptStarted):
                require(
                    all(
                        a.attempt_id != payload.attempt_id
                        for t in thread.turns
                        for a in t.accounted_attempts
                    ),
                    "尝试 ID 在 Thread 内重复",
                )
            turn = _model_attempt(turn, event)
        elif isinstance(payload, CompactionEvent):
            turn = apply_compaction(thread, turn, event)
        elif isinstance(payload, CompactionWindowActivated):
            window = activate_compaction_window(thread, turn, event, payload)
            thread_updates = {
                "compaction_windows": (*thread.compaction_windows, window),
                "active_compaction_window_id": window.window_id,
            }
        elif isinstance(payload, ContextPrepared):
            turn = _prepare_context(turn, payload)
        elif isinstance(payload, ModelHistoryPrepared):
            turn = _prepare_model_history(thread, turn, payload)
        elif isinstance(payload, UsageRecorded):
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
            turn = turn.model_copy(
                update={
                    "usage_step": payload.step,
                    "usage": turn.usage
                    if attempts
                    else Usage(
                        input_tokens=turn.usage.input_tokens + payload.usage.input_tokens,
                        output_tokens=turn.usage.output_tokens + payload.usage.output_tokens,
                    ),
                }
            )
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
