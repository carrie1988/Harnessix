"""Turn的执行外壳：在Turn剩余的时间预算内执行Turn循环，并把循环的每种结局落为持久状态。

每次执行Turn都经过`BoundedTurnRun.run`：新Turn（`TurnRunner`）、Retry Turn（`TurnRetrier`）、显式
续跑（`TurnResumer`）与审批决定之后的续跑（`resume_after_approval`）。它区分五种结局：循环正常返回、
用户取消（`TurnCancelled`）、宿主收回调用方Task（`asyncio.CancelledError`）、超出时间预算
（`TimeoutError`）与其他异常；每种结局对应的终态见`BoundedTurnRun.run`。

本模块不负责：循环内的各个步骤（`turn_drive`）、取消意图的提交与落账（`turn_cancellation`）、终结时
补齐未结算的事实（`turn_finish`）。
"""

from __future__ import annotations

import asyncio
from uuid import UUID

from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.session_baseline import (
    baseline_announcement,
)
from harnessix.agent.step_collaborators import StepCollaborators
from harnessix.agent.turn_cancellation import TurnCanceller
from harnessix.agent.turn_drive import TurnDriver
from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.thread.approvals import (
    remaining_seconds,
)
from harnessix.thread.models import (
    AgentFailure,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn


class BoundedTurnRun:
    """在时间预算内驱动一次Turn执行，并保证执行以确定的持久状态结束。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态；取消令牌由调用方创建并登记在`RuntimeState.active`中。
    并发：`run`由执行该Turn的Task调用，不持有Thread锁；终结与取消落账各自取锁。
    """

    def __init__(
        self,
        services: KernelServices,
        steps: StepCollaborators,
        driver: TurnDriver,
        canceller: TurnCanceller,
    ) -> None:
        """记下共用依赖，以及执行与收尾用到的协作者。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session与故障注入点。
            steps: Turn步骤协作者；本类用宿主说明发布会话基线的开场说明，用终结器提交终态。
            driver: Turn循环。
            canceller: Turn的取消；提交取消意图，并在调用方Task被收回时落账。
        """
        self._services = services
        self._notices = steps.notices
        self._finisher = steps.finisher
        self._driver = driver
        self._canceller = canceller

    async def run(self, thread_id: UUID, turn_id: UUID, token: CancelToken) -> Turn:
        """在Turn剩余的时间预算内驱动Turn循环，并把循环的每种结局落为持久状态。

        流程：
        1. 读取Turn，计算剩余的墙钟秒数（`remaining_seconds`）；已经用完时按超时处理。
        2. Turn仍在`accepted`（第一次驱动）时经过`runtime.after_turn_started`故障注入点。
        3. 在`asyncio.timeout(剩余秒数)`之内：第一次驱动时先发布会话基线的开场说明，再执行
           `TurnDriver.drive`；`TurnDriver.drive`返回后再检查一次取消令牌。

        结局与去向：
        - `TurnDriver.drive`正常返回且令牌未置位：返回它给出的Turn（终态或等待边界）。
        - 用户取消（`TurnCancelled`）：提交`cancelling`后以`cancelled`终结，消息“用户取消了当前
          Turn”。
        - 宿主收回调用方Task（`asyncio.CancelledError`）：经`TurnCanceller.cancel_task`以
          `cancelled`终结（“调用方任务取消”），然后原样抛出取消。
        - 超出时间预算（`TimeoutError`）：以`failed`（`time_budget_exceeded`）终结。
        - 其他异常：令牌已置位时按用户取消处理（用户已经请求取消，之后出现的任何失败都归为
          取消）；否则以`failed`终结，`KernelError`保留其错误码与消息，其他异常记为
          `runtime_error`，原始异常文字不写入Session。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要驱动的Turn。
            token: 本次执行的取消令牌，由调用方登记在`RuntimeState.active`中。

        Returns:
            终结的Turn，或停在等待边界（提问、审批）的Turn。

        Raises:
            KernelError: 终结Turn本身失败（核对待结算效果或提交失败）。
            asyncio.CancelledError: 调用方Task被取消；Turn已落为`cancelled`。
        """
        try:
            # 第 1 步：时间预算从Turn创建时起算，暂停与重启都不重置；用完时不再进入循环。
            turn = get_turn(await self._services.store.get_thread(thread_id), turn_id)
            remaining = remaining_seconds(turn)
            if remaining <= 0:
                raise TimeoutError
            if turn.status == TurnStatus.ACCEPTED:
                self._services.fault("runtime.after_turn_started")
            # 第 3 步：超时到达时`asyncio.timeout`取消循环中正在等待的操作，并在退出时改抛
            # `TimeoutError`，由下面的分支落为`time_budget_exceeded`。
            async with asyncio.timeout(remaining):
                if turn.status == TurnStatus.ACCEPTED:
                    await self._notices.publish_session_baseline_notice(
                        baseline_announcement, thread_id, turn_id, token
                    )
                result = await self._driver.drive(thread_id, turn_id, token)
                # 循环返回与取消同时发生时以取消为准：停在等待边界的Turn也随之取消。
                token.checkpoint()
                return result
        except TurnCancelled:
            await self._canceller.record_cancel(thread_id, turn_id)
            return await self._finisher.finish(
                thread_id,
                turn_id,
                TurnStatus.CANCELLED,
                AgentFailure(code="cancelled", message="用户取消了当前 Turn"),
            )
        except asyncio.CancelledError:
            # 父Task被取消是宿主收回任务，不是用户取消；落账之后必须继续向上传播取消。
            await self._canceller.cancel_task(thread_id, turn_id)
            raise
        except TimeoutError:
            return await self._finisher.fail_for_time_budget(thread_id, turn_id)
        except Exception as exc:
            if token.cancelled:
                await self._canceller.record_cancel(thread_id, turn_id)
                return await self._finisher.finish(
                    thread_id,
                    turn_id,
                    TurnStatus.CANCELLED,
                    AgentFailure(code="cancelled", message="用户取消了当前 Turn"),
                )
            # 第三方异常的原文、请求头与SDK对象不得进入Session，只记录稳定的公开错误码。
            failure = (
                exc.to_failure()
                if isinstance(exc, KernelError)
                else AgentFailure(
                    code="runtime_error", message="Runtime 执行失败；原始异常未持久化"
                )
            )
            return await self._finisher.finish(thread_id, turn_id, TurnStatus.FAILED, failure)
