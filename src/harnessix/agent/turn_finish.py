"""Turn终结：在Thread锁内为Turn补齐尚未结算的压缩、模型尝试、Item与工具调用，再提交终态。

`TurnFinisher`承担`AgentRuntime`原先内联的收尾：重读Turn→核对尚无结果的副作用调用
（`recover_pending_effects`）→按事实修正终态（取消已生效、存在未知效果、压缩未结算）→生成与终态
一致的收尾事件→连同状态迁移同一事务提交。所有终结路径（完成、失败、取消、中断、过期、恢复）都
经过这里，终态因此只迁移一次。

本模块不负责：决定何时终结（Turn循环、取消、恢复与过期路径各自决定）、提交`cancelling`（见
`AgentRuntime._record_cancel`），也不执行或重放任何工具——写调用的结果只来自专用核对，否则记为
未知。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal
from uuid import UUID

from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.runtime_recovery import recover_pending_effects
from harnessix.context.compaction_ledger_contracts import (
    COMPACTION_OPEN,
    CompactionAttemptFinished,
    CompactionRejected,
)
from harnessix.domain.ids import new_id
from harnessix.domain.models import EffectClass
from harnessix.domain.usage import ModelAttemptFinished
from harnessix.thread.approvals import approval_action_id
from harnessix.thread.models import (
    TERMINAL_TURNS,
    AgentFailure,
    ErrorContent,
    EventDraft,
    EventPayload,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    ToolResultContent,
    Turn,
    TurnStateChanged,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn, pending_calls

# 未结算的模型尝试与压缩随Turn终态结束时的结果。
type _ClosingOutcome = Literal["failed", "cancelled", "interrupted"]


def _closing_outcome(status: TurnStatus) -> _ClosingOutcome:
    """开放的模型尝试或压缩随Turn终态结束时记为什么：取消、中断，其余一律失败。"""
    return (
        "cancelled"
        if status == TurnStatus.CANCELLED
        else "interrupted"
        if status == TurnStatus.INTERRUPTED
        else "failed"
    )


def _effective_terminal(
    turn: Turn,
    recovered: Mapping[UUID, ToolResultContent],
    status: TurnStatus,
    error: AgentFailure | None,
) -> tuple[TurnStatus, AgentFailure | None]:
    """按Turn的事实修正调用方要求的终态与失败。

    Turn正在取消、调用方又不是要中断时，取消已生效；存在未知结果，或有写调用尚无结果且核对
    不出确定结果时，改为中断（`uncertain_effect`），失败消息里保留原触发码。
    """
    if turn.status == TurnStatus.CANCELLING and status != TurnStatus.INTERRUPTED:
        status = TurnStatus.CANCELLED
        error = AgentFailure(code="cancelled", message="取消已生效")
    if any(
        isinstance(i.content, ToolResultContent) and i.content.outcome == "unknown"
        for i in turn.items
    ) or any(
        c.effect_class != EffectClass.READ_ONLY
        and (c.call_id not in recovered or recovered[c.call_id].outcome == "unknown")
        for c in pending_calls(turn)
    ):
        # 保留触发收尾的原失败码（枚举码，不含异常正文），便于区分崩溃、超时与执行未知。
        trigger = (
            "" if error is None or error.code == "uncertain_effect" else f"；触发原因：{error.code}"
        )
        status = TurnStatus.INTERRUPTED
        error = AgentFailure(
            code="uncertain_effect", message="存在未知效果，禁止自动重放" + trigger
        )
    return status, error


def _close_compactions(
    turn: Turn, status: TurnStatus, error: AgentFailure | None
) -> tuple[TurnStatus, AgentFailure | None, list[EventPayload]]:
    """为每个未结算的压缩生成收尾事件：结束运行中的摘要尝试，再拒绝该压缩。

    调用方要完成Turn时，未结算的压缩使Turn改为中断（`compaction_incomplete`）。

    Returns:
        修正后的终态、失败，以及按压缩顺序排列的收尾事件。
    """
    payloads: list[EventPayload] = []
    for compaction in turn.compactions:
        if compaction.status not in COMPACTION_OPEN:
            continue
        if status == TurnStatus.COMPLETED:
            status = TurnStatus.INTERRUPTED
            error = AgentFailure(code="compaction_incomplete", message="摘要运行未结算")
        summary_error = error or AgentFailure(
            code="compaction_incomplete", message="摘要运行未结算"
        )
        summary_outcome = _closing_outcome(status)
        if compaction.attempt is not None and compaction.attempt.status == "running":
            payloads.append(
                CompactionAttemptFinished(
                    compaction_id=compaction.plan.compaction_id,
                    event=ModelAttemptFinished(
                        attempt_id=compaction.attempt.attempt_id,
                        outcome=summary_outcome,
                        error=summary_error,
                    ),
                )
            )
        payloads.append(
            CompactionRejected(
                compaction_id=compaction.plan.compaction_id,
                outcome=summary_outcome,
                failure=summary_error,
            )
        )
    return status, error, payloads


def _close_model_attempts(
    turn: Turn, status: TurnStatus, error: AgentFailure | None
) -> list[EventPayload]:
    """为每个仍在运行的主模型尝试生成结束事件，结果与Turn终态一致。"""
    payloads: list[EventPayload] = []
    for attempt in turn.model_attempts:
        if attempt.status == "running":
            payloads.append(
                ModelAttemptFinished(
                    attempt_id=attempt.attempt_id,
                    outcome=_closing_outcome(status),
                    error=error
                    or AgentFailure(code="provider_stream_incomplete", message="模型尝试未结束"),
                )
            )
    return payloads


def _close_started_items(
    turn: Turn, status: TurnStatus, error: AgentFailure | None
) -> list[EventPayload]:
    """把每个只开始未结束的Item结束为取消（Turn被取消时）或失败。"""
    payloads: list[EventPayload] = []
    for item in turn.items:
        if item.status == ItemStatus.STARTED:
            payloads.append(
                ItemFinished(
                    item_id=item.item_id,
                    status=ItemStatus.CANCELLED
                    if status == TurnStatus.CANCELLED
                    else ItemStatus.FAILED,
                    content=item.content,
                    error=error,
                )
            )
    return payloads


def _settle_pending_calls(
    turn: Turn,
    recovered: Mapping[UUID, ToolResultContent],
    status: TurnStatus,
    error: AgentFailure | None,
) -> list[EventPayload]:
    """为每个尚无结果的调用补一条结果。

    专用核对得到的结果优先；否则写调用记为未知，只读调用记为取消（Turn被取消时）或失败。
    结果带上审批绑定的执行身份，便于事后对账。
    """
    payloads: list[EventPayload] = []
    recorded_results = {
        i.content.call_id for i in turn.items if isinstance(i.content, ToolResultContent)
    }
    for call in pending_calls(turn):
        if call.call_id in recorded_results:
            continue
        # Patch 只允许上面的专用核对；不调用通用 ToolRuntime 或重放写入。
        result = recovered.get(call.call_id) or ToolResultContent(
            call_id=call.call_id,
            outcome=(
                "unknown"
                if call.effect_class != EffectClass.READ_ONLY
                else "cancelled"
                if status == TurnStatus.CANCELLED
                else "failed"
            ),
            error=error,
            action_id=approval_action_id(turn, call),
        )
        item_id = new_id()
        payloads.extend(
            [
                ItemStarted(item_id=item_id, content=result),
                ItemFinished(item_id=item_id, status=ItemStatus.COMPLETED, content=result),
            ]
        )
    return payloads


def _error_item(error: AgentFailure | None) -> list[EventPayload]:
    """Turn以失败结束时，把失败记为一个已完成的错误Item；没有失败时不产生事件。"""
    if error is None:
        return []
    error_content = ErrorContent(failure=error)
    error_item_id = new_id()
    return [
        ItemStarted(item_id=error_item_id, content=error_content),
        ItemFinished(
            item_id=error_item_id,
            content=error_content,
            status=ItemStatus.COMPLETED,
        ),
    ]


class TurnFinisher:
    """以一次单向状态迁移结束Turn，并为所有未结算的事实补上与终态一致的收尾记录。

    生命周期：`AgentRuntime.__init__`创建一次，随Runtime存续。
    所有权：没有自己的状态；收尾内容全部由锁内重读的Turn派生。已是终态的Turn原样返回，
    重复终结不会写入。
    并发：可由驱动Turn的Task、取消路径或恢复路径调用；`finish`自己取Thread锁并以CAS提交，
    调用方不得已持有该锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。"""
        self._services = services

    async def finish(
        self,
        thread_id: UUID,
        turn_id: UUID,
        status: TurnStatus,
        error: AgentFailure | None,
    ) -> Turn:
        """在Thread锁内补齐未结算调用与尝试，再以单向状态迁移提交Turn终态。

        终态先按事实修正（见`_effective_terminal`、`_close_compactions`）。收尾事件的顺序：压缩的
        摘要尝试与压缩拒绝、主模型尝试结束、开放Item结束、待执行调用的结果、错误Item，最后是
        状态迁移；全部在同一事务提交，提交前经过`runtime.before_terminal`故障注入点，提交后上报
        Turn结束遥测。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要终结的Turn。
            status: 调用方要求的终态。
            error: 终态附带的失败；完成时为None。

        Returns:
            终结后的Turn；Turn已是终态时原样返回，不写入。

        Raises:
            KernelError: 核对待结算效果失败，或CAS提交失败（此时不写入任何收尾事件）。
        """
        async with self._services.thread_lock(thread_id):
            thread = await self._services.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            if turn.status in TERMINAL_TURNS:
                return turn
            recovered = await recover_pending_effects(
                thread,
                turn,
                trusted_actions=self._services.trusted_actions,
            )
            status, error = _effective_terminal(turn, recovered, status, error)
            status, error, payloads = _close_compactions(turn, status, error)
            payloads.extend(_close_model_attempts(turn, status, error))
            payloads.extend(_close_started_items(turn, status, error))
            payloads.extend(_settle_pending_calls(turn, recovered, status, error))
            payloads.extend(_error_item(error))
            payloads.append(TurnStateChanged(status=status, error=error))
            self._services.fault("runtime.before_terminal")
            thread = await self._services.store.append(
                thread_id,
                [EventDraft(turn_id=turn_id, payload=p) for p in payloads],
                expected_sequence=thread.sequence,
            )
            completed = get_turn(thread, turn_id)
            self._services.telemetry.finished(completed)
            return completed
