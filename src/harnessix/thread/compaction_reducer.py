"""Compaction账本事件与活动窗口发布的归约规则。

一次Compaction在Turn里留下一条`CompactionRecord`：从planned开始，发起摘要请求后进入sampling，最后落到
summarized、failed、cancelled或interrupted之一（拒绝也可以发生在请求之前）；同一时刻至多一条开放记录。每个账本事件都用`context.compaction`从Session
事实重算计划或候选并要求一致；摘要请求的用量计入Turn用量。`CompactionWindowActivated`发布已摘要的
候选，此后模型历史改用活动窗口。不满足规则时以`KernelError("invalid_event")`拒绝。

不负责：规划压缩与调用摘要模型（`context.compaction`、`agent.runtime`），也不持久化事件。
"""

from __future__ import annotations

from datetime import timedelta

from harnessix.context.compaction import replay_compaction_candidate, replay_compaction_plan
from harnessix.context.compaction_ledger_contracts import (
    COMPACTION_OPEN,
    CompactionAttemptFinished,
    CompactionAttemptStarted,
    CompactionPlanned,
    CompactionRecord,
    CompactionRejected,
    CompactionSummarized,
    CompactionUsageObserved,
)
from harnessix.context.compaction_window import build_compaction_window
from harnessix.domain.errors import KernelError
from harnessix.domain.usage import ModelAttempt
from harnessix.thread.attempt_accounting import settle_observation
from harnessix.thread.models import (
    AgentEvent,
    CompactionWindow,
    CompactionWindowActivated,
    Thread,
    Turn,
    TurnStatus,
    Usage,
)


def _require(condition: bool, message: str) -> None:
    """与`reducer_support.require`相同：条件不成立时以`invalid_event`拒绝事件。"""
    if not condition:
        raise KernelError("invalid_event", message)


def _before_deadline(turn: Turn, event: AgentEvent) -> None:
    """事件时间必须落在Turn创建与时间预算截止之间。"""
    _require(
        turn.created_at
        <= event.occurred_at
        < turn.created_at + timedelta(seconds=turn.budget.timeout_seconds),
        "摘要请求超过Turn时间边界",
    )


def _planned(thread: Thread, turn: Turn, event: AgentEvent, payload: CompactionPlanned) -> Turn:
    """归约CompactionPlanned：在PREPARING_CONTEXT、目标步骤冻结模型历史之前新建planned记录。

    计划必须能由当前Session事实重算得出，随计划提交的视图决定一并记入Turn。
    """
    _require(turn.status == TurnStatus.PREPARING_CONTEXT, "压缩只能在准备阶段规划")
    _before_deadline(turn, event)
    _require(len(turn.compactions) < 1000, "压缩运行数量超过硬上限")
    _require(
        all(
            c.plan.compaction_id != payload.plan.compaction_id
            for t in thread.turns
            for c in t.compactions
        ),
        "压缩ID在Thread内重复",
    )
    _require(
        all(
            c.status not in COMPACTION_OPEN and c.plan.model_step != payload.plan.model_step
            for c in turn.compactions
        ),
        "已有开放压缩或目标步骤已规划",
    )
    _require(
        all(i.model_step != payload.plan.model_step for i in turn.model_history_inspections)
        and all(i.model_step != payload.plan.model_step for i in turn.context_inspections),
        "模型历史或Context冻结后不能开始压缩",
    )
    try:
        prepared = replay_compaction_plan(thread, payload.plan)
    except (KernelError, ValueError):
        raise KernelError("invalid_event", "压缩计划无法由Session事实验证") from None
    _require(prepared.model_history.new_decisions == payload.decisions, "压缩来源决定不一致")
    record = CompactionRecord(
        plan=payload.plan,
        status="planned",
        input_tokens_before=turn.usage.input_tokens,
        output_tokens_before=turn.usage.output_tokens,
        created_event_sequence=event.sequence,
        created_at=event.occurred_at,
    )
    return turn.model_copy(
        update={
            "compactions": (*turn.compactions, record),
            "tool_result_view_decisions": (*turn.tool_result_view_decisions, *payload.decisions),
        }
    )


def compaction_source(thread: Thread, turn: Turn, record: CompactionRecord) -> Thread:
    """还原计划验证边界；仅供已有开放事件守卫保护的账本候选校验使用。"""
    source_turn = turn.model_copy(
        update={
            "compactions": tuple(c for c in turn.compactions if c != record),
            "usage": Usage(
                input_tokens=record.input_tokens_before,
                output_tokens=record.output_tokens_before,
            ),
        }
    )
    return thread.model_copy(
        update={
            "sequence": record.plan.source_event_sequence,
            "turns": tuple(source_turn if t.turn_id == turn.turn_id else t for t in thread.turns),
        }
    )


