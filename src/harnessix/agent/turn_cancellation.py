"""Turn的取消：用户取消（`TurnCanceller.cancel`），以及宿主收回调用方Task之后的取消落账（`cancel_task`）。

两种取消不同，分别落为不同的失败消息（`docs/modules/agent.md`第14节）：
- 用户取消：先把取消意图（`cancelling`）持久化，再置位正在执行的Turn的取消令牌，执行方在下一个检查点
  以`cancelled`终结（“用户取消了当前 Turn”）；Turn没有执行方时由本模块直接终结（“用户取消了暂停的
  Turn”）。
- 宿主收回任务：调用方的`asyncio.Task`被取消（`asyncio.CancelledError`）。调用方捕获取消后经
  `cancel_task`把Turn落为`cancelled`（“调用方任务取消”），再把取消原样抛出。

本模块不负责：在Turn执行中响应取消令牌（`turn_bounded_run`）、终结时补齐未结算的事实（`turn_finish`）。
"""

from __future__ import annotations

import asyncio
from uuid import UUID

from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.runtime_state import RuntimeState
from harnessix.agent.turn_finish import TurnFinisher
from harnessix.thread.models import (
    TERMINAL_TURNS,
    AgentFailure,
    EventDraft,
    Turn,
    TurnStateChanged,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn
from harnessix.tools.runtime import _drain


class TurnCanceller:
    """提交取消意图，并把被取消的Turn确定地落为`cancelled`终态。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态；正在执行的Turn表归`RuntimeState`。
    并发：`record_cancel`在Thread锁内读取与提交；`cancel_task`的落账在独立Task中执行并以
    `asyncio.shield`等待。调用方不得已持有该Thread的锁（锁不可重入）。
    """

    def __init__(
        self, services: KernelServices, state: RuntimeState, finisher: TurnFinisher
    ) -> None:
        """记下共用依赖、调度状态与Turn终结器。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session与遥测。
            state: Runtime的调度状态；本类用它核对Runtime已经打开、取得Thread锁，并查找正在执行
                的Turn的取消令牌。
            finisher: Turn终结器；本类经它以`cancelled`终结Turn。
        """
        self._services = services
        self._state = state
        self._finisher = finisher

    async def cancel(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """用户取消一个Turn：先持久化取消意图，再通知正在执行它的Task，或直接终结暂停的Turn。

        在`cancel`遥测区间内执行`_cancel`，步骤与各情况的返回值见该方法。重复取消读取已有
        状态，不重复写入。

        Args:
            thread_id: 见`AgentRuntime.cancel`的同名参数。
            turn_id: 见`AgentRuntime.cancel`的同名参数。

        Returns:
            见`AgentRuntime.cancel`。

        Raises:
            KernelError: 见`AgentRuntime.cancel`。
        """
        self._state.ensure_open()
        turn = get_turn(await self._services.store.get_thread(thread_id), turn_id)
        with self._services.telemetry.operation(
            "cancel",
            thread_id=thread_id,
            turn_id=turn_id,
            trace_context=turn.trace_context,
        ) as operation:
            result = await self._cancel(thread_id, turn_id)
            operation.finish(result.status.value, result.error)
            return result

    async def _cancel(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """执行用户取消：提交取消意图，再按Turn是否正在本Runtime执行决定由谁提交终态。

        流程：
        1. 提交`cancelling`（`record_cancel`）；Turn已终结时不写入。
        2. Turn登记在`RuntimeState.active`中（正在本Runtime执行）时置位它的取消令牌：执行方在
           下一个检查点抛出`TurnCancelled`，由`BoundedTurnRun.run`以`cancelled`终结；本方法不等待，
           直接返回`cancelling`的Turn。
        3. 否则Turn处于暂停（`accepted`、等待审批或提问等边界），没有执行方，由本方法以
           `cancelled`终结，消息“用户取消了暂停的 Turn”。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要取消的Turn。

        Returns:
            见`AgentRuntime.cancel`。

        Raises:
            KernelError: `runtime_closed`、`turn_not_found`，或提交、终结失败。
        """
        self._state.ensure_open()
        turn = await self.record_cancel(thread_id, turn_id)
        active = self._state.active.get(turn_id)
        if active is not None:
            # 只置位令牌，不取消执行Task：用户取消与宿主收回任务是两种取消，不能混同；执行方
            # 据此以“用户取消了当前 Turn”终结。
            active[1].cancel()
        elif turn.status not in TERMINAL_TURNS:
            return await self._finisher.finish(
                thread_id,
                turn_id,
                TurnStatus.CANCELLED,
                AgentFailure(code="cancelled", message="用户取消了暂停的 Turn"),
            )
        return turn

    async def record_cancel(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """在Thread锁内提交取消意图：把Turn迁移到`cancelling`；已终结或已在取消中时不写入。

        取消意图先于通知执行方落账（`docs/modules/agent.md`第14节），进程在两者之间退出时，
        持久事实仍显示用户请求过取消。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要取消的Turn。

        Returns:
            提交后的Turn；Turn已是终态或`cancelling`时为当前状态。

        Raises:
            KernelError: `turn_not_found`，或CAS提交失败。
        """
        async with self._state.lock(thread_id):
            thread = await self._services.store.get_thread(thread_id)
            turn = get_turn(thread, turn_id)
            if turn.status in TERMINAL_TURNS or turn.status == TurnStatus.CANCELLING:
                return turn
            updated = await self._services.store.append(
                thread_id,
                [
                    EventDraft(
                        turn_id=turn_id, payload=TurnStateChanged(status=TurnStatus.CANCELLING)
                    )
                ],
                expected_sequence=thread.sequence,
            )
            return get_turn(updated, turn_id)

    async def cancel_task(
        self, thread_id: UUID, turn_id: UUID, *, only_accepted: bool = False
    ) -> None:
        """在调用方Task已被取消之后，把被收回的Turn确定地落为`cancelled`终态。

        调用方刚捕获`asyncio.CancelledError`，随后还要把它原样抛出。落账在新建的Task中执行
        （`_settle_cancel_task`），用`asyncio.shield`等待：调用方Task再次被取消时，落账Task不随之
        取消，而是由`_drain`等到它真正结束，再把取消抛出。这样Turn不会停在`cancelling`或活跃
        状态，下一个续跑或启动恢复也不必猜测。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 被收回的Turn。
            only_accepted: 为True时只处理仍停在`accepted`的Turn（`resume_turn`在开始执行之前
                被取消的情形）；为False时处理任何仍活跃的Turn。

        Raises:
            KernelError: 落账失败（见`_settle_cancel_task`）。
            asyncio.CancelledError: 等待落账期间调用方Task再次被取消；落账已经结束。
        """
        settling = asyncio.create_task(self._settle_cancel_task(thread_id, turn_id, only_accepted))
        try:
            await asyncio.shield(settling)
        except asyncio.CancelledError:
            await _drain(settling)
            raise

    async def _settle_cancel_task(
        self, thread_id: UUID, turn_id: UUID, only_accepted: bool
    ) -> None:
        """重读持久事实，Turn仍是Thread的活跃Turn时记录取消意图并以`cancelled`终结。

        流程：
        1. 读取Thread；`only_accepted`为True而Turn不在`accepted`时不做任何事。
        2. Turn不是Thread的活跃Turn（接纳事务没有提交，或Turn已经终结）时不做任何事。
        3. 先提交`cancelling`（`record_cancel`），再以`cancelled`终结，失败码`cancelled`，消息
           “调用方任务取消”，与用户取消的消息区分。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 被收回的Turn。
            only_accepted: 见`cancel_task`。

        Raises:
            KernelError: 读取Thread、提交取消意图或终结失败；Turn停在失败前已提交的状态。
        """
        thread = await self._services.store.get_thread(thread_id)
        if only_accepted and get_turn(thread, turn_id).status != TurnStatus.ACCEPTED:
            return
        if thread.active_turn_id == turn_id:
            await self.record_cancel(thread_id, turn_id)
            await self._finisher.finish(
                thread_id,
                turn_id,
                TurnStatus.CANCELLED,
                AgentFailure(code="cancelled", message="调用方任务取消"),
            )
