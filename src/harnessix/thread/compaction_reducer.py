"""Compaction账本事件与活动窗口发布的归约规则。

一次Compaction在Turn里留下一条`CompactionRecord`，同一Turn同一时刻至多一条开放记录（状态属于
`COMPACTION_OPEN`，即`planned`或`sampling`）。记录的状态与迁移：
- （无记录）→ `planned`：`CompactionPlanned`，只能在`PREPARING_CONTEXT`、目标步骤冻结模型历史之前。
- `planned` → `sampling`：`CompactionAttemptStarted`发起唯一一次摘要请求。
- `sampling` → `sampling`：`CompactionUsageObserved`与`CompactionAttemptFinished`结算请求，状态
  不变。
- `sampling` → `summarized`：`CompactionSummarized`，要求请求已以`completed`结算。
- `planned`或`sampling` → `failed`、`cancelled`或`interrupted`：`CompactionRejected`，要求请求
  （如有）不在运行中；拒绝也可以发生在请求之前。
- `summarized`、`failed`、`cancelled`、`interrupted`是终态，之后不再接受账本事件。

每个账本事件都用`context.compaction`从Session事实重算计划或候选并要求一致；摘要请求的用量计入Turn
用量（Provider报告的Token数）。`CompactionWindowActivated`发布已摘要的候选（记录本身不变），此后
模型历史改用活动窗口。不满足规则时以`KernelError("invalid_event")`拒绝。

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
    """与`reducer_support.require`相同：条件不成立时以`invalid_event`拒绝事件。

    Args:
        condition: 前提是否成立；为False时拒绝事件。
        message: 拒绝时写入`KernelError`的中文说明。

    Raises:
        KernelError: `condition`为False时抛出，错误码`invalid_event`，消息为`message`。
    """
    if not condition:
        raise KernelError("invalid_event", message)


def _before_deadline(turn: Turn, event: AgentEvent) -> None:
    """要求事件时间落在Turn创建与时间预算截止之间，否则拒绝事件。

    允许区间是[`turn.created_at`, `turn.created_at` + `turn.budget.timeout_seconds` 秒)：等于创建
    时间可以，等于截止点不可以。规划、发起摘要请求与提交候选都要求在这个区间内；用量结算与拒绝不要求，
    因为请求已经发出，取消或超时之后仍要记账。

    Args:
        turn: 提供创建时间与时间预算的当前活跃Turn。
        event: 正在归约的事件，取它的`occurred_at`。

    Raises:
        KernelError: 事件时间不在区间内时抛出，错误码`invalid_event`。
    """
    # 防止早于Turn创建或超过Turn时限的事件继续推进Compaction。
    _require(
        turn.created_at
        <= event.occurred_at
        < turn.created_at + timedelta(seconds=turn.budget.timeout_seconds),
        "摘要请求超过Turn时间边界",
    )


def _planned(thread: Thread, turn: Turn, event: AgentEvent, payload: CompactionPlanned) -> Turn:
    """归约CompactionPlanned：在PREPARING_CONTEXT、目标步骤冻结模型历史之前新建planned记录。

    计划必须能由当前Session事实重算得出，随计划提交的视图决定一并记入Turn。

    流程：
    1. 检查Turn阶段、时间、记录数量上限、`compaction_id`唯一、没有开放记录且目标步骤没有规划过，
       目标步骤的模型历史与Context也还没有冻结。
    2. 用`replay_compaction_plan`从当前Thread重算计划，重算失败转为`invalid_event`；重算出的新视图
       决定必须与事件给出的相同。
    3. 新建`planned`记录，记下规划时的Turn用量（之后核对候选时据此还原来源状态）。

    Args:
        thread: 归约到上一条事件的Thread，计划据此重算。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供序号与发生时间。
        payload: 规划事件，给出计划与随计划冻结的视图决定。

    Returns:
        追加了`planned`记录与视图决定的Turn。

    Raises:
        KernelError: 任一检查不满足或计划无法重算时抛出，错误码`invalid_event`。
    """
    # 1. 规划前提：阶段、时间、数量上限、ID唯一、没有开放记录、目标步骤输入尚未冻结。
    # Compaction改变下一次模型调用的输入，只能在准备阶段规划。
    _require(turn.status == TurnStatus.PREPARING_CONTEXT, "压缩只能在准备阶段规划")
    _before_deadline(turn, event)
    # 与`Turn.compactions`的`max_length=1000`一致：先以`invalid_event`拒绝，而不是让第1001条记录在合
    # 同校验时失败。
    _require(len(turn.compactions) < 1000, "压缩运行数量超过硬上限")
    # `compaction_id`在整个Thread内唯一，账本事件按它找到记录。
    _require(
        all(
            c.plan.compaction_id != payload.plan.compaction_id
            for t in thread.turns
            for c in t.compactions
        ),
        "压缩ID在Thread内重复",
    )
    # 同一Turn同一时刻至多一条开放记录，同一模型步骤只规划一次。
    _require(
        all(
            c.status not in COMPACTION_OPEN and c.plan.model_step != payload.plan.model_step
            for c in turn.compactions
        ),
        "已有开放压缩或目标步骤已规划",
    )
    # 目标步骤的输入一旦冻结就不能再被压缩改变。
    _require(
        all(i.model_step != payload.plan.model_step for i in turn.model_history_inspections)
        and all(i.model_step != payload.plan.model_step for i in turn.context_inspections),
        "模型历史或Context冻结后不能开始压缩",
    )
    # 2. 从当前Session事实重算计划；重算失败说明计划不能由事实得出。
    try:
        prepared = replay_compaction_plan(thread, payload.plan)
    except (KernelError, ValueError):
        raise KernelError("invalid_event", "压缩计划无法由Session事实验证") from None
    # 随计划冻结的视图决定必须与重算结果相同，防止伪造摘要来源。
    _require(prepared.model_history.new_decisions == payload.decisions, "压缩来源决定不一致")
    # 3. 新建`planned`记录，记下规划时的Turn用量。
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
    """还原规划时刻的Thread，作为重算摘要候选的来源。

    `replay_compaction_candidate`要求Thread的`sequence`等于计划的`source_event_sequence`，且来源历史
    与规划时相同。规划之后Turn里多了这条记录、用量也可能增加，所以这里构造一份Thread副本：
    1. 从Turn的`compactions`里去掉这条记录；
    2. Turn用量还原为记录里的`input_tokens_before`与`output_tokens_before`；
    3. Thread的`sequence`改为`record.plan.source_event_sequence`。

    只供账本候选核对与活动窗口发布使用（本模块与`agent.compaction_runner`）：调用方已确认记录属于
    当前Turn、之后只有本次Compaction的账本事件（开放期间其他事件被`reducer`拒绝），所以还原出的
    Thread与规划时一致。

    Args:
        thread: 当前Thread（归约到上一条事件）。
        turn: 记录所在的当前活跃Turn。
        record: 要核对的Compaction记录。

    Returns:
        还原到规划时刻的Thread副本；输入的Thread与Turn不被修改。
    """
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
    # 账本事件的时间不能早于Thread上一条事件，记录的时间顺序才可信。
    _require(event.occurred_at >= thread.updated_at, "摘要事件时间不可倒序")
    payload = event.payload
    # 1. 规划新建记录，其余事件推进已有记录。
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
    # 规划之外的账本事件只能在准备阶段或取消期间到达；取消期间仍要结算已经发出的请求。
    _require(
        turn.status in {TurnStatus.PREPARING_CONTEXT, TurnStatus.CANCELLING},
        "不在摘要结算状态",
    )
    # 2. 找到事件指向的开放记录。
    record = next(
        (c for c in turn.compactions if c.plan.compaction_id == payload.compaction_id), None
    )
    # 防止向不存在或已经结束的记录追加账本事件。
    _require(record is not None and record.status in COMPACTION_OPEN, "压缩未规划或已结束")
    assert record is not None
    # 账本事件不能早于记录的规划时间。
    _require(event.occurred_at >= record.created_at, "摘要事件早于计划")
    # 3. 按事件类型推进记录；只有结算事件会改变Turn用量（Provider报告的Token数）。
    usage = turn.usage
    if isinstance(payload, CompactionAttemptStarted):
        record = _start_attempt(thread, turn, event, record, payload)
    elif isinstance(payload, CompactionUsageObserved | CompactionAttemptFinished):
        record, usage = _settle_attempt(turn, event, record, payload)
    elif isinstance(payload, CompactionSummarized):
        record = _summarize(thread, turn, event, record, payload)
    else:
        record = _reject(event, record, payload)
    # 4. `model_copy`不做校验，这里按合同重新校验推进后的记录（时间、阶段与字段一致）。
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

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # Turn进入取消后不再发出新的摘要请求。
    _require(turn.status == TurnStatus.PREPARING_CONTEXT, "取消后不能发起摘要请求")
    _before_deadline(turn, event)
    # 每次Compaction只发一次摘要请求，失败后以拒绝结束，不在同一记录里重试。
    _require(record.status == "planned", "摘要只允许单次请求")
    # 已记账Token（Provider报告的Token数）达到`budget.max_tokens`时不能再发起摘要请求。
    _require(turn.usage.total_tokens < turn.budget.max_tokens, "摘要已知Token预算耗尽")
    # 摘要请求记在计划的目标步骤上，索引固定为 1（只有一次请求）。
    _require(
        payload.event.step == record.plan.model_step and payload.event.index == 1,
        "摘要请求与目标步骤或索引不一致",
    )
    # Thread全部Turn里需要记账的模型请求，含普通模型尝试与各次摘要请求。
    accounted = [a for t in thread.turns for a in t.accounted_attempts]
    # 尝试ID在整个Thread内唯一（含普通模型尝试），防止用量重复记账。
    _require(
        all(a.attempt_id != payload.event.attempt_id for a in accounted), "尝试ID在Thread内重复"
    )
    # Thread里同一时刻至多一个运行中的模型请求，防止并发请求重复计费。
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
        (更新了尝试的记录, 加上差额后的Turn用量)；用量是Provider报告的Token数。

    Raises:
        KernelError: `invalid_event`，请求还没开始、观测早于请求，或`settle_observation`拒绝观测。
    """
    # 防止结算从未发出的摘要请求。
    _require(record.attempt is not None, "摘要请求尚未开始")
    assert record.attempt is not None
    # 用量观测与结束不能早于请求开始时间。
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

    Raises:
        KernelError: `invalid_event`，任一检查不满足或候选无法重算。
    """
    # Turn进入取消后不再接受摘要候选，记录只能以拒绝结束。
    _require(turn.status == TurnStatus.PREPARING_CONTEXT, "取消后不能提交摘要候选")
    _before_deadline(turn, event)
    # 只有以`completed`结算的请求才产生可用的摘要。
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
    # 候选的摘要与大小必须由计划与摘要重算得出，防止伪造压缩后的历史。
    _require(
        candidate.history_sha256 == payload.candidate_history_sha256
        and candidate.history_utf8_bytes == payload.candidate_history_tokens,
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

    Raises:
        KernelError: 摘要请求仍在运行时抛出，错误码`invalid_event`。
    """
    # 防止记录结束后留下仍在运行、无法再记账的摘要请求。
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

    流程：
    1. Turn在`PREPARING_CONTEXT`，窗口的目标步骤还没有冻结模型历史与Context。
    2. 窗口对应的记录是`summarized`、带摘要，且它的结束事件就是上一条事件
       （`finished_event_sequence == thread.sequence`）。
    3. 窗口ID在Thread内唯一。
    4. 从规划时刻的来源（`compaction_source`）重算候选，再用`build_compaction_window`重建窗口；重算
       失败转为`invalid_event`；重建结果必须与事件里的窗口相等。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，序号与发生时间写入重建的窗口。
        payload: 窗口发布事件。

    Returns:
        重建出的窗口（与事件里的窗口相等）；调用方把它追加到Thread的窗口链并设为活动窗口。

    Raises:
        KernelError: `invalid_event`，任一检查不满足或窗口不能由Session事实验证。
    """
    # 窗口改变下一次模型调用的输入，只能在准备阶段发布。
    _require(turn.status == TurnStatus.PREPARING_CONTEXT, "活动窗口只能在准备阶段发布")
    # 目标步骤的输入一旦冻结就不能再被窗口改变。
    _require(
        all(i.model_step != payload.window.model_step for i in turn.model_history_inspections)
        and all(i.model_step != payload.window.model_step for i in turn.context_inspections),
        "模型历史或Context冻结后不能发布窗口",
    )
    # 窗口依据的Compaction记录；不存在时为None，由下一项检查拒绝。
    record = next(
        (
            record
            for record in turn.compactions
            if record.plan.compaction_id == payload.window.compaction_id
        ),
        None,
    )
    # 窗口必须紧跟它所依据的摘要结束事件发布，中间有其他事件时候选可能已经过期。
    _require(
        record is not None
        and record.status == "summarized"
        and record.summary is not None
        and record.finished_event_sequence == thread.sequence,
        "窗口候选不是当前最新已结算摘要",
    )
    assert record is not None and record.summary is not None
    # 窗口ID在Thread内唯一，窗口链按它连接。
    _require(
        all(window.window_id != payload.window.window_id for window in thread.compaction_windows),
        "窗口ID在Thread内重复",
    )
    # 从规划时刻的来源重算候选并重建窗口。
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
    # 窗口必须逐字等于从Session事实重建的结果，防止伪造模型历史。
    _require(payload.window == expected, "活动窗口内容与Session事实不一致")
    return expected
