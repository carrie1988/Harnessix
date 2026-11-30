"""Thread的归约入口：把有序事件逐条校验并归约为新的不可变Thread。

`apply_event`自己校验Thread级规则（首事件、序号连续、归档、活跃Turn唯一、各类ID唯一），再按载荷
类型分派给`turn_reducer`、`item_reducer`与`compaction_reducer`。在线提交与离线重放走同一个函数：
同一串事件总是归约出同一个Thread，不满足规则的事件以`KernelError("invalid_event")`拒绝。

Thread级状态：
- 创建：序号 1 的`ThreadCreated`或`ThreadForked`建立空Thread，`active_turn_id`为None。
- 空闲 → 有活跃Turn：`TurnStarted`在`active_turn_id`为None时新建Turn并设为活跃。
- 有活跃Turn → 空闲：活跃Turn到达终态（`TERMINAL_TURNS`）时`active_turn_id`清空。
- 空闲 → 已归档：`ThreadArchived`写入归档记录；归档是终态，之后任何事件都被拒绝。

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
# 与`model_invariants._RETRYABLE_SOURCE_STATUSES`取值相同：这里用于逐条归约，那里用于Thread合同
# 校验。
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
    # 首事件：还没有Thread，只能创建或Fork。
    if thread is None:
        return _create_thread(event)
    # 1. Thread级身份与顺序检查。
    # 防止把另一个Thread的事件混入本Thread的事件流。
    require(thread.thread_id == event.thread_id, "事件属于其他 Thread")
    # 防止丢失、重复或乱序的事件被归约：序号必须严格连续，回放才确定。
    require(event.sequence == thread.sequence + 1, "事件序号存在缺口或倒序")
    # 防止Thread在第一条事件之后被再次创建或Fork，覆盖已有身份与历史。
    require(not isinstance(payload, ThreadCreated | ThreadForked), "Thread 不可重复创建或Fork")
    # 2. 归档是Thread级事件，不经过Turn归约。
    if isinstance(payload, ThreadArchived):
        return _archive_thread(thread, event, payload)
    # 3. 其余事件都是Turn级事件。
    # 防止已归档的Thread继续开始或推进Turn；归档是Thread的终态。
    require(thread.archive is None, "归档Thread不可修改")
    # 除创建、Fork与归档外，每个事件都必须绑定一个Turn，才能找到它要修改的Turn。
    require(event.turn_id is not None, "Turn 事件缺少 turn_id")
    assert event.turn_id is not None
    # 除`turns`等通用字段外还要写回Thread的字段；只有发布Compaction活动窗口时非空。
    thread_updates: dict[str, object] = {}
    if isinstance(payload, TurnStarted):
        turn = _start_turn(thread, event, event.turn_id, payload)
        turns = (*thread.turns, turn)
    else:
        turn, thread_updates = _apply_to_active_turn(thread, event, event.turn_id)
        turns = tuple(turn if t.turn_id == turn.turn_id else t for t in thread.turns)
    # 4. 写回Turn；Turn到达终态时清空`active_turn_id`。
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

    ThreadForked的快照写入`fork_snapshot`；快照内的继承历史已由快照合同自身的校验器核对。

    Args:
        event: Thread的第一条事件，`sequence`必须为 1。

    Returns:
        没有Turn、`sequence`为 1、创建与更新时间都等于事件时间的新Thread。

    Raises:
        KernelError: `invalid_event`，序号不是 1、载荷不是创建或Fork、或事件绑定了Turn。
    """
    payload = event.payload
    # 防止从中间截断的事件流被当成完整Thread重放。
    require(event.sequence == 1, "首事件 sequence 必须为 1")
    # 防止在Thread不存在时归约Turn事件或归档事件。
    require(isinstance(payload, ThreadCreated | ThreadForked), "首事件必须创建或Fork Thread")
    # 创建与Fork发生在任何Turn之前，绑定Turn ID的首事件是伪造的。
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
        带归档记录的Thread；`sequence`与`updated_at`取这条事件的值。

    Raises:
        KernelError: `invalid_event`，事件绑定了Turn、Thread已经归档或仍有活跃Turn。
    """
    # 归档是Thread级操作，绑定Turn ID的归档事件不合法。
    require(event.turn_id is None, "归档事件不能绑定Turn")
    # 防止重复归档改写第一次归档的序号、时间与原因。
    require(thread.archive is None, "Thread已经归档")
    # 防止归档时留下仍在运行、之后再也无法结束的Turn。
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
        状态为`ACCEPTED`、没有Item的新Turn；调用方负责把它追加到Thread并设为活跃Turn。

    Raises:
        KernelError: `invalid_event`，Thread已有活跃Turn、Turn ID或`request_id`重复，或重试来源
            不合法。
    """
    # 同一Thread同一时刻只能有一个活跃Turn，防止两个Turn交错写入Item。
    require(thread.active_turn_id is None, "同一 Thread 已存在活跃 Turn")
    # 防止新Turn复用已有Turn ID，使后续事件无法确定修改哪个Turn。
    require(all(t.turn_id != turn_id for t in thread.turns), "Turn ID 已存在")
    # `request_id`是提交请求的幂等键，同一请求不能开出第二个Turn。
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
        payload: 带重试来源的TurnStarted载荷，`retry_of_turn_id`不为None。

    Raises:
        KernelError: `invalid_event`，事件版本低于 17，或来源不满足上述条件。
    """
    # v17之前的事件格式没有重试来源，旧版本事件不能携带这项语义。
    require(event.schema_version >= 17, "Turn Retry来源需要Agent Event v17")
    # Thread里还没有任何Turn时没有可以重试的来源。
    require(bool(thread.turns), "Turn Retry来源不存在")
    source = thread.turns[-1]
    # 防止跳过较新的Turn去重试更早的Turn，打乱Thread的历史顺序。
    require(source.turn_id == payload.retry_of_turn_id, "只能重试最新Turn")
    # 防止重试仍在运行或已经成功完成的Turn。
    require(source.status in _RETRYABLE_TURN_STATUSES, "Turn Retry来源状态不可重试")
    # 来源留下效果未知的工具结果时，重试可能重复执行已经生效的副作用。
    require(not has_unknown_effect(source.items), "存在未知工具效果，禁止Turn Retry")


def _apply_to_active_turn(
    thread: Thread, event: AgentEvent, turn_id: UUID
) -> tuple[Turn, dict[str, object]]:
    """把Turn级事件归约到当前活跃Turn上。

    流程：
    1. 事件必须绑定当前活跃Turn，且Turn不在终态。
    2. Turn有开放的Compaction时，只接受Compaction账本事件和转入`CANCELLING`的状态迁移。
    3. `CompactionWindowActivated`由`activate_compaction_window`核对后写回Thread级的窗口链，
       Turn不变；其余载荷交给`_reduce_turn_payload`更新Turn。

    Args:
        thread: 归约到上一条事件的Thread。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        turn_id: 事件绑定的Turn ID。

    Returns:
        更新后的Turn，以及需要同时写回Thread的字段（只有发布活动窗口时非空，包含
        `compaction_windows`与`active_compaction_window_id`）。

    Raises:
        KernelError: `invalid_event`，事件不满足Turn级或Item级的归约规则。
    """
    payload = event.payload
    # 防止事件修改已经结束的旧Turn或不存在的Turn。
    require(thread.active_turn_id == event.turn_id, "不能修改非活跃 Turn")
    turn = get_turn(thread, turn_id)
    # 防止已到达终态的Turn被重新推进；正常情况下终态Turn已不是活跃Turn，这里是第二道防线。
    require(turn.status not in TERMINAL_TURNS, "终态不可重开")
    if any(c.status in COMPACTION_OPEN for c in turn.compactions):
        is_cancelling_turn = (
            isinstance(payload, TurnStateChanged) and payload.status == TurnStatus.CANCELLING
        )
        # 开放的Compaction冻结了来源历史，期间写入其他事件会让摘要候选与Session事实不一致。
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
        更新后的Turn；载荷类型不在分派表里时原样返回。

    Raises:
        KernelError: `invalid_event`，Item ID或模型尝试ID在Thread内重复，或下游归约函数拒绝事件。
    """
    payload = event.payload
    if isinstance(payload, TurnStateChanged):
        return _change_state(thread, turn, event, payload)
    if isinstance(payload, ItemStarted):
        # Item ID在整个Thread（含Fork继承的历史）内唯一，防止新Item与已有Item混淆。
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
            # 模型尝试ID在整个Thread内唯一（含Compaction摘要请求），防止用量重复记账。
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
    """判断`item_id`既不在模型历史（含Fork继承的Item）里，也不在本Thread任何Turn的Item里。

    Args:
        thread: 归约到上一条事件的Thread。
        item_id: 要开始的新Item的ID。

    Returns:
        ID没有被用过时为True；与任一已有Item重复时为False。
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
        `usage_step`更新为本步骤、`usage`按上述规则更新后的Turn。

    Raises:
        KernelError: `invalid_event`，不在`CALLING_MODEL`、步骤不是当前步骤、重复记账，或与尝试事实
            不一致。
    """
    # 响应用量属于一次模型调用，只能在`CALLING_MODEL`期间记录。
    require(turn.status == TurnStatus.CALLING_MODEL, "用量只能在模型步骤内记录")
    # 防止把用量记到过去或未来的模型步骤上。
    require(payload.step == turn.model_steps, "用量不属于当前模型步骤")
    # 每个模型步骤只记一次完整响应用量，防止重复累加。
    require(payload.step > turn.usage_step, "用量重复记账")
    # 本步骤的全部模型尝试，按开始顺序；为空表示本步骤没有尝试记录（v4之前的事件不能携带模型尝试，
    # 总是这种情况）。
    attempts = [a for a in turn.model_attempts if a.step == payload.step]
    if attempts:
        last = attempts[-1]
        # 有尝试记录时，完整响应必须来自最后一次以`completed`结束的尝试。
        require(last.status == "completed", "模型响应完成前必须结算成功尝试")
        # 防止响应用量与尝试观测到的用量不同，造成两套账目。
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

    流程：
    1. 逐条检查`event_id`没有在本次重放中出现过，再交给`apply_event`归约；任何一条失败都立即抛出，
       不返回部分结果。
    2. 序列为空时抛出`empty_transcript`。
    3. 对最终Thread检查每个目录拒绝都已配对固定结果（`require_closed_rejections`）：逐条归约允许暂未
       配对的前缀，完整历史不允许。

    Args:
        events: 一个Thread从序号 1 开始的全部事件，按序号排列；只遍历一次，可以是生成器。

    Returns:
        归约完最后一条事件后的Thread。

    Raises:
        KernelError: `invalid_event`，`event_id`重复、事件不满足归约规则或目录拒绝没有闭合；
            `empty_transcript`，没有任何事件。
    """
    # 归约到目前为止的Thread；还没有归约任何事件时为None。
    thread: Thread | None = None
    # 本次重放已经见过的`event_id`，用来拒绝重复事件。
    seen: set[UUID] = set()
    # 1. 逐条检查并归约。
    for event in events:
        # 防止同一事件在事件流里出现两次（例如重复写入）后被归约两遍。
        require(event.event_id not in seen, "重放事件 ID 重复")
        seen.add(event.event_id)
        thread = apply_event(thread, event)
    # 2. 空序列不能产生Thread。
    if thread is None:
        raise KernelError("empty_transcript", "Transcript 为空")
    # 3. 完整历史里的目录拒绝必须全部闭合。
    from harnessix.thread.tool_rejections import require_closed_rejections

    require_closed_rejections(thread)
    return thread
