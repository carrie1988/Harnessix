"""Agent重开与终结路径中的副作用核对；禁止通过本模块启动新写入。"""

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

type TurnStateTransition = Callable[[UUID, UUID, TurnStatus], Awaitable[Thread]]


def result_resume_safe(turn: Turn) -> bool:
    """仅允许已持久回答或Trusted Action终态结果继续模型循环。

    停在`executing_tools`的Turn只有在以下任一条件成立时才能安全续跑：最近一条已完成的回答对应的
    `ask_user`调用有一条成功的Tool Result（`_has_answered_question`）；或者没有待执行调用，且已有
    Trusted Action的终态结果（`_has_settled_trusted_action`）。
    """
    return _has_answered_question(turn) or _has_settled_trusted_action(turn)


def _has_answered_question(turn: Turn) -> bool:
    """判断最近一条已完成的回答对应的调用有一条已完成、成功的Tool Result；没有回答时为False。"""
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
    """判断Turn没有待执行调用，且已有一条带Trusted Action效果的已完成Tool Result。"""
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
    """持久消费审批等待边界；恢复只接受已处于工具执行状态。"""

    if turn.status is TurnStatus.WAITING_APPROVAL:
        thread = await transition(thread.thread_id, turn.turn_id, TurnStatus.EXECUTING_TOOLS)
        turn = next(item for item in thread.turns if item.turn_id == turn.turn_id)
        fault("runtime.after_approval_consumed")
    elif turn.status is not TurnStatus.EXECUTING_TOOLS:
        raise KernelError("approval_projection_mismatch", "已决定审批不处于等待或恢复执行状态")
    return thread, turn


def recoverable_compaction(turn: Turn, event_sequence: int) -> CompactionRecord | None:
    """返回恰好在当前Session序号完成摘要、尚待激活的最近记录。"""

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
    """只核对尚无结果的副作用调用，返回可安全追加的有界投影。"""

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
    """核对一个未结算的写调用；无法核对的效果一律记为未知，不重放。"""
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
    """以未知结果结算一个无法核对的写调用，错误码说明缺少的核对能力。"""
    return ToolResultContent(
        call_id=call.call_id, outcome="unknown", error=AgentFailure(code=code, message=message)
    )
