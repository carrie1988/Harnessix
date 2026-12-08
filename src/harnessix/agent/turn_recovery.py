"""启动恢复：Runtime打开时，按上次进程留下的活跃Turn停留的持久边界决定保留、续跑还是终结它。

`RuntimeLifetime.open`对每个仍有活跃Turn的Thread调用一次`TurnRecovery.recover`。恢复只依据Session
里的持久事实：不确定的外部效果保持UNKNOWN，不自动重放任何工具调用。

本模块不负责：读取并校验全部Thread（`SessionStore.recovery_threads`）、判断某个边界是否安全的纯函数
（`runtime_recovery`模块）、Trusted Action的对账与续跑（`trusted_action_runtime`模块）、宿主显式发起
的续跑（`turn_running.TurnResumer`）。
"""

from __future__ import annotations

from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.runtime_recovery import (
    has_unknown_result,
    recoverable_compaction,
    result_resume_safe,
)
from harnessix.agent.step_collaborators import StepCollaborators
from harnessix.agent.trusted_action_runtime import (
    resume_trusted_action,
    synchronize_waiting_action,
)
from harnessix.domain.errors import KernelError
from harnessix.thread.approvals import (
    remaining_seconds,
)
from harnessix.thread.models import (
    AgentFailure,
    Thread,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn, pending_calls


class TurnRecovery:
    """按持久边界恢复上次进程留下的活跃Turn。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续；只在Runtime打开阶段使用。
    所有权：本类没有状态。
    并发：恢复在Runtime对外开放之前逐个Thread串行执行，不持有Thread锁；用到的协作者在需要时自行取锁。
    """

    def __init__(self, services: KernelServices, steps: StepCollaborators) -> None:
        """记下共用依赖，并从Turn步骤协作者中取出恢复用到的三个。

        Args:
            services: Runtime的共用依赖；本类用到其中的遥测与Trusted Action协调器。
            steps: Turn步骤协作者；本类用压缩协调者补做压缩窗口的激活，用工具执行器续跑Trusted
                Action，用终结器终结不能保留的Turn。
        """
        self._services = services
        self._compaction = steps.compaction
        self._tool_executor = steps.tool_executor
        self._finisher = steps.finisher

    async def recover(self, thread: Thread) -> None:
        """从最新持久事实恢复开放Turn；不确定外部效果保持UNKNOWN且不自动重放。

        在一个`recovery`遥测区间内处理`thread`的活跃Turn（`_recover_open_turn`）。Turn在恢复中被
        终结时，遥测带上终结的失败；Turn保持原状态时只记录状态。

        Args:
            thread: `SessionStore.recovery_threads`返回的Thread，`active_turn_id`不为None（由
                该方法保证，这里只断言）。

        Raises:
            KernelError: 见`_recover_open_turn`；异常经遥测区间记录后原样抛出，使启动失败。
        """
        assert thread.active_turn_id is not None
        turn = get_turn(thread, thread.active_turn_id)
        with self._services.telemetry.operation(
            "recovery",
            thread_id=thread.thread_id,
            turn_id=turn.turn_id,
            trace_context=turn.trace_context,
        ) as operation:
            recovered, was_terminated = await self._recover_open_turn(thread, turn)
            if was_terminated:
                operation.finish(recovered.status.value, recovered.error)
            else:
                operation.finish(recovered.status.value)

    async def _recover_open_turn(self, thread: Thread, turn: Turn) -> tuple[Turn, bool]:
        """按Turn停留的持久边界决定进程重启后如何处理它：保留原状态、交给协调器续跑，或者终结。

        规则按以下顺序应用：
        1. 停在`preparing_context`且有一次压缩恰好在当前序号完成摘要、尚未激活时，先激活该压缩
           窗口（`CompactionCoordinator.activate_window`）。
        2. `accepted`且执行方式为`deferred`：保留。App Server先持久化接受边界再异步驱动，宿主可能在
           调度前退出；此时尚未调用Provider或执行工具，同一`request_id`可以安全续跑。
        3. `waiting_input`：时间预算未用完时保留，否则以`time_budget_exceeded`终结。
        4. `executing_tools`且有安全的续跑边界（`result_resume_safe`）：保留，等待显式续跑。
        5. `executing_tools`且已有结果为`unknown`的Tool Result（进程在记下它之后、终结之前退出）：
           以`interrupted`（`uncertain_effect`）终结（`_finish_uncertain`），不再执行其余调用，也不再
           调用模型。
        6. Trusted Action协调器能处理当前待执行调用时，交给它恢复（`resume_trusted_action`）。续跑把
           某个结果记为`unknown`（以`uncertain_effect`停止）时，同样按规则 5 终结，启动照常继续。
        7. `waiting_approval`：见`_recover_waiting_approval`。
        8. 其余状态：以`interrupted`（`process_interrupted`）终结，不自动重放。

        规则 5、6 与运行中遇到未知结果的处理相同（ADR 0212）：结果已经记下，本轮停止，由用户核对；
        启动不因此失败，同一工作区的其他会话也照常打开。

        本方法在启动阶段调用，不持有Thread锁；各协作者在需要时自行取锁。

        Args:
            thread: 启动时读取的Thread。
            turn: `thread`的活跃Turn。

        Returns:
            处理之后的Turn，以及它是否在本次恢复中被终结。

        Raises:
            KernelError: 激活压缩窗口、Trusted Action恢复（`uncertain_effect`除外，见规则 6）或终结
                失败；Turn停在失败前已提交的状态。
        """
        # 规则 1：摘要已落账、窗口未激活的压缩，先补做激活。
        pending_compaction = recoverable_compaction(turn, thread.sequence)
        if turn.status == TurnStatus.PREPARING_CONTEXT and pending_compaction is not None:
            thread = await self._compaction.activate_window(
                thread.thread_id,
                turn.turn_id,
                pending_compaction.plan.compaction_id,
            )
            turn = get_turn(thread, turn.turn_id)
        # 规则 2 至 4：停在安全边界的Turn保留原状，等待显式续跑或用户输入。
        if turn.status == TurnStatus.ACCEPTED and turn.execution_mode == "deferred":
            return turn, False
        if turn.status == TurnStatus.WAITING_INPUT:
            if remaining_seconds(turn) > 0:
                return turn, False
            return await self._finisher.fail_for_time_budget(thread.thread_id, turn.turn_id), True
        if turn.status == TurnStatus.EXECUTING_TOOLS and result_resume_safe(turn):
            return turn, False
        # 规则 5、6：未知结果到此为止；执行边界归Trusted Action Gateway所有时由协调器续跑。
        recovered = await self._recover_execution_boundary(thread, turn)
        if recovered is not None:
            return recovered
        # 规则 7：等待审批的Turn按时间预算决定。
        if turn.status == TurnStatus.WAITING_APPROVAL:
            return await self._recover_waiting_approval(thread, turn)
        # 规则 8：无法证明外部效果安全，宁可中断，也不猜测执行结果后重放。
        interrupted = await self._finisher.finish(
            thread.thread_id,
            turn.turn_id,
            TurnStatus.INTERRUPTED,
            AgentFailure(code="process_interrupted", message="上次进程中断，未自动重放"),
        )
        return interrupted, True

    async def _recover_execution_boundary(
        self, thread: Thread, turn: Turn
    ) -> tuple[Turn, bool] | None:
        """应用`_recover_open_turn`的规则 5、6：未知结果终结本轮，否则交给Trusted Action协调器续跑。

        Args:
            thread: 启动时读取的Thread。
            turn: `thread`的活跃Turn，已不满足规则 1 至 4。

        Returns:
            规则 5、6 都不适用（协调器不处理当前待执行调用）时为None；否则为处理之后的Turn，以及它
            是否被终结。

        Raises:
            KernelError: Trusted Action续跑抛出的、不是`uncertain_effect`的错误，或终结失败。
        """
        # 规则 5：已有未知结果时，运行中会立即停止；恢复也到此为止，不续跑调用或模型。
        if turn.status == TurnStatus.EXECUTING_TOOLS and has_unknown_result(turn):
            return await self._finish_uncertain(thread, turn), True
        # 规则 6：由协调器按稳定身份核对或续跑。
        try:
            action_turn = await resume_trusted_action(
                self._services.trusted_actions,
                thread,
                turn,
                pending_calls(turn),
                self._tool_executor.execute_calls,
            )
        except KernelError as error:
            if error.code != "uncertain_effect":
                raise
            # 续跑已把结果记为unknown并停止调度：与规则 5 相同，本轮以中断结束，启动照常继续。
            return await self._finish_uncertain(thread, turn), True
        return None if action_turn is None else (action_turn, False)

    async def _finish_uncertain(self, thread: Thread, turn: Turn) -> Turn:
        """以运行中遇到未知结果时的同一失败终结Turn；终结器把它定为`interrupted`（`uncertain_effect`）。

        Args:
            thread: 启动时读取的Thread。
            turn: 已有结果为`unknown`的活跃Turn。

        Returns:
            终结之后的Turn。

        Raises:
            KernelError: 终结失败。
        """
        # 与运行中停止模型循环时的失败相同（`tool_execution._require_continuable_result`）。
        failure = AgentFailure(code="uncertain_effect", message="工具结果未知，禁止继续模型循环")
        return await self._finisher.finish(
            thread.thread_id, turn.turn_id, TurnStatus.FAILED, failure
        )

    async def _recover_waiting_approval(self, thread: Thread, turn: Turn) -> tuple[Turn, bool]:
        """恢复停在`waiting_approval`的Turn：先与Trusted Action账本同步，再决定保留还是终结。

        时间预算未用完时保留；否则以`time_budget_exceeded`终结。

        Args:
            thread: 启动时读取的Thread。
            turn: `thread`中停在`waiting_approval`的活跃Turn。

        Returns:
            处理之后的Turn，以及它是否被终结。

        Raises:
            KernelError: 同步Router决定失败，或终结失败。
        """
        turn = await synchronize_waiting_action(self._services.trusted_actions, thread, turn)
        if remaining_seconds(turn) > 0:
            return turn, False
        return await self._finisher.fail_for_time_budget(thread.thread_id, turn.turn_id), True
