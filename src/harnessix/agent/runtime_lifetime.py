"""Runtime的打开与关闭：取得与释放Session的宿主身份，启动恢复，回收正在执行的Turn。

`RuntimeLifetime`承担`AgentRuntime`的`async with`协议。进入时取得Session的Runtime宿主身份、初始化
Session、恢复上次进程留下的活跃Turn（`TurnRecovery`）、启动过期Artifact正文的后台回收；退出时拒绝
新的调用、取消并等待正在执行的Turn、等待持锁的命令提交完、关闭Trusted Action协调器与回收器，最后
释放宿主身份。

并发与取消：关闭在独立Task中执行并以`asyncio.shield`等待，调用方Task被取消也不打断关闭，原因见
`RuntimeLifetime.close`。

本模块不负责：单个Turn的恢复规则（`turn_recovery`）、Turn被取消时的落账（`turn_cancellation`）。
"""

from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager
from types import TracebackType

from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.runtime_state import RuntimeState
from harnessix.agent.trusted_action_runtime import (
    close_trusted_actions,
)
from harnessix.agent.turn_recovery import TurnRecovery
from harnessix.artifacts.reclaim import ArtifactReclaimer, start_artifact_reclaim
from harnessix.domain.errors import KernelError
from harnessix.tools.runtime import _drain


class RuntimeLifetime:
    """管理一个`AgentRuntime`从打开到关闭期间的宿主身份与后台资源。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类持有已进入的宿主身份上下文与Artifact回收器；打开标志、Thread锁表与正在执行的Turn表
    归`RuntimeState`。
    并发：`open`与`close`由执行`async with AgentRuntime(...)`的Task调用，二者不并发。

    Attributes:
        owner: 已进入的`store.runtime_owner()`上下文；None表示尚未打开或已经关闭。
    """

    def __init__(
        self, services: KernelServices, state: RuntimeState, recovery: TurnRecovery
    ) -> None:
        """记下共用依赖、调度状态与启动恢复；不读写Session，也不取得宿主身份。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session、Artifact发布器与Trusted Action
                协调器。
            state: Runtime的调度状态；本类置位与清除打开标志，关闭时读取Thread锁表与正在执行的
                Turn表。
            recovery: 启动恢复；`open`对每个仍有活跃Turn的Thread调用它。
        """
        self._services = services
        self._state = state
        self._recovery = recovery
        self.owner: AbstractAsyncContextManager[None] | None = None
        # 过期Artifact正文的后台回收器；`open`启动，`_close_runtime`停止；未启动时为None。
        self._reclaimer: ArtifactReclaimer | None = None

    async def open(self) -> None:
        """打开Runtime：取得Session的Runtime宿主身份，初始化Session，恢复上次进程留下的活跃Turn。

        流程：
        1. 已经打开（持有宿主身份）时以`runtime_open`拒绝，不改变任何状态。
        2. 进入`store.runtime_owner()`取得宿主身份；已有其他宿主时以`runtime_busy`失败，Runtime
           保持未打开。
        3. 置为已打开，初始化Session（建立或升级存储结构）。
        4. 一次读取校验全部Thread（`recovery_threads`），对每个仍有活跃Turn的Thread执行
           `TurnRecovery.recover`。任一Thread损坏时启动失败关闭，即使它没有活跃Turn。
        5. 启动过期Artifact正文的后台回收（ADR 0164）；发布器不支持回收时不启动。

        第 3 至 5 步抛出任何异常（包括`asyncio.CancelledError`）时：置为未打开，释放宿主身份，
        原样抛出；已经提交的恢复事实保留，下次打开时从新的持久状态继续恢复。

        Raises:
            KernelError: `runtime_open`、`runtime_busy`，Session初始化或校验失败，或恢复某个
                Turn失败（错误码见`TurnRecovery._recover_open_turn`）。
        """
        if self.owner is not None:
            raise KernelError("runtime_open", "Runtime 不能重复打开")
        owner = self._services.store.runtime_owner()
        await owner.__aenter__()
        self.owner = owner
        self._state.open = True
        try:
            await self._services.store.initialize()
            for thread in await self._services.store.recovery_threads():
                await self._recovery.recover(thread)
            # 过期正文不自动回收会使工作区存储只增不减，最终每次归档都撞全局配额（ADR 0164）。
            self._reclaimer = await start_artifact_reclaim(self._services.artifacts)
        except BaseException:
            # 打开失败必须释放宿主身份，否则同一Session的下一个Runtime会一直以`runtime_busy`失败。
            self._state.open = False
            self.owner = None
            await owner.__aexit__(None, None, None)
            raise

    async def close(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """关闭Runtime：拒绝新的调用，在独立Task中完成关闭（`_close_runtime`），并保证它做完。

        流程：
        1. 置为未打开；此后公共方法以`runtime_closed`拒绝。
        2. 在新建的Task中执行`_close_runtime`，用`asyncio.shield`等待它。
        3. 调用本方法的Task在等待期间被取消时，关闭Task不随之取消：先等它真正结束（`_drain`，
           期间再到达的取消也不打断），再把`asyncio.CancelledError`原样抛出。关闭必须做完，
           否则会留下仍可提交事件的后台执行，宿主身份也不会释放。

        Args:
            exc_type: `async with`块内抛出的异常类型；正常退出时为None。
            exc: `async with`块内抛出的异常；正常退出时为None。
            traceback: 该异常的回溯；正常退出时为None。三者原样转交宿主身份上下文的退出。

        Raises:
            asyncio.CancelledError: 调用本方法的Task在关闭期间被取消；关闭已经完成。
        """
        self._state.open = False
        closing = asyncio.create_task(self._close_runtime(exc_type, exc, traceback))
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await _drain(closing)
            raise

    async def _close_runtime(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """取消并回收正在执行的Turn，等待持锁操作结束，关闭各端口，最后释放宿主身份。

        流程：
        1. 对`RuntimeState.active`中每个Turn置位取消令牌（用户级取消：执行方在下一个检查点以
           `cancelled`终结Turn），并等待执行这些Turn的Task全部结束；Task的异常被收集，不在这里抛出。
        2. 依次取得再释放每个Thread锁：答复审批、答复提问、Steering与Thread操作不登记在
           `RuntimeState.active`中，关闭开始时仍持有锁的命令必须先提交完。
        3. 关闭Trusted Action协调器，停止Artifact回收器。
        4. 退出宿主身份上下文（`runtime_owner`），把`async with`块的异常信息原样转交。

        任一步抛出异常时后续步骤不再执行，异常原样抛出。

        Args:
            exc_type: 见`close`。
            exc: 见`close`。
            traceback: 见`close`。
        """
        # 第 1 步：用令牌取消而不是取消Task，使每个Turn都能提交确定的`cancelled`终态。
        tasks = []
        for _, token, task in tuple(self._state.active.values()):
            token.cancel()
            tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # 答复审批不占用模型运行槽；关闭仍须等待持有 Thread 锁的复核/决定提交。
        for lock in tuple(self._state.locks.values()):
            async with lock:
                pass
        # 第 3、4 步：先关闭各端口，最后释放宿主身份，此后另一个Runtime才能打开同一Session。
        close_trusted_actions(self._services.trusted_actions)
        if self._reclaimer is not None:
            await self._reclaimer.stop()
            self._reclaimer = None
        if self.owner is not None:
            await self.owner.__aexit__(exc_type, exc, traceback)
            self.owner = None
