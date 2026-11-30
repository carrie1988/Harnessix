"""压缩记录的结算：把一条仍开放的压缩记录按失败、取消或中断关闭。

压缩协调者（`CompactionCoordinator`）在压缩失败、取消或预算耗尽时调用本模块，摘要读取者
（`SummaryReader`）在摘要请求意图落账之前失败时调用本模块。Turn终结时未结算的压缩记录由
`TurnFinisher`在终结事务里关闭，不经过这里。

本模块不负责：判断何时关闭、规划或激活压缩、读取摘要流。
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from harnessix.agent.kernel_services import KernelServices
from harnessix.context.compaction_ledger_contracts import (
    COMPACTION_OPEN,
    CompactionAttemptFinished,
    CompactionRejected,
)
from harnessix.domain.usage import ModelAttemptFinished
from harnessix.thread.models import AgentFailure, EventDraft, EventPayload, Thread
from harnessix.thread.reducer import get_turn


async def close_compaction(
    services: KernelServices,
    thread_id: UUID,
    turn_id: UUID,
    compaction_id: UUID,
    *,
    outcome: Literal["failed", "cancelled", "interrupted"],
    failure: AgentFailure,
    unaccounted_request_possible: bool = False,
) -> Thread:
    """把一条仍开放的压缩记录按失败、取消或中断结算；记录不存在或已结算时不写入。

    在Thread锁内读取最新事实后提交：摘要尝试仍在运行时先补`CompactionAttemptFinished`，
    再写`CompactionRejected`，两者同一事务。调用方不得已持有该Thread的锁。

    Args:
        outcome: 结算结果。
        failure: 写入记录的失败原因。
        unaccounted_request_possible: 摘要Provider可能已发出请求却没有留下尝试记录。
            只在记录确实没有尝试、且结果不是取消时落账；落账后本Turn不再发起付费请求。

    Returns:
        结算后的Thread投影；没有写入时是当前投影。
    """
    async with services.thread_lock(thread_id):
        thread = await services.store.get_thread(thread_id)
        turn = get_turn(thread, turn_id)
        record = next(
            (record for record in turn.compactions if record.plan.compaction_id == compaction_id),
            None,
        )
        if record is None or record.status not in COMPACTION_OPEN:
            return thread
        payloads: list[EventPayload] = []
        if record.attempt is not None and record.attempt.status == "running":
            payloads.append(
                CompactionAttemptFinished(
                    compaction_id=compaction_id,
                    event=ModelAttemptFinished(
                        attempt_id=record.attempt.attempt_id,
                        outcome=outcome,
                        error=failure,
                    ),
                )
            )
        payloads.append(
            CompactionRejected(
                compaction_id=compaction_id,
                outcome=outcome,
                failure=failure,
                unaccounted_request_possible=(
                    unaccounted_request_possible
                    and record.attempt is None
                    and outcome in {"failed", "interrupted"}
                ),
            )
        )
        return await services.store.append(
            thread_id,
            [EventDraft(turn_id=turn_id, payload=payload) for payload in payloads],
            expected_sequence=thread.sequence,
        )
