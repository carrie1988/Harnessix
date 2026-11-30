"""同步末端读的操作局部控制；不改变原 Store、认证算法或共享回调。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from harnessix.domain.errors import KernelError
from harnessix.workspace.native_observation_io import UpstreamCheckpointError


def _task() -> object | None:
    """返回当前的asyncio Task；不在事件循环里时为`None`。

    Returns:
        当前Task对象，或`None`（没有运行中的事件循环，或在事件循环里但不在Task中）。
    """
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@dataclass(slots=True)
class _TerminalRead:
    """一次同步末端读取作用域的状态：只持有本次原读取资源与控制。

    由`terminal_read_scope`在进入时创建并放进`_CURRENT`，退出时把`active`置假。
    作用域记下进入它的线程与Task；复制上下文（例如`contextvars.copy_context`或新建的Task）
    延迟使用同一对象时，线程、Task或`active`对不上，`check`即拒绝，
    防止控制在作用域结束后或在另一个执行身份上被借用。

    Attributes:
        owners: （原Workspace Transaction Store，原Audit）两个对象；
            只有它们的读取消费本作用域的控制。
        read_blob: 原Workspace Transaction Store的严格CAS读取函数；Audit的父闭包在作用域内借用它。
        checkpoint: 本次操作的内部控制（取消与时限检查）。
        thread: 进入作用域的线程标识（`threading.get_ident()`）。
        task: 进入作用域时的asyncio Task；不在Task里进入时为`None`。
        active: 作用域是否仍然有效；退出时置为假。
    """

    owners: tuple[object, object] = field(repr=False)
    read_blob: Callable[[str], bytes] = field(repr=False)
    checkpoint: Callable[[], None] = field(repr=False)
    thread: int
    task: object | None = field(repr=False)
    active: bool = True

    def read(self, digest: str) -> bytes:
        """在作用域控制下用原严格CAS读取一个Blob，供Audit的父闭包读取使用。

        读取前后各检查一次作用域与控制；控制抛出的异常包成`UpstreamCheckpointError`，
        使它穿过父闭包读取的“坏数据”分类而保留原来的来源，不被改判为正文损坏。

        Args:
            digest: Blob的SHA-256。

        Returns:
            Blob正文（已经过原Store的严格CAS校验）。

        Raises:
            UpstreamCheckpointError: 作用域已失效或控制抛出异常，`error`属性是原始异常。
            KernelError: 原CAS读取报告的错误（如Blob损坏）。
        """
        self._protected_check()
        body = self.read_blob(digest)
        self._protected_check()
        return body

    def check(self) -> None:
        """确认作用域仍然有效（尚未退出，且仍在进入它的线程与Task上），再运行本次读取的检查点。

        Raises:
            KernelError: `terminal_read_scope_invalid`，作用域已退出，或在另一个线程或Task上使用。
            BaseException: 检查点抛出的任何异常（取消、超时），原样传出。
        """
        if not self.active or self.thread != threading.get_ident() or self.task is not _task():
            raise KernelError("terminal_read_scope_invalid", "同步末端读取作用域已经失效")
        self.checkpoint()

    def _protected_check(self) -> None:
        """运行`check`，把它抛出的任何异常包成`UpstreamCheckpointError`。

        Raises:
            UpstreamCheckpointError: `check`失败，`error`属性是原始异常。
        """
        try:
            self.check()
        except BaseException as error:
            raise UpstreamCheckpointError(error) from None


# 当前上下文的末端读取作用域；`None`表示不在作用域内。用`ContextVar`而不是全局变量，
# 使作用域只对进入它的执行上下文可见。
_CURRENT: ContextVar[_TerminalRead | None] = ContextVar("harnessix_terminal_read", default=None)


def _scope(owner: object) -> _TerminalRead | None:
    """返回当前上下文里的末端读取作用域；`owner`不是进入作用域时登记的两个对象之一时视为没有。

    Args:
        owner: 调用方对象（某个Store或Audit），按身份（`is`）比较。

    Returns:
        当前作用域，或`None`（不在作用域内，或`owner`不是本作用域登记的对象，无关Store不受影响）。
    """
    scope = _CURRENT.get()
    if scope is None or not any(owner is original for original in scope.owners):
        return None
    return scope


def run_store_read_checkpoint(owner: object, original: Callable[[], None] | None) -> None:
    """运行Store读取时的检查点：在末端读取作用域内改用本次内部控制，作用域外保留原回调。

    Args:
        owner: 正在读取的Store或Audit。
        original: 该对象构造时登记的检查点；`None`表示没有。

    Raises:
        KernelError: `terminal_read_scope_invalid`，作用域已失效或跨线程、跨Task使用。
        BaseException: 内部控制或原回调抛出的异常，原样传出。
    """
    scope = _scope(owner)
    if scope is not None:
        scope.check()
    elif original is not None:
        original()


def terminal_parent_reader(owner: object) -> Callable[[str], bytes] | None:
    """返回Audit在末端读取作用域内读取父闭包所用的读取函数：借用原Workspace Store的严格CAS读取。

    作用域内不调用共享构造的Reader，避免任意构造的Reader在读取后产生副作用。

    Args:
        owner: 调用方Audit对象。

    Returns:
        作用域的`_TerminalRead.read`；不在作用域内或`owner`不属于本作用域时返回`None`，
        调用方改用自己的Reader。
    """
    scope = _scope(owner)
    return None if scope is None else scope.read


def require_store_write_allowed(owner: object) -> None:
    """要求当前不在该对象的末端读取作用域内；作用域内不允许同一原资源转为业务写入。

    Args:
        owner: 准备写入的Store或Audit。

    Raises:
        KernelError: `terminal_read_write_denied`，`owner`处于活跃的末端读取作用域内。
    """
    if _scope(owner) is not None:
        raise KernelError("terminal_read_write_denied", "同步末端读取作用域不接受写入")


def require_terminal_read_scope(transactions: object, audit: object) -> None:
    """要求末端业务复核在同一原资源的活跃同步作用域内执行，并运行一次控制。

    Args:
        transactions: 原Workspace Transaction Store。
        audit: 原Audit。

    Raises:
        KernelError: `terminal_read_scope_invalid`，不在作用域内、两个对象不属于同一个作用域，
            或作用域已失效。
        BaseException: 内部控制抛出的异常，原样传出。
    """
    scope = _scope(transactions)
    if scope is None or _scope(audit) is not scope:
        raise KernelError("terminal_read_scope_invalid", "同步末端读取作用域缺失或不匹配")
    scope.check()


@contextmanager
def terminal_read_scope(
    transactions: object,
    audit: object,
    read_blob: Callable[[str], bytes],
    checkpoint: Callable[[], None],
) -> Iterator[None]:
    """进入同步末端读取作用域：待审批Git关联全集的末端复核在其中使用同一份内部控制。

    流程：
    1. 已在某个作用域内（禁止嵌套），或`transactions`与`audit`是同一个对象时拒绝；
    2. 创建作用域，记下线程与Task，放进`_CURRENT`；
    3. 进入时与正常退出时各运行一次`checkpoint`；
    4. 无论正常退出还是抛出异常，都把作用域标记为失效并恢复`_CURRENT`，之后两个对象恢复普通行为。

    作用域不持有或签发认证、审批、执行与迁移权，也不替代任何校验；作用域内禁止对两个对象做业务写入。

    Args:
        transactions: 原Workspace Transaction Store。
        audit: 原Audit（Trusted Action Store）。
        read_blob: 原Workspace Store的严格CAS读取函数。
        checkpoint: 本次操作的内部控制。

    Yields:
        `None`；作用域在`with`块内有效。

    Raises:
        KernelError: `terminal_read_scope_invalid`，嵌套进入或两个对象相同。
        BaseException: `checkpoint`抛出的异常，原样传出。
    """
    if _CURRENT.get() is not None or transactions is audit:
        raise KernelError("terminal_read_scope_invalid", "同步末端读取作用域不能重入")
    scope = _TerminalRead(
        (transactions, audit), read_blob, checkpoint, threading.get_ident(), _task()
    )
    token = _CURRENT.set(scope)
    try:
        checkpoint()
        yield
        checkpoint()
    finally:
        scope.active = False
        _CURRENT.reset(token)
