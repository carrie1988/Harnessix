"""记录 Runtime Thread 锁的实际持锁 Task，不改变标准库的等待与取消语义。

每个`AgentRuntime`为每个 Thread 登记一把`RuntimeThreadLock`（`RuntimeState.lock`），所有改写该
Thread 的命令在这把锁内串行执行。锁只在本进程、本`AgentRuntime`实例内有效：两个 Runtime 里
同一个 Thread 的锁互不相干；防止两个进程同时驱动同一个 Session 的是 Session 的`runtime_owner`。

与`asyncio.Lock`相比，本类额外记录成功获取锁的 Task，用来回答“当前 Task 是否正持有这把锁”：
`RuntimeState.require_thread_lock`与 Trusted Action 在借用锁同步审批决定时
（`trusted_action_session._sync_action_decision_in_owned_thread`）都依赖这一核对。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Literal

from harnessix.domain.errors import KernelError


class RuntimeThreadLock(asyncio.Lock):
    """只允许成功获取锁的原 Task 释放；锁保持非重入。

    创建者：`RuntimeState.lock`按 Thread 惰性创建并登记在`RuntimeState.locks`里，随 Runtime 存续。
    使用者：`AgentRuntime`各个命令的协作者、`KernelServices.thread_lock`的全部调用方，以及
    Trusted Action 协调器（借用锁时只核对、不获取也不释放）。

    并发约束：
    - 等待、唤醒与取消沿用`asyncio.Lock`：在等待中被取消的 Task 不会成为持锁者，也不会吞掉
      下一个等待者的唤醒。
    - 非重入：持锁 Task 再次`acquire`会一直等待自己释放，即死锁；调用方不得在持锁时再取同一把锁。
    - 只有持锁 Task 能释放；其他 Task 或不在 Task 中的回调调用`release`时抛出
      `runtime_thread_lock_unowned`，锁保持原持有者。

    Attributes:
        _owner: 成功获取锁的 Task；锁空闲时为 None。
        _owner_generation: 本次持锁的代际标记，每次成功获取都换成一个新对象，锁空闲时为 None。
            `observe_owner`据此区分“同一 Task 仍持有本次的锁”与“同一 Task 释放后又重新获取”。
    """

    def __init__(self) -> None:
        """创建一把空闲的锁：没有持锁 Task，也没有持锁代际。"""
        super().__init__()
        self._owner: asyncio.Task[object] | None = None
        self._owner_generation: object | None = None

    async def acquire(self) -> Literal[True]:
        """在当前 Task 中获取锁，并登记当前 Task 为持锁者、生成新的持锁代际。

        流程：
        1. 取得当前 Task；不在 Task 中（例如`loop.call_soon`的回调里）时抛错，不进入等待。
        2. 按`asyncio.Lock`的规则等待锁；等待中被取消时`asyncio.CancelledError`原样传出，
           持锁者与代际保持不变。
        3. 获取成功后立即登记持锁 Task 与新代际；两步之间没有挂起点，取消无法插在中间。

        Returns:
            恒为 True（与`asyncio.Lock.acquire`相同）。

        Raises:
            KernelError: `runtime_thread_lock_unowned`，调用时不在任何 asyncio Task 中。
            asyncio.CancelledError: 等待锁期间当前 Task 被取消。
        """
        task = asyncio.current_task()
        if task is None:
            raise KernelError("runtime_thread_lock_unowned", "Thread 锁必须由 asyncio Task 获取")
        acquired = await super().acquire()
        # 成功获取后到登记之间没有挂起点；等待取消不会改写原持锁者。
        self._owner = task
        self._owner_generation = object()
        return acquired

    def require_current_owner(self) -> None:
        """核对当前 Task 正持有这把锁；不获取、不释放、不改变任何状态。

        没有运行中的事件循环时，`asyncio.current_task`抛出的`RuntimeError`按“不在 Task 中”处理。

        Raises:
            KernelError: `runtime_thread_lock_unowned`，当前不在 Task 中、锁空闲，或持锁者是
                别的 Task。
        """
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is None or not self.locked() or self._owner is not task:
            raise KernelError("runtime_thread_lock_unowned", "当前 Task 未持有 Runtime Thread 锁")

    def observe_owner(self) -> Callable[[], None]:
        """由当前持锁 Task 签发本次持锁的只读观察函数，不授予持锁或释放权限。

        观察函数冻结签发时的持锁 Task 与持锁代际。任何 Task（包括持锁 Task 派生的子 Task）都可以
        调用它，确认原持锁 Task 仍以同一代际持有这把锁；同一 Task 释放后再获取，代际已变，旧的
        观察函数随即失效。

        Returns:
            无参数的观察函数：锁仍由签发时的 Task 以同一代际持有时正常返回，否则抛出
            `KernelError`（`runtime_thread_lock_unowned`）。

        Raises:
            KernelError: `runtime_thread_lock_unowned`，调用`observe_owner`的不是当前持锁 Task。
        """
        RuntimeThreadLock.require_current_owner(self)
        owner = self._owner
        generation = self._owner_generation

        def observer() -> None:
            """核对锁仍由签发时的 Task 以同一代际持有。

            Raises:
                KernelError: `runtime_thread_lock_unowned`，锁已空闲、换了持锁 Task，或同一 Task
                    重新获取后代际已变。
            """
            # 冻结原 Task 与本次代际；同一 Task 再次持锁也不能使旧观察函数恢复有效。
            if (
                not self.locked()
                or self._owner is not owner
                or self._owner_generation is not generation
            ):
                raise KernelError(
                    "runtime_thread_lock_unowned", "当前 Task 未持有 Runtime Thread 锁"
                )

        return observer

    def release(self) -> None:
        """由持锁 Task 释放锁，并清除持锁者与持锁代际。

        先核对所有权，核对失败时锁保持原持有者。释放后到清除登记之间没有挂起点，被唤醒的下一个
        等待者要到下一轮事件循环才运行，因此它看到的总是已清除的登记，再由它自己的`acquire`登记。

        Raises:
            KernelError: `runtime_thread_lock_unowned`，调用者不是当前持锁 Task（见
                `require_current_owner`）。
        """
        self.require_current_owner()
        super().release()
        self._owner = None
        self._owner_generation = None
