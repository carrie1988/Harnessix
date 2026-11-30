"""Agent重开与终结路径中的副作用核对；禁止通过本模块启动新写入。

本模块回答恢复与终结路径上的几个只读判断，并提供一次审批消费的状态迁移：
- 停在`executing_tools`的Turn能否安全续跑（`result_resume_safe`），供`AgentRuntime`的启动恢复与
  `turn_admission.require_resumable_turn`使用；
- 已落盘的审批决定被消费时，Turn从`waiting_approval`迁回`executing_tools`
  （`consume_decided_approval`），供`ToolCallExecutor`的审批关口使用；
- 进程重启时，有没有恰好在当前序号完成摘要、尚待激活的压缩记录（`recoverable_compaction`）；
- Turn终结前，尚无结果的副作用调用由谁核对、核对不了时记为什么结果（`recover_pending_effects`），
  供`TurnFinisher.finish`使用。

这里的核对只读取持久事实或交给Trusted Action协调器只观察、对账，不执行、不重放任何工具。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from harnessix.agent.trusted_action_runtime import (
    TrustedActionSessionRuntime,
    action_owned,
    recover_trusted_action,
)
from harnessix.context.compaction_ledger_contracts import CompactionRecord
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.models import EffectClass
from harnessix.thread.models import (
    ItemStatus,
    QuestionAnswerContent,
    Thread,
    ToolCallContent,
    ToolResultContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer_support import pending_calls

# 提交一次Turn状态迁移的函数，参数依次是Thread ID、Turn ID与目标状态，返回迁移后的Thread投影；
# 产品实现是`KernelServices.transition_turn`（先做公开输出检查，再在Thread锁内以CAS追加）。
type TurnStateTransition = Callable[[UUID, UUID, TurnStatus], Awaitable[Thread]]


def result_resume_safe(turn: Turn) -> bool:
    """仅允许已持久回答或Trusted Action终态结果继续模型循环。

    停在`executing_tools`的Turn只有在以下任一条件成立时才能安全续跑：最近一条已完成的回答对应的
    `ask_user`调用有一条成功的Tool Result（`_has_answered_question`）；或者没有待执行调用，且已有
    Trusted Action的终态结果（`_has_settled_trusted_action`）。两条都不成立时，Turn可能停在一个
    写调用已开始、结果未落盘的位置，续跑会重复副作用，因此调用方不续跑：启动恢复把它以
    `interrupted`终结，显式续跑以`turn_not_resumable`拒绝。

    Args:
        turn: 要判断的Turn投影；本函数不检查它的状态，调用方只在`executing_tools`时调用。

    Returns:
        任一条件成立时为True；否则为False。
    """
    return _has_answered_question(turn) or _has_settled_trusted_action(turn)


def _has_answered_question(turn: Turn) -> bool:
    """判断最近一条已完成的回答对应的调用有一条已完成、成功的Tool Result；没有回答时为False。

    Args:
        turn: 要判断的Turn投影。

    Returns:
        Turn里有已完成的`QuestionAnswerContent`，且最后一条回答的`call_id`对应一条状态为`completed`、
        结果为`succeeded`的Tool Result时为True；否则为False。
    """
    answers = [
        item.content
        for item in turn.items
        if item.status == ItemStatus.COMPLETED and isinstance(item.content, QuestionAnswerContent)
    ]
    return bool(answers) and any(
        item.status == ItemStatus.COMPLETED
        and isinstance(item.content, ToolResultContent)
        and item.content.call_id == answers[-1].call_id
        and item.content.outcome == "succeeded"
        for item in turn.items
    )


def _has_settled_trusted_action(turn: Turn) -> bool:
    """判断Turn没有待执行调用，且已有一条带Trusted Action效果的已完成Tool Result。

    Args:
        turn: 要判断的Turn投影。

    Returns:
        `pending_calls(turn)`为空，且至少一条状态为`completed`的Tool Result带有`trusted_action`
        效果时为True；否则为False。
    """
    return not pending_calls(turn) and any(
        item.status == ItemStatus.COMPLETED
        and isinstance(item.content, ToolResultContent)
        and item.content.trusted_action is not None
        for item in turn.items
    )


async def consume_decided_approval(
    thread: Thread,
    turn: Turn,
    transition: TurnStateTransition,
    fault: Callable[[str], None],
) -> tuple[Thread, Turn]:
    """持久消费审批等待边界；恢复只接受已处于工具执行状态。

    调用方（`ToolCallExecutor._consume_approval_decision`）已核对审批决定存在且与当前调用匹配。

    流程：
    1. Turn在`waiting_approval`：提交迁回`executing_tools`的状态迁移，从返回的Thread中取出新的
       Turn，再经过`runtime.after_approval_consumed`故障注入点。提交失败时异常原样传出，Turn仍停在
       `waiting_approval`，决定未被消费，可以再次续跑。
    2. Turn已在`executing_tools`（决定在崩溃前已被消费，本次是续跑）：不再迁移，原样返回。
    3. 其他状态：抛错，不写入任何事件。

    Args:
        thread: 调用方手里最新的Thread投影。
        turn: `thread`中要消费审批的Turn。
        transition: 提交状态迁移的函数（见`TurnStateTransition`）。
        fault: 故障注入点；测试在`runtime.after_approval_consumed`处模拟进程中断，生产环境是空函数。

    Returns:
        消费之后的Thread与Turn投影；第 2 步时就是传入的两个对象。

    Raises:
        KernelError: `approval_projection_mismatch`，Turn既不在`waiting_approval`也不在
            `executing_tools`；以及`transition`提交失败时抛出的错误。
    """

    if turn.status is TurnStatus.WAITING_APPROVAL:
        thread = await transition(thread.thread_id, turn.turn_id, TurnStatus.EXECUTING_TOOLS)
        turn = next(item for item in thread.turns if item.turn_id == turn.turn_id)
        fault("runtime.after_approval_consumed")
    elif turn.status is not TurnStatus.EXECUTING_TOOLS:
        raise KernelError("approval_projection_mismatch", "已决定审批不处于等待或恢复执行状态")
    return thread, turn


def recoverable_compaction(turn: Turn, event_sequence: int) -> CompactionRecord | None:
    """返回恰好在当前Session序号完成摘要、尚待激活的最近记录。

    进程在“摘要已落账”与“窗口已激活”两次提交之间退出时，压缩记录停在`summarized`，且它的
    `finished_event_sequence`就是Thread的最新序号。启动恢复据此补做激活
    （`CompactionCoordinator.activate_window`）；摘要之后Session又有新事件时，摘要依据的快照已经
    过时，本函数不返回它。

    Args:
        turn: 要检查的Turn投影。
        event_sequence: Thread当前已提交的最新事件序号（`Thread.sequence`）。

    Returns:
        从最近一次压缩向前找到的第一条状态为`summarized`且`finished_event_sequence`等于
        `event_sequence`的记录；没有时为None。
    """

    return next(
        (
            record
            for record in reversed(turn.compactions)
            if record.status == "summarized" and record.finished_event_sequence == event_sequence
        ),
        None,
    )


async def recover_pending_effects(
    thread: Thread,
    turn: Turn,
    *,
    trusted_actions: TrustedActionSessionRuntime | None,
) -> dict[UUID, ToolResultContent]:
    """只核对尚无结果的副作用调用，返回可安全追加的有界投影。

    `TurnFinisher.finish`在Thread锁内、提交终态之前调用。按持久调用顺序逐个处理
    `pending_calls(turn)`：已经有Tool Result Item（包括只开始、尚未完成的结果）的调用跳过；其余调用
    交给`_recover_effect`。核对过程中抛出的异常原样传出，此时尚未写入任何事件，Turn停在原状态。

    Args:
        thread: 终结前在Thread锁内重读的Thread投影。
        turn: `thread`中要终结的Turn。
        trusted_actions: Trusted Action协调器；None表示产品组合没有配置Gateway。

    Returns:
        调用ID到核对结果的映射，只包含核对出结果的调用；没有需要核对的调用时为空字典。
        不在映射里的待执行调用由调用方补写结果：非只读调用记为`unknown`，只读调用按终态记为
        `cancelled`或`failed`（见`turn_finish._build_missing_call_results`）。

    Raises:
        KernelError: Trusted Action协调器核对失败时抛出的错误（见`_recover_effect`）。
    """

    # 已有结果Item的调用：结果只开始未完成时也不再核对，避免为同一调用生成第二条结果。
    recorded = {
        item.content.call_id for item in turn.items if isinstance(item.content, ToolResultContent)
    }
    recovered: dict[UUID, ToolResultContent] = {}
    for call in pending_calls(turn):
        if call.call_id in recorded:
            continue
        result = await _recover_effect(thread, turn, call, trusted_actions=trusted_actions)
        if result is not None:
            recovered[call.call_id] = result
    return recovered


async def _recover_effect(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    *,
    trusted_actions: TrustedActionSessionRuntime | None,
) -> ToolResultContent | None:
    """核对一个未结算的写调用；无法核对的效果一律记为未知，不重放。

    规则按以下顺序应用：
    1. 调用归Trusted Action协调器所有：交给协调器只观察或对账（`recover_trusted_action`）。
    2. 调用的效果类别不是`non_idempotent_write`：本函数不核对，返回None。
    3. `apply_patch`或`apply_patch_batch`：它们的专用核对端口已删除，以`unknown`结算。
    4. 其他非幂等写调用：返回None。

    Args:
        thread: 终结前重读的Thread投影。
        turn: 调用所在的Turn。
        call: 尚无结果的工具调用。
        trusted_actions: Trusted Action协调器；None表示没有配置。

    Returns:
        第 1 步协调器给出的结果（只读调用从未规划时为None），第 3 步的`unknown`结果；
        第 2、4 步为None，表示本函数不提供结果。

    Raises:
        KernelError: 第 1 步协调器核对失败时抛出的错误。
    """
    if action_owned(trusted_actions, call):
        return await recover_trusted_action(trusted_actions, thread, turn, call)
    if call.effect_class is not EffectClass.NON_IDEMPOTENT_WRITE:
        return None
    # 受管副本Patch的专用端口已删除，没有可以核对其账本的一方：历史会话里遗留的这类调用以未知结算。
    if call.tool == "apply_patch":
        return _unknown_effect(call, "patch_not_enabled", "原 Patch 核对入口不可用")
    if call.tool == "apply_patch_batch":
        return _unknown_effect(call, "patch_batch_not_enabled", "原整组核对端口不可用")
    return None


def _unknown_effect(call: ToolCallContent, code: str, message: str) -> ToolResultContent:
    """以未知结果结算一个无法核对的写调用，错误码说明缺少的核对能力。

    Args:
        call: 要结算的写调用。
        code: 写入结果的公开错误码，取`patch_not_enabled`或`patch_batch_not_enabled`。
        message: 写入结果的公开错误信息。

    Returns:
        `outcome`为`unknown`、带上述错误的Tool Result；`unknown`结果使该Turn之后拒绝Retry
        （`retry_unsafe_effect`）。
    """
    return ToolResultContent(
        call_id=call.call_id, outcome="unknown", error=AgentFailure(code=code, message=message)
    )