def apply_compaction(thread: Thread, turn: Turn, event: AgentEvent) -> Turn:
    """归约一条Compaction账本事件，返回更新后的Turn。

    摘要请求只能发起一次；请求开始与候选提交只能在PREPARING_CONTEXT且未超过时间预算，用量观测与
    请求结束在取消后仍可结算；候选必须由计划与摘要重算得出。

    步骤：
    1. 事件时间不早于Thread上一条事件。`CompactionPlanned`交给`_planned`新建记录。
    2. 其余账本事件要求Turn处于`PREPARING_CONTEXT`或`CANCELLING`，目标记录存在且仍开放，事件时间
       不早于记录的计划时间。
    3. 按事件类型推进记录：开始请求（`_start_attempt`）、结算用量或结束请求（`_settle_attempt`，
       差额计入Turn用量）、提交候选（`_summarize`）、拒绝（`_reject`）。
    4. 推进后的记录按`CompactionRecord`合同重新校验（时间、阶段与字段一致）。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 携带Compaction账本载荷的事件。

    Returns:
        更新了Compaction记录（以及摘要请求用量）的Turn。

    Raises:
        KernelError: `invalid_event`，事件不满足账本规则。
    """
    _require(event.occurred_at >= thread.updated_at, "摘要事件时间不可倒序")
    payload = event.payload
    if isinstance(payload, CompactionPlanned):
        return _planned(thread, turn, event, payload)
    assert isinstance(
        payload,
        CompactionAttemptStarted
        | CompactionUsageObserved
        | CompactionAttemptFinished
        | CompactionSummarized
        | CompactionRejected,
    )
    _require(
        turn.status in {TurnStatus.PREPARING_CONTEXT, TurnStatus.CANCELLING},
        "不在摘要结算状态",
    )
    record = next(
        (c for c in turn.compactions if c.plan.compaction_id == payload.compaction_id), None
    )
    _require(record is not None and record.status in COMPACTION_OPEN, "压缩未规划或已结束")
    assert record is not None
    _require(event.occurred_at >= record.created_at, "摘要事件早于计划")
    usage = turn.usage
    if isinstance(payload, CompactionAttemptStarted):
        record = _start_attempt(thread, turn, event, record, payload)
    elif isinstance(payload, CompactionUsageObserved | CompactionAttemptFinished):
        record, usage = _settle_attempt(turn, event, record, payload)
    elif isinstance(payload, CompactionSummarized):
        record = _summarize(thread, turn, event, record, payload)
    else:
        record = _reject(event, record, payload)
    try:
        record = CompactionRecord.model_validate(record.model_dump())
    except ValueError:
        raise KernelError("invalid_event", "摘要记录与时间或阶段不一致") from None
    return turn.model_copy(
        update={
            "usage": usage,
            "compactions": tuple(
                record if c.plan.compaction_id == record.plan.compaction_id else c
                for c in turn.compactions
            ),
        }
    )


def _start_attempt(
    thread: Thread,
    turn: Turn,
    event: AgentEvent,
    record: CompactionRecord,
    payload: CompactionAttemptStarted,
) -> CompactionRecord:
    """发起摘要请求：记录从`planned`进入`sampling`并带上尝试。

    要求：Turn仍在`PREPARING_CONTEXT`且未超过时间预算；记录还是`planned`（只允许一次请求）；
    已知Token未达预算；请求属于计划的目标步骤且索引为 1；尝试ID在Thread内唯一；Thread里没有
    未结算的请求。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        record: 仍开放的Compaction记录。
        payload: 摘要请求开始事件。

    Returns:
        进入`sampling`并带上尝试的记录。
    """
    _require(turn.status == TurnStatus.PREPARING_CONTEXT, "取消后不能发起摘要请求")
    _before_deadline(turn, event)
    _require(record.status == "planned", "摘要只允许单次请求")
    _require(turn.usage.total_tokens < turn.budget.max_tokens, "摘要已知Token预算耗尽")
    _require(
        payload.event.step == record.plan.model_step and payload.event.index == 1,
        "摘要请求与目标步骤或索引不一致",
    )
    accounted = [a for t in thread.turns for a in t.accounted_attempts]
    _require(
        all(a.attempt_id != payload.event.attempt_id for a in accounted), "尝试ID在Thread内重复"
    )
    _require(all(a.status != "running" for a in accounted), "存在未结算请求")
    attempt = ModelAttempt(
        **payload.event.model_dump(exclude={"type"}), started_at=event.occurred_at
    )
    return record.model_copy(update={"status": "sampling", "attempt": attempt})


