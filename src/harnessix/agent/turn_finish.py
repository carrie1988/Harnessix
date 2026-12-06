"""Turn终结：在Thread锁内为Turn补齐尚未结算的压缩、模型尝试、Item与工具调用，再提交终态。

`TurnFinisher`承担`AgentRuntime`原先内联的收尾流程：在锁内重读Turn；核对尚无结果的副作用调用
（`recover_pending_effects`）；按事实修正终态；生成与终态一致的收尾事件；把收尾事件与状态迁移在同一
事务中提交。所有终结路径（完成、失败、取消、中断、过期、恢复）都经过这里，Turn的终态因此只迁移一次。

终态的修正规则按以下顺序依次应用，后一条可以覆盖前一条的结果：

1. Turn处于`cancelling`且调用方要求的终态不是`interrupted`时，终态改为`cancelled`，失败为
   `cancelled`（“取消已生效”）。
2. Turn里有结果为`unknown`的Tool Result，或者有效果不是`READ_ONLY`的待执行调用既没有结果、专用核对
   也没有给出确定结果时，终态改为`interrupted`，失败为`uncertain_effect`；原失败码不是
   `uncertain_effect`时，失败消息末尾附上原失败码。
3. Turn里有未结算的压缩记录、且此时终态为`completed`时，终态改为`interrupted`，失败为
   `compaction_incomplete`。

本模块不负责：决定何时终结（Turn循环、取消、恢复与过期路径各自决定）、提交`cancelling`（见
`TurnCanceller.record_cancel`），也不执行或重放任何工具：写调用的结果只来自专用核对，核对不出结果的
写调用记为`unknown`。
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

# 未结算的模型尝试与压缩随Turn终态结束时记录的结果。
type _ClosingOutcome = Literal["failed", "cancelled", "interrupted"]


def _closing_outcome_for(status: TurnStatus) -> _ClosingOutcome:
    """返回开放的模型尝试或压缩随Turn终态`status`结束时记录的结果。

    终态为`cancelled`时记为`cancelled`，终态为`interrupted`时记为`interrupted`，其余终态记为`failed`。

    Args:
        status: 修正后的Turn终态。

    Returns:
        `cancelled`、`interrupted`或`failed`之一。
    """
    return (
        "cancelled"
        if status == TurnStatus.CANCELLED
        else "interrupted"
        if status == TurnStatus.INTERRUPTED
        else "failed"
    )


def _resolve_terminal_state(
    turn: Turn,
    recovered_results: Mapping[UUID, ToolResultContent],
    status: TurnStatus,
    error: AgentFailure | None,
) -> tuple[TurnStatus, AgentFailure | None]:
    """按模块文档修正规则的第 1、2 条修正调用方要求的终态与失败，返回修正后的二者。

    Args:
        turn: 锁内重读的Turn。
        recovered_results: 专用核对给出的结果，按调用ID索引（见`recover_pending_effects`）。
        status: 调用方要求的终态。
        error: 调用方给出的失败；没有失败时为None。

    Returns:
        修正后的终态与失败：规则都不适用时原样返回`status`与`error`；第 2 条适用时失败码是
        `uncertain_effect`。
    """
    # 规则1：取消已经记下（`cancelling`），除非调用方要求中断，否则按取消生效结束。
    if turn.status == TurnStatus.CANCELLING and status != TurnStatus.INTERRUPTED:
        status = TurnStatus.CANCELLED
        error = AgentFailure(code="cancelled", message="取消已生效")
    # 规则2：已有未知结果，或有写调用的结果核对不出来，则不能证明效果已安全停止，按中断结束。
    has_unknown_result = any(
        isinstance(item.content, ToolResultContent) and item.content.outcome == "unknown"
        for item in turn.items
    )
    if has_unknown_result or any(
        call.effect_class != EffectClass.READ_ONLY
        and (
            call.call_id not in recovered_results
            or recovered_results[call.call_id].outcome == "unknown"
        )
        for call in pending_calls(turn)
    ):
        # 保留触发收尾的原失败码（枚举码，不含异常正文），用于区分进程崩溃、超时与执行结果未知。
        trigger_suffix = (
            "" if error is None or error.code == "uncertain_effect" else f"；触发原因：{error.code}"
        )
        status = TurnStatus.INTERRUPTED
        error = AgentFailure(
            code="uncertain_effect", message="存在未知效果，禁止自动重放" + trigger_suffix
        )
    return status, error


def _close_open_compactions(
    turn: Turn, status: TurnStatus, error: AgentFailure | None
) -> tuple[TurnStatus, AgentFailure | None, list[EventPayload]]:
    """为每条未结算的压缩记录生成收尾事件：先结束运行中的摘要尝试，再拒绝该压缩。

    本函数同时应用模块文档修正规则的第 3 条：存在未结算的压缩记录且终态为`completed`时，终态改为
    `interrupted`（`compaction_incomplete`）。收尾事件的失败取修正后的失败；没有失败时用
    `compaction_incomplete`。

    Args:
        turn: 锁内重读的Turn。
        status: 经`_resolve_terminal_state`修正后的终态。
        error: 经`_resolve_terminal_state`修正后的失败；没有失败时为None。

    Returns:
        修正后的终态、修正后的失败，以及按压缩记录顺序排列的收尾事件；没有未结算的压缩记录时，
        终态与失败原样返回，事件列表为空。
    """
    payloads: list[EventPayload] = []
    for compaction in turn.compactions:
        if compaction.status not in COMPACTION_OPEN:
            continue
        # 规则3：摘要运行没有结算的Turn不能算完成。
        if status == TurnStatus.COMPLETED:
            status = TurnStatus.INTERRUPTED
            error = AgentFailure(code="compaction_incomplete", message="摘要运行未结算")
        summary_error = error or AgentFailure(
            code="compaction_incomplete", message="摘要运行未结算"
        )
        summary_outcome = _closing_outcome_for(status)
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


def _close_running_attempts(
    turn: Turn, status: TurnStatus, error: AgentFailure | None
) -> list[EventPayload]:
    """为每个仍在运行的主模型尝试生成结束事件。

    结束结果见`_closing_outcome_for`；失败取Turn的失败，没有失败时用`provider_stream_incomplete`。

    Args:
        turn: 锁内重读的Turn。
        status: 修正后的终态。
        error: 修正后的失败；None时结束事件改用`provider_stream_incomplete`。

    Returns:
        每个`running`主模型尝试一条`ModelAttemptFinished`，按尝试顺序排列；没有时为空列表。
    """
    payloads: list[EventPayload] = []
    for attempt in turn.model_attempts:
        if attempt.status == "running":
            payloads.append(
                ModelAttemptFinished(
                    attempt_id=attempt.attempt_id,
                    outcome=_closing_outcome_for(status),
                    error=error
                    or AgentFailure(code="provider_stream_incomplete", message="模型尝试未结束"),
                )
            )
    return payloads


def _close_started_items(
    turn: Turn, status: TurnStatus, error: AgentFailure | None
) -> list[EventPayload]:
    """为每个只开始、尚未结束的Item生成结束事件。

    终态为`cancelled`时Item结束为`cancelled`，其余终态结束为`failed`；结束事件带上Turn的失败。

    Args:
        turn: 锁内重读的Turn。
        status: 修正后的终态。
        error: 修正后的失败；None时结束事件不带失败。

    Returns:
        每个`STARTED`状态的Item一条`ItemFinished`（内容不变），按Item顺序排列；没有时为空列表。
    """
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


def _build_missing_call_results(
    turn: Turn,
    recovered_results: Mapping[UUID, ToolResultContent],
    status: TurnStatus,
    error: AgentFailure | None,
) -> list[EventPayload]:
    """为每个尚无Tool Result的待执行调用补一条结果（开始与结束两个事件）。

    专用核对给出的结果优先；没有时，效果不是`READ_ONLY`的调用记为`unknown`，只读调用在终态为
    `cancelled`时记为`cancelled`，其余终态记为`failed`。补出的结果带上Turn的失败，以及审批绑定的
    执行ID（`approval_action_id`），供事后与执行账本对账。

    Args:
        turn: 锁内重读的Turn。
        recovered_results: 专用核对给出的结果，按调用ID索引。
        status: 修正后的终态。
        error: 修正后的失败；None时补出的结果不带失败。

    Returns:
        每个尚无结果的待执行调用一对`ItemStarted`、`ItemFinished`（Item状态`completed`），按待执行
        调用的顺序排列；没有时为空列表。
    """
    payloads: list[EventPayload] = []
    recorded_call_ids = {
        item.content.call_id for item in turn.items if isinstance(item.content, ToolResultContent)
    }
    for call in pending_calls(turn):
        if call.call_id in recorded_call_ids:
            continue
        # 写调用的结果只来自专用核对；本函数不调用通用工具入口，也不重放写入。
        result = recovered_results.get(call.call_id) or ToolResultContent(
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


def _build_error_item(error: AgentFailure | None) -> list[EventPayload]:
    """Turn带着失败结束时，把失败记为一个已完成的错误Item（开始与结束两个事件）。

    没有失败时返回空列表。

    Args:
        error: 修正后的失败；None表示Turn正常完成。

    Returns:
        `ItemStarted`与`ItemFinished`两条事件，Item身份新生成；`error`为None时为空列表。
    """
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

    生命周期：`AgentRuntime.__init__`创建一个实例，实例随Runtime存续。
    所有权：本类没有状态；收尾内容全部由锁内重读的Turn派生。Turn已经是终态时`finish`原样返回，
    重复终结不会写入任何事件。
    并发：驱动Turn的Task、取消路径与恢复路径都会调用`finish`。`finish`在整个“重读、核对、提交”期间
    持有该Thread的锁，并以重读时的序号做CAS追加；两次并发的终结因此只有先取得锁的一次写入，另一次
    在锁内看到终态后原样返回。调用方不得已持有该锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。

        Args:
            services: Runtime的共用依赖；本类用到其中的Thread锁、Session、Trusted Action协调器、
                故障注入点与遥测。
        """
        self._services = services

    async def finish(
        self,
        thread_id: UUID,
        turn_id: UUID,
        status: TurnStatus,
        error: AgentFailure | None,
    ) -> Turn:
        """在Thread锁内补齐未结算调用与尝试，再以单向状态迁移提交Turn终态。

        步骤（全部在该Thread的锁内完成）：
        1. 重读Turn；Turn已经是终态时原样返回，不写入。
        2. 核对尚无结果的副作用调用（`recover_pending_effects`）：Trusted Action交给其协调器核对，
           无法核对的写调用记为`unknown`；本步不执行、不重放任何工具。
        3. 按模块文档的规则修正终态与失败（`_resolve_terminal_state`、`_close_open_compactions`）。
        4. 依次生成收尾事件：压缩的摘要尝试结束与压缩拒绝、主模型尝试结束
           （`_close_running_attempts`）、开放Item结束（`_close_started_items`）、待执行调用的结果
           （`_build_missing_call_results`）、错误Item（`_build_error_item`），最后是状态迁移。
        5. 经过`runtime.before_terminal`故障注入点后，把全部事件在同一事务中以CAS追加，然后上报
           Turn结束遥测。

        失败去向：第 2 步核对失败或第 5 步提交失败时抛出`KernelError`，不写入任何收尾事件，Turn停在
        原状态；之后再次终结，或进程重启后的恢复，会重新执行全部步骤。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要终结的Turn。
            status: 调用方要求的终态。
            error: 终态附带的失败；正常完成时为None。

        Returns:
            终结后的Turn；Turn已经是终态时原样返回。

        Raises:
            KernelError: 核对待结算效果失败，或CAS提交失败。
        """
        # 整个“重读、核对、提交”持有Thread锁：两次并发终结只有一次写入，另一次在第1步看到终态返回。
        async with self._services.thread_lock(thread_id):
            # 第1步：以锁内重读的Turn为准；已是终态时不再写入。
            thread = await self._services.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            if turn.status in TERMINAL_TURNS:
                return turn
            # 第2步：只核对尚无结果的副作用调用，不执行工具。
            recovered_results = await recover_pending_effects(
                thread,
                turn,
                trusted_actions=self._services.trusted_actions,
            )
            # 第3、4步：修正终态，再按固定顺序生成收尾事件，状态迁移放在最后。
            status, error = _resolve_terminal_state(turn, recovered_results, status, error)
            status, error, payloads = _close_open_compactions(turn, status, error)
            payloads.extend(_close_running_attempts(turn, status, error))
            payloads.extend(_close_started_items(turn, status, error))
            payloads.extend(_build_missing_call_results(turn, recovered_results, status, error))
            payloads.extend(_build_error_item(error))
            payloads.append(TurnStateChanged(status=status, error=error))
            # 第5步：收尾事件与状态迁移同一事务提交，以重读时的序号做CAS，期间有别的写入则提交失败。
            self._services.fault("runtime.before_terminal")
            thread = await self._services.store.append(
                thread_id,
                [EventDraft(turn_id=turn_id, payload=payload) for payload in payloads],
                expected_sequence=thread.sequence,
            )
            completed = get_turn(thread, turn_id)
            self._services.telemetry.finished(completed)
            return completed

    async def fail_for_time_budget(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """以`failed`（`time_budget_exceeded`，“Turn 时间预算耗尽”）终结Turn，返回终结后的Turn。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 时间预算（`Budget.timeout_seconds`，从Turn创建起算的墙钟秒数）已经用完的Turn。

        Returns:
            终结后的Turn；Turn已经是终态时原样返回（见`TurnFinisher.finish`）。

        Raises:
            KernelError: 终结时核对待结算效果失败，或提交失败。
        """
        return await self.finish(
            thread_id,
            turn_id,
            TurnStatus.FAILED,
            AgentFailure(code="time_budget_exceeded", message="Turn 时间预算耗尽"),
        )
