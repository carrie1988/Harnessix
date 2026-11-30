"""协作式取消：一个Turn内各层共用的取消令牌。

取消不抢占正在运行的代码：持有令牌的代码在安全位置调用`checkpoint()`，或把等待交给`run()`，
由它们在取消发生时抛出`TurnCancelled`。这与取消整个asyncio Task（`asyncio.CancelledError`）
是两回事：前者是用户取消当前Turn，后者是宿主收回任务，两者不能互相替代。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

# `CancelToken.run`所等待操作的结果类型。
T = TypeVar("T")


class TurnCancelled(Exception):
    """当前Turn已被取消；与调用方取消整个asyncio Task（`asyncio.CancelledError`）区分。"""


class CancelToken:
    """一个Turn的取消开关：由发起取消的一方置位，由执行方在检查点观察。

    置位后不可复位；每个Turn使用自己的令牌。令牌绑定创建它的事件循环，不跨线程使用。
    """

    def __init__(self) -> None:
        """创建未置位的令牌；须在将要使用它的事件循环所在线程里创建。"""
        self._event = asyncio.Event()

    @property
    def cancelled(self) -> bool:
        """是否已经请求取消。"""
        return self._event.is_set()

    def cancel(self) -> None:
        """请求取消；可重复调用，正在`run()`中等待的操作会随即被回收。"""
        self._event.set()

    def checkpoint(self) -> None:
        """在可以安全中止的位置调用。

        Raises:
            TurnCancelled: 已经请求取消。
        """
        if self.cancelled:
            raise TurnCancelled

    async def run(self, operation: Awaitable[T], *, preserve_failure: bool = False) -> T:
        """等待`operation`完成，取消先到则中止它并抛出`TurnCancelled`。

        无论哪种结局，返回或抛出前`operation`对应的任务都已结束，不会留下后台任务。

        Args:
            operation: 要等待的操作。
            preserve_failure: 操作与取消同时发生时，若操作自身已经以异常结束，是否抛出
                该异常而不是`TurnCancelled`。托管效果结算时使用：结算失败不得被取消掩盖。

        Returns:
            `operation`的结果。

        Raises:
            TurnCancelled: 取消先于操作完成。
        """
        task = asyncio.ensure_future(operation)
        waiter = asyncio.create_task(self._event.wait())
        try:
            done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            # 取消与操作在同一轮完成时取消优先：即使`operation`已有结果，也抛出`TurnCancelled`。
            if waiter in done:
                raise TurnCancelled
            return task.result()
        finally:
            # 正常返回、抛出`TurnCancelled`、调用方Task被取消（`asyncio.CancelledError`）这三种结局
            # 都执行这里：先取消尚未结束的`task`与`waiter`，再等待两者真正结束，不留下后台任务。
            for child in (task, waiter):
                if not child.done():
                    child.cancel()
            try:
                await asyncio.gather(task, waiter, return_exceptions=True)
            finally:
                # 调用方在`gather`期间再次被取消时，这里同样执行。在`finally`里抛出的操作失败会替换
                # 正在传播的`TurnCancelled`或`asyncio.CancelledError`，因此结算失败不会被取消掩盖。
                failure = _find_operation_failure(task) if preserve_failure else None
                if failure is not None:
                    raise failure


def _find_operation_failure[ResultT](task: asyncio.Future[ResultT]) -> BaseException | None:
    """返回`task`自身结束时抛出的异常。

    `task`尚未结束、已被取消、正常完成或以`TurnCancelled`结束时返回None。

    Args:
        task: `CancelToken.run`包装操作得到的任务。

    Returns:
        任务以`TurnCancelled`以外的异常结束时返回该异常，否则返回`None`。
    """
    if not task.done() or task.cancelled():
        return None
    failure = task.exception()
    return None if isinstance(failure, TurnCancelled) else failure


def parent_cancel_checkpointer(check: Callable[[], None]) -> Callable[[], None]:
    """给同步检查点加上“父Task被取消”的观察。

    长时间的同步计算没有`await`，收不到`asyncio.CancelledError`。返回的检查点先调用`check`，
    再看当前Task自创建检查点以来是否又被请求取消，是则抛出`asyncio.CancelledError`。
    创建之前已经挂起的取消不在此传播，仍由调用方在下一个`await`处收到。

    Args:
        check: 原有的检查点，例如`CancelToken.checkpoint`。

    Returns:
        供同步计算周期性调用的检查点。
    """
    task = asyncio.current_task()
    # 创建检查点时当前Task已挂起的取消请求数；之后只有新增的取消请求才在检查点里抛出。
    initial_count = task.cancelling() if task is not None else 0

    def checkpoint() -> None:
        """先调用原检查点，再在当前Task新增了取消请求时抛出`asyncio.CancelledError`。"""
        check()
        if task is not None and task.cancelling() > initial_count:
            raise asyncio.CancelledError

    return checkpoint
