"""维护文件操作的单任务所有权、合作期限和取消收敛；不遗留后台写入者。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from threading import Event
from time import monotonic

from harnessix.domain.errors import KernelError


class MaintenanceIOControl:
    """Store维护文件操作的停止控制：工作线程与事件循环共享一个停止信号与一个总期限；
    SQLite进度回调和文件分块之间的检查共同消费同一期限。

    由`run_maintenance_io`为每次操作创建一个，传给在工作线程里执行的操作函数。
    """

    def __init__(self, timeout_seconds: float = 30.0) -> None:
        """记下从构造时刻起算的总期限。

        Args:
            timeout_seconds: 总期限，单位秒（单调时钟），默认30 秒。
        """
        self._deadline = monotonic() + timeout_seconds
        self._cancelled = Event()

    def cancel(self) -> None:
        """请求停止；由事件循环一侧调用，工作线程在下一次`checkpoint`或SQLite进度回调时观察到。"""
        self._cancelled.set()

    def checkpoint(self) -> None:
        """由工作线程在文件分块之间调用，已被取消或已过期限时中止操作。

        Raises:
            KernelError: `maintenance_io_cancelled`或`maintenance_io_timeout`；两者都成立时报取消。
        """
        if self._cancelled.is_set():
            raise KernelError("maintenance_io_cancelled", "Store维护文件操作已取消")
        if monotonic() >= self._deadline:
            raise KernelError("maintenance_io_timeout", "Store维护文件操作超时")

    def interrupt(self) -> int:
        """作为SQLite进度回调检查停止条件；SQLite回调不得抛Python异常，
        上层捕获中断后调用`checkpoint`重新得到固定的错误原因。

        Returns:
            已被取消或已过期限时返回1（中断正在执行的SQL），否则返回0。
        """
        try:
            self.checkpoint()
        except KernelError:
            return 1
        return 0


async def run_maintenance_io[T](
    operation: Callable[[MaintenanceIOControl], T], *, budget_seconds: float = 30.0
) -> T:
    """在工作线程里执行一次维护文件操作，父Task取消时让工作线程停下并结算后再传播取消，
    不遗留后台写入者。

    流程：
    1. 创建停止控制，把`operation`派发到线程池（只派发一次）；
    2. 以`asyncio.shield`等待结果；
    3. 父Task被取消时置位停止信号，继续等工作线程结束（期间再收到的取消被吸收），
       取走工作线程的异常，再重新抛出取消：父取消始终优先，不把工作线程的失败或成功替换掉取消。

    Args:
        operation: 在工作线程里执行的同步函数；必须在分块之间调用`control.checkpoint()`，
            或把`control.interrupt`装为SQLite进度回调。
        budget_seconds: 操作的总期限，单位秒，默认30 秒。

    Returns:
        `operation`的返回值。

    Raises:
        KernelError: `operation`经检查点抛出的`maintenance_io_cancelled`或`maintenance_io_timeout`，
            以及它自己抛出的其他异常。
        asyncio.CancelledError: 父Task被取消。
    """
    control = MaintenanceIOControl(budget_seconds)
    task = asyncio.create_task(asyncio.to_thread(operation, control))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # 第3步：请求工作线程停下，并等它真正结束。
        control.cancel()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        # 取走工作线程异常；父取消始终优先，不把工作线程失败替换为业务成功。
        if not task.cancelled():
            task.exception()
        raise
