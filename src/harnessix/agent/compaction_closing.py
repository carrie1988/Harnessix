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
    再写`CompactionRejected`，两者同一事务。调用方不得已持有该Thread的锁（锁不可重入）。

    流程：
    1. 取Thread锁，读取最新Thread与当前Turn；
    2. 找不到`compaction_id`对应的记录，或记录已不在开放状态（`planned`、`sampling`以外）时，
       不写入，直接返回当前投影；重复调用因此是安全的；
    3. 记录的摘要尝试仍是`running`时，先生成以同一`outcome`与`failure`结束该尝试的事件；
    4. 生成`CompactionRejected`，两条事件以读取时的序号做CAS一次追加。追加失败（序号冲突、
       归约拒绝）时异常原样抛出，记录保持开放，由Turn终结时的`TurnFinisher`关闭。

    Args:
        services: 内核共用依赖，使用其中的Thread锁与Session端口。
        thread_id: 压缩记录所在的Thread。
        turn_id: 压缩记录所在的Turn。
        compaction_id: 要结算的压缩记录（`CompactionPlan.compaction_id`）。
        outcome: 结算结果：`failed`（失败）、`cancelled`（用户取消）或`interrupted`（中断）。
        failure: 写入记录的失败原因，同时作为仍在运行的摘要尝试的结束错误。
        unaccounted_request_possible: 摘要Provider可能已发出请求却没有留下尝试记录。
            只在记录确实没有尝试、且结果不是取消时落账；落账后本Turn不再发起付费请求。

    Returns:
        结算后的Thread投影；没有写入时是当前投影。

    Raises:
        KernelError: `turn_not_found`，Thread里没有该Turn；或Session追加失败（`sequence_conflict`
            等，见`SessionStore.append`）。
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
        # 待同一事务追加的事件：可能有的尝试结束事件在前，拒绝记录在后。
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