def _settle_attempt(
    turn: Turn,
    event: AgentEvent,
    record: CompactionRecord,
    payload: CompactionUsageObserved | CompactionAttemptFinished,
) -> tuple[CompactionRecord, Usage]:
    """结算摘要请求的用量观测或结束事件，返回更新后的记录与Turn用量。

    取消之后仍可结算。请求必须已开始，观测时间不早于请求开始；`settle_observation`算出的累计差额
    加到Turn用量上。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        record: 仍开放的Compaction记录。
        payload: 摘要请求的用量观测或结束事件。

    Returns:
        (更新了尝试的记录, 加上差额后的Turn用量)。
    """
    _require(record.attempt is not None, "摘要请求尚未开始")
    assert record.attempt is not None
    _require(event.occurred_at >= record.attempt.started_at, "摘要观测早于请求")
    attempt, inputs, outputs = settle_observation(record.attempt, payload.event, event.occurred_at)
    usage = Usage(
        input_tokens=turn.usage.input_tokens + inputs,
        output_tokens=turn.usage.output_tokens + outputs,
    )
    return record.model_copy(update={"attempt": attempt}), usage


def _summarize(
    thread: Thread,
    turn: Turn,
    event: AgentEvent,
    record: CompactionRecord,
    payload: CompactionSummarized,
) -> CompactionRecord:
    """提交摘要候选：记录进入`summarized`。

    要求：Turn仍在`PREPARING_CONTEXT`且未超过时间预算；请求已成功结算；从计划与摘要重算的候选与
    事件给出的摘要和大小相同。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        record: 仍开放的Compaction记录。
        payload: 摘要候选事件。

    Returns:
        进入`summarized`并带上摘要与候选证据的记录。
    """
    _require(turn.status == TurnStatus.PREPARING_CONTEXT, "取消后不能提交摘要候选")
    _before_deadline(turn, event)
    _require(
        record.attempt is not None and record.attempt.status == "completed",
        "候选需要已结算的成功请求",
    )
    try:
        candidate = replay_compaction_candidate(
            compaction_source(thread, turn, record), record.plan, payload.summary
        )
    except (KernelError, ValueError):
        raise KernelError("invalid_event", "摘要候选无法由Session事实验证") from None
    _require(
        candidate.history_sha256 == payload.candidate_history_sha256
        and candidate.history_tokens == payload.candidate_history_tokens,
        "摘要候选指纹或Token计数不一致",
    )
    return record.model_copy(
        update={
            "status": "summarized",
            "summary": payload.summary,
            "candidate_history_sha256": payload.candidate_history_sha256,
            "candidate_history_tokens": payload.candidate_history_tokens,
            "finished_event_sequence": event.sequence,
            "finished_at": event.occurred_at,
        }
    )


def _reject(
    event: AgentEvent, record: CompactionRecord, payload: CompactionRejected
) -> CompactionRecord:
    """以`failed`、`cancelled`或`interrupted`结束记录；摘要请求（如有）必须已经结算。

    Args:
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        record: 仍开放的Compaction记录。
        payload: 拒绝事件，给出终态与失败事实。

    Returns:
        以`payload.outcome`结束的记录。
    """
    _require(
        record.attempt is None or record.attempt.status != "running",
        "拒绝候选前必须结算请求",
    )
    return record.model_copy(
        update={
            "status": payload.outcome,
            "failure": payload.failure,
            "unaccounted_request_possible": payload.unaccounted_request_possible,
            "finished_event_sequence": event.sequence,
            "finished_at": event.occurred_at,
        }
    )


def activate_compaction_window(
    thread: Thread,
    turn: Turn,
    event: AgentEvent,
    payload: CompactionWindowActivated,
) -> CompactionWindow:
    """核对并返回要发布的活动窗口。

    窗口必须对应紧挨在前的最新一次已摘要Compaction，且在目标步骤冻结模型历史与Context之前发布；
    内容必须与从候选和Session事实重建的窗口逐字相同。

    Raises:
        KernelError: `invalid_event`，窗口不能由Session事实验证。
    """
    _require(turn.status == TurnStatus.PREPARING_CONTEXT, "活动窗口只能在准备阶段发布")
    _require(
        all(i.model_step != payload.window.model_step for i in turn.model_history_inspections)
        and all(i.model_step != payload.window.model_step for i in turn.context_inspections),
        "模型历史或Context冻结后不能发布窗口",
    )
    record = next(
        (
            record
            for record in turn.compactions
            if record.plan.compaction_id == payload.window.compaction_id
        ),
        None,
    )
    _require(
        record is not None
        and record.status == "summarized"
        and record.summary is not None
        and record.finished_event_sequence == thread.sequence,
        "窗口候选不是当前最新已结算摘要",
    )
    assert record is not None and record.summary is not None
    _require(
        all(window.window_id != payload.window.window_id for window in thread.compaction_windows),
        "窗口ID在Thread内重复",
    )
    try:
        candidate = replay_compaction_candidate(
            compaction_source(thread, turn, record), record.plan, record.summary
        )
        expected = build_compaction_window(
            thread,
            record,
            candidate,
            window_id=payload.window.window_id,
            activated_event_sequence=event.sequence,
            activated_at=event.occurred_at,
        )
    except (KernelError, ValueError):
        raise KernelError("invalid_event", "活动窗口无法由候选与Session事实验证") from None
    _require(payload.window == expected, "活动窗口内容与Session事实不一致")
    return expected
