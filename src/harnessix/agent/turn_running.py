"""Turn的执行入口：接受并执行新Turn（`TurnRunner`）、创建并执行Retry Turn（`TurnRetrier`）、显式续跑
停在持久边界的Turn（`TurnResumer`）。

三个入口的共同结构：把（Thread、取消令牌、当前Task）登记到`RuntimeState.active`，在遥测区间内经
`BoundedTurnRun.run`执行Turn，处理宿主可以当场决定的审批（`AutomaticApprovals`），最后移除登记。
调用方Task被取消时经`TurnCanceller.cancel_task`把Turn落为确定的终态，再把取消原样抛出。

本模块不负责：接纳的幂等规则（`turn_admission`）、执行的时间预算与各种结局（`turn_bounded_run`）、
Turn循环（`turn_drive`）。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from uuid import UUID

from harnessix.agent.automatic_approvals import AutomaticApprovals
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.public_boundary import PublicBoundary
from harnessix.agent.runtime_state import RuntimeState
from harnessix.agent.trusted_action_runtime import (
    resume_after_approval,
)
from harnessix.agent.turn_admission import (
    RETRY_INSTRUCTIONS,
    TurnAdmission,
    require_resumable_turn,
)
from harnessix.agent.turn_bounded_run import BoundedTurnRun
from harnessix.agent.turn_cancellation import TurnCanceller
from harnessix.agent.turn_finish import TurnFinisher
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.ids import new_id
from harnessix.domain.models import (
    TraceContext,
)
from harnessix.thread.approvals import (
    overdue_wait,
)
from harnessix.thread.models import (
    TERMINAL_TURNS,
    Budget,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn


@dataclass(frozen=True, slots=True, kw_only=True)
class TurnExecutionCollaborators:
    """执行一个已登记的Turn用到的三个协作者；三个执行入口共用同一份，字段不再替换。"""

    # Turn的执行外壳：在时间预算内驱动Turn循环，并把结局落为持久状态。
    bounded_run: BoundedTurnRun
    # 宿主应答器的系统审批：执行停在宿主可以当场决定的审批时，批准并续跑。
    approvals: AutomaticApprovals
    # Turn的取消：调用方Task被收回时把Turn落为`cancelled`。
    canceller: TurnCanceller


class _TurnStarter:
    """`TurnRunner`与`TurnRetrier`共用的依赖：两者都先接纳一个Turn，再在调用方的Task中执行它。

    生命周期：`assemble_runtime`为每个子类创建一个实例，随Runtime存续。
    所有权：没有状态；执行登记写入`RuntimeState.active`，并在执行结束时移除。
    并发：不同Thread的Turn可以并行执行；调用方不得已持有该Thread的锁（锁不可重入）。
    """

    def __init__(
        self,
        services: KernelServices,
        state: RuntimeState,
        boundary: PublicBoundary,
        admission: TurnAdmission,
        execution: TurnExecutionCollaborators,
    ) -> None:
        """记下共用依赖、调度状态、入站保护、接纳入口与执行协作者。

        Args:
            services: Runtime的共用依赖；本类只用其中的遥测。
            state: Runtime的调度状态；本类用它核对Runtime已经打开，并登记正在执行的Turn。
            boundary: 公共边界的保护检查；检查调用方给出的Trace Context。
            admission: Turn的接纳入口。
            execution: 执行一个已登记的Turn用到的协作者。
        """
        self._services = services
        self._state = state
        self._boundary = boundary
        self._admission = admission
        self._bounded_run = execution.bounded_run
        self._approvals = execution.approvals
        self._canceller = execution.canceller


class TurnRunner(_TurnStarter):
    """接受一个新Turn，并在调用方的Task中执行它；构造参数与并发约定见`_TurnStarter`。"""

    async def run_turn(
        self,
        thread_id: UUID,
        prompt: str,
        *,
        request_id: str,
        budget: Budget | None = None,
        trace_context: TraceContext | None = None,
    ) -> Turn:
        """接受并在当前Task中执行一个新Turn，直到它终结或停在等待边界（提问、人工审批）。

        流程：
        1. 对`trace_context`做入站保护检查；生成随机的Turn ID与新的取消令牌，把（Thread、令牌、
           当前Task）登记到`RuntimeState.active`，使`cancel`与关闭能找到正在执行的Turn。
        2. 在`turn`遥测区间内接纳Turn（`TurnAdmission.accept`，执行方式`immediate`）。`request_id`
           已被接纳过时不再执行，直接取已有Turn作为结果。
        3. 新接纳的Turn交给`BoundedTurnRun.run`驱动；`BoundedTurnRun.run`把Turn循环中的错误、用户
           取消与超时都落为终态并返回。
        4. 结果停在宿主可以当场决定的审批时，由宿主应答器批准并继续
           （`AutomaticApprovals.settle`）。
        5. 无论成败，从`RuntimeState.active`移除登记。

        调用本方法的Task被取消（`asyncio.CancelledError`）时：重新读取持久事实，若Turn已经接纳
        且仍是活跃Turn，则以`cancelled`（“调用方任务取消”）终结它，然后原样抛出取消。

        Args:
            thread_id: 见`AgentRuntime.run_turn`的同名参数。
            prompt: 见`AgentRuntime.run_turn`的同名参数。
            request_id: 见`AgentRuntime.run_turn`的同名参数。
            budget: 见`AgentRuntime.run_turn`的同名参数。
            trace_context: 见`AgentRuntime.run_turn`的同名参数。

        Returns:
            见`AgentRuntime.run_turn`。

        Raises:
            KernelError: 见`AgentRuntime.run_turn`。
            asyncio.CancelledError: 见`AgentRuntime.run_turn`。
        """
        self._state.ensure_open()
        if trace_context is not None:
            await self._boundary.validate_input(trace_context.model_dump(mode="json"))
        limits = budget or Budget()
        # 第 1 步：先登记再接纳，接纳完成的瞬间`cancel`就能找到这个Turn的令牌。
        turn_id = new_id()
        token = CancelToken()
        task = asyncio.current_task()
        assert task is not None
        self._state.active[turn_id] = (thread_id, token, task)
        try:
            with self._services.telemetry.operation(
                "turn",
                thread_id=thread_id,
                turn_id=turn_id,
                trace_context=trace_context,
            ) as operation:
                turn, accepted = await self._admission.accept(
                    thread_id,
                    turn_id,
                    prompt,
                    request_id,
                    limits,
                    self._services.telemetry.trace_context() or trace_context,
                )
                operation.bind_turn(turn.turn_id)
                # 第 3、4 步：只驱动本次新接纳的Turn；重复请求返回已有Turn，不再驱动。
                result = (
                    await self._bounded_run.run(thread_id, turn_id, token) if accepted else turn
                )
                result = await self._approvals.settle(thread_id, turn_id, token, result)
                operation.finish(result.status.value, result.error)
                return result
        except asyncio.CancelledError:
            # 接受事务的 commit 可能已经成功；取消后重新读取持久事实。
            await self._canceller.cancel_task(thread_id, turn_id)
            raise
        finally:
            self._state.active.pop(turn_id, None)


class TurnRetrier(_TurnStarter):
    """从可重试的终态创建一个Retry Turn，并在调用方的Task中执行它；构造参数见`_TurnStarter`。"""

    async def retry_turn(
        self,
        thread_id: UUID,
        source_turn_id: UUID,
        *,
        request_id: str,
        budget: Budget | None = None,
        trace_context: TraceContext | None = None,
    ) -> Turn:
        """从最新可重试终态创建新Turn；不重开来源，也不自动越过未知效果。

        流程与`TurnRunner.run_turn`相同，区别是：用户消息是`RETRY_INSTRUCTIONS`，`TurnStarted`
        记录来源Turn，接纳时核对来源可以重试（`require_retryable_source`），遥测区间名为`retry`。
        来源Turn保持原样，它的错误、用量与Item仍可审计。

        Args:
            thread_id: 见`AgentRuntime.retry_turn`的同名参数。
            source_turn_id: 见`AgentRuntime.retry_turn`的同名参数。
            request_id: 见`AgentRuntime.retry_turn`的同名参数。
            budget: 见`AgentRuntime.retry_turn`的同名参数。
            trace_context: 见`AgentRuntime.retry_turn`的同名参数。

        Returns:
            见`AgentRuntime.retry_turn`。

        Raises:
            KernelError: 见`AgentRuntime.retry_turn`。
            asyncio.CancelledError: 见`AgentRuntime.retry_turn`。
        """
        self._state.ensure_open()
        if trace_context is not None:
            await self._boundary.validate_input(trace_context.model_dump(mode="json"))
        limits = budget or Budget()
        # 与`TurnRunner.run_turn`相同：先登记取消令牌与当前Task，再接纳。
        turn_id = new_id()
        token = CancelToken()
        task = asyncio.current_task()
        assert task is not None
        self._state.active[turn_id] = (thread_id, token, task)
        try:
            with self._services.telemetry.operation(
                "retry",
                thread_id=thread_id,
                turn_id=turn_id,
                trace_context=trace_context,
            ) as operation:
                turn, accepted = await self._admission.accept(
                    thread_id,
                    turn_id,
                    RETRY_INSTRUCTIONS,
                    request_id,
                    limits,
                    self._services.telemetry.trace_context() or trace_context,
                    retry_of_turn_id=source_turn_id,
                )
                operation.bind_turn(turn.turn_id)
                result = (
                    await self._bounded_run.run(thread_id, turn.turn_id, token)
                    if accepted
                    else turn
                )
                result = await self._approvals.settle(thread_id, turn.turn_id, token, result)
                operation.finish(result.status.value, result.error)
                return result
        except asyncio.CancelledError:
            # 宿主收回了调用方Task：重读持久事实，已接纳且仍活跃的Turn以`cancelled`终结。
            await self._canceller.cancel_task(thread_id, turn_id)
            raise
        finally:
            self._state.active.pop(turn_id, None)


class TurnResumer:
    """显式续跑一个停在持久边界的Turn。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态；执行登记写入`RuntimeState.active`，并在续跑结束时移除。
    并发：续跑前的核对与登记在Thread锁内完成，同一Turn的两个并发续跑只有一个能登记为执行方，另一个
    以`turn_busy`拒绝。调用方不得已持有该Thread的锁（锁不可重入）。
    """

    def __init__(
        self,
        services: KernelServices,
        state: RuntimeState,
        finisher: TurnFinisher,
        execution: TurnExecutionCollaborators,
    ) -> None:
        """记下共用依赖、调度状态、Turn终结器与执行协作者。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session、遥测与Trusted Action协调器。
            state: Runtime的调度状态；本类用它核对Runtime已经打开、取得Thread锁，并登记正在执行
                的Turn。
            finisher: Turn终结器；等待边界超过时间预算时以`time_budget_exceeded`终结Turn。
            execution: 执行一个已登记的Turn用到的协作者。
        """
        self._services = services
        self._state = state
        self._finisher = finisher
        self._bounded_run = execution.bounded_run
        self._approvals = execution.approvals
        self._canceller = execution.canceller

    async def resume_turn(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """显式续跑一个停在持久边界的Turn，直到它终结或再次停在等待边界。

        App Server在`accept_turn`、`accept_retry_turn`之后的后台任务中调用它，客户端答复提问
        或审批之后也经它继续。续跑的步骤见`_resume_turn`。

        调用本方法的Task被取消（`asyncio.CancelledError`）时：若Turn没有登记在`RuntimeState.active`中（取消
        在开始执行之前到达，或执行已经结束），只对仍停在`accepted`的Turn提交`cancelled`终态，
        否则它会一直停在`accepted`；正由其他任务执行的Turn、停在等待审批或提问的Turn保持原状。
        随后原样抛出取消。

        Args:
            thread_id: 见`AgentRuntime.resume_turn`的同名参数。
            turn_id: 见`AgentRuntime.resume_turn`的同名参数。

        Returns:
            见`AgentRuntime.resume_turn`。

        Raises:
            KernelError: 见`AgentRuntime.resume_turn`。
            asyncio.CancelledError: 见`AgentRuntime.resume_turn`。
        """
        try:
            return await self._resume_turn(thread_id, turn_id)
        except asyncio.CancelledError:
            # 取消可能在开始执行之前到达（取锁、读取Thread期间）。尚未开始的Turn同样提交确定性的
            # 取消终态，否则它停在accepted（宿主关闭的宽限期很短时复现）。正在由其他任务执行的Turn、
            # 等待审批或提问的Turn保持原状。
            if turn_id not in self._state.active:
                await self._canceller.cancel_task(thread_id, turn_id, only_accepted=True)
            raise

    async def _resume_turn(self, thread_id: UUID, turn_id: UUID) -> Turn:
        """在Thread锁内核对Turn可以续跑并登记为正在执行，然后驱动它，直到等待边界或终态。

        步骤：
        1. 在Thread锁内：已终结的Turn原样返回；未过期的`waiting_input`原样返回；其余状态按
           `require_resumable_turn`核对；未过期时核对Turn不在执行中，并登记取消令牌与当前Task。
        2. 停在等待边界且已超过时间预算时（`overdue_wait`），以`time_budget_exceeded`终结Turn。
        3. 否则在`turn`遥测区间内：补做崩溃前未落盘的系统审批（`AutomaticApprovals.approve`），
           续跑Turn（`resume_after_approval`→`BoundedTurnRun.run`），再处理续跑中出现的可由宿主
           决定的审批。
        4. 无论成败，从正在执行的Turn表中移除该Turn。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要续跑的Turn。

        Returns:
            Turn已终结时原样返回；停在未过期的`waiting_input`时原样返回；超时终结时返回`failed`
            的Turn；否则返回续跑之后终结或停在等待边界的Turn。

        Raises:
            KernelError: `runtime_closed`、`turn_not_found`、`turn_not_resumable`、`turn_busy`
                （同一Turn已在本Runtime中执行）；续跑中的错误由`BoundedTurnRun.run`落为终态，终结或宿主
                应答器提交决定本身失败时原样抛出。
        """
        self._state.ensure_open()
        # 本次续跑专用的取消令牌；只有通过第 1 步的核对后才登记到`RuntimeState.active`。
        token = CancelToken()
        task = asyncio.current_task()
        assert task is not None
        # 第 1 步：核对与登记在同一把锁内完成，两个并发续跑只有一个能登记为执行方。
        async with self._state.lock(thread_id):
            turn = get_turn(await self._services.store.get_thread(thread_id), turn_id)
            if turn.status in TERMINAL_TURNS:
                return turn
            expire_waiting_input = overdue_wait(turn)  # 含审批过期后的续跑（Beta Issue #39）
            if turn.status == TurnStatus.WAITING_INPUT and not expire_waiting_input:
                return turn
            require_resumable_turn(turn, expire_waiting_input)
            if not expire_waiting_input and turn_id in self._state.active:
                raise KernelError("turn_busy", "Turn 已在执行")
            if not expire_waiting_input:
                self._state.active[turn_id] = (thread_id, token, task)
        # 第 2 步：终结在锁外进行，`TurnFinisher.finish`自己取同一把锁（锁不可重入）。
        if expire_waiting_input:
            return await self._finisher.fail_for_time_budget(thread_id, turn_id)
        # 第 3 步在`turn`遥测区间内续跑；第 4 步在`finally`中移除登记，异常与取消时同样执行。
        try:
            with self._services.telemetry.operation(
                "turn",
                thread_id=thread_id,
                turn_id=turn_id,
                trace_context=turn.trace_context,
            ) as operation:
                # 恢复路径：审批请求已落盘、系统决定尚未落盘时崩溃，重启后在这里补批。
                await self._approvals.approve(thread_id, turn_id)
                result = await resume_after_approval(
                    self._services.trusted_actions,
                    thread_id,
                    turn_id,
                    token,
                    self._bounded_run.run,
                )
                result = await self._approvals.settle(thread_id, turn_id, token, result)
                operation.finish(result.status.value, result.error)
                return result
        finally:
            self._state.active.pop(turn_id, None)
