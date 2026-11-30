"""同一只读事务中的认证Thread与完整事件；元数据不授予执行权。

供需要完整且可核对的历史的调用方使用：在一个只读连接的一个读事务里取得认证通过的投影与
全部事件，并确认投影等于事件的重放结果。读取全程受调用方的取消令牌、绝对
期限和宿主检查点约束；SQL执行期间由SQLite进度回调观察同一组停止信号。

本模块不写库、不修复、不补签，也不承诺与其他库之间的原子性。
"""

from __future__ import annotations

import asyncio
import math
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID

from harnessix.domain.cancellation import CancelToken, parent_cancel_checkpointer
from harnessix.domain.errors import KernelError
from harnessix.session.event_body_refs import EventBodyRef
from harnessix.session.sqlite_publication import authenticated_events
from harnessix.session.store_publication import SessionPublicationBinding, unproven
from harnessix.thread.models import AgentEvent, Thread
from harnessix.thread.reducer import replay

if TYPE_CHECKING:
    from harnessix.session.sqlite import SQLiteSessionStore


@dataclass(frozen=True, slots=True)
class AuthenticatedThreadHistory:
    """同一读版本里认证通过的Thread投影、全部事件与各事件原字节的摘要；只是读出的事实，不含密钥，
    也不带签发或执行能力。

    由`read_authenticated_thread_history`创建，不可变。

    Attributes:
        thread: 认证通过、且等于全部事件重放结果的投影。
        events: 该Thread的全部认证事件，按序号升序。
        body_refs: 与`events`一一对应的原字节摘要。只传两个参数构造（测试夹具）时为空元组；
            空元组不得被当作原字节来源。
    """

    thread: Thread
    events: tuple[AgentEvent, ...]
    # 见类文档`Attributes`；旧的两参数构造仍可用于只关心语义的测试夹具。
    body_refs: tuple[EventBodyRef, ...] = ()


class _OwnerCheckpointFailure(Exception):
    """包装宿主检查点回调抛出的`OSError`或`sqlite3.Error`，
    使它穿过存储层的错误映射（`storage_errors`）
    时不被改写成存储错误码；`read_authenticated_thread_history`在最外层取出原异常重新抛出。
    真正的回滚或关闭失败仍由存储层先分类。

    Attributes:
        original: 宿主回调抛出的原异常。
    """

    def __init__(self, original: OSError | sqlite3.Error) -> None:
        """保存宿主回调抛出的原异常。

        Args:
            original: 宿主回调抛出的`OSError`或`sqlite3.Error`。
        """
        self.original = original
        super().__init__()


class _HistoryReadControl:
    """一次认证历史读取的停止控制：把调用方的取消令牌、绝对期限与父Task取消贯穿到SQL执行与逐事件验证
    中。

    `checkpoint`只在调用方的事件循环上调用，可以运行宿主回调；
    `interrupt`作为SQLite进度回调在驱动工作线程里调用，只检查停止信号、不运行宿主回调、
    不访问事件循环。首次中断原因记在`_interrupted`里，SQL被中断后由`rethrow_interruption`重新抛出。
    """

    def __init__(
        self,
        store: SQLiteSessionStore,
        publication: SessionPublicationBinding,
        cancel: CancelToken,
        deadline: float,
        checkpoint: Callable[[], None] | None,
    ) -> None:
        """记下本次读取的Store、Binding与全部停止条件。

        Args:
            store: 发起读取的Store；每次检查点都确认它的Binding没有被更换。
            publication: 读取开始时Store的Binding。
            cancel: 调用方的取消令牌。
            deadline: 绝对期限，单位是`time.monotonic()`的秒。
            checkpoint: 宿主的额外检查函数；`None`表示没有。
        """
        self._store = store
        self._publication = publication
        self._cancel = cancel
        self._deadline = deadline
        self._owner_check = checkpoint
        self._parent_aborted = Event()
        self._interrupted: BaseException | None = None
        self._parent_check = parent_cancel_checkpointer(self._signals)

    def _signals(self) -> None:
        """检查停止信号；可在SQLite工作线程里调用，不执行宿主回调，也不访问事件循环。

        检查顺序：已记下的首次中断原因、父Task取消标志、取消令牌、绝对期限。

        Raises:
            BaseException: 已记下的首次中断原因（原样重新抛出）。
            asyncio.CancelledError: 父Task已被取消。
            TurnCancelled: 取消令牌已置位。
            KernelError: `publication_history_timeout`——已到绝对期限。
        """
        if self._interrupted is not None:
            raise self._interrupted
        if self._parent_aborted.is_set():
            raise asyncio.CancelledError
        self._cancel.checkpoint()
        if monotonic() >= self._deadline:
            raise KernelError("publication_history_timeout", "Session历史认证超时")

    def checkpoint(self) -> None:
        """事件循环一侧的检查点：观察停止信号、运行宿主回调，再确认Binding未被更换且密钥仍可用。

        Raises:
            TurnCancelled: 取消令牌已置位。
            asyncio.CancelledError: 父Task被取消。
            KernelError: `publication_history_timeout`、`publication_history_unproven`（Store的
                Binding已更换）、`publication_key_unavailable`。
            _OwnerCheckpointFailure: 宿主回调抛出`OSError`或`sqlite3.Error`，原异常包在其中，
                免得被存储层的错误映射改写。
        """
        self._parent_check()
        if self._owner_check is not None:
            try:
                self._owner_check()
            except (OSError, sqlite3.Error) as error:
                # 原存储包装器只应分类驱动/文件系统失败，不能改写宿主检查点的原异常。
                raise _OwnerCheckpointFailure(error) from None
        # 原回调正常返回也可能已取消或更换Binding，交付前不可使用旧快照。
        self._parent_check()
        if self._store._publication is not self._publication:
            raise unproven()
        self._publication._ensure_open()

    def interrupt(self) -> int:
        """作为SQLite进度回调（每执行1000条虚拟机指令调用一次）检查停止信号；
        SQLite回调不能抛Python异常，所以只返回是否中断。

        首次检查到停止条件时记下它的异常，上层在存储层的错误映射之前重新抛出这个原因。

        Returns:
            应中断正在执行的SQL时返回1，否则返回0。
        """
        try:
            self._signals()
        except BaseException as error:
            if self._interrupted is None:
                self._interrupted = error
            return 1
        return 0

    def stop_for_parent_cancel(self) -> None:
        """父Task取消后置位停止信号，让SQLite工作线程在下一次进度回调时中断正在执行的SQL。"""
        self._parent_aborted.set()

    def rethrow_interruption(self) -> None:
        """进度回调曾中断过SQL时，重新抛出它当时记下的首个原因，取代驱动报出的中断错误。"""
        if self._interrupted is not None:
            raise self._interrupted


async def read_authenticated_thread_history(
    store: SQLiteSessionStore,
    thread_id: UUID,
    *,
    cancel: CancelToken,
    deadline: float,
    checkpoint: Callable[[], None] | None,
) -> AuthenticatedThreadHistory:
    """在单个只读连接的同一读版本里完整认证并语义重放一个Thread的历史；不写库、不修复、不补签，
    也不承诺与其他库之间的原子性。

    流程：
    1. 核对参数类型（`deadline`必须是有限的`float`）；
       Store没有Binding时以`publication_history_unproven`拒绝；
    2. 建立停止控制，先做一次检查点；
    3. 在读事务里读取并核对（见`_read_in_transaction`）；
    4. 宿主回调抛出的`OSError`、`sqlite3.Error`在这里取出原异常原样抛出。

    Args:
        store: 已绑定`SessionPublicationBinding`的Store。
        thread_id: 要读取的Thread。
        cancel: 当前操作的取消令牌。
        deadline: 绝对期限，单位是`time.monotonic()`的秒。
        checkpoint: 宿主的额外检查点，只在调用方的事件循环上运行；它抛出的异常原样传播。

    Returns:
        同一读版本下的投影、全部事件与各事件原字节的定位；投影已确认等于事件的重放结果。

    Raises:
        KernelError: `invalid_history_request`（参数类型不合规）、`thread_not_found`、
            `publication_history_unproven`（Store未启用认证、任一认证不成立、或投影与重放不一致）、
            `publication_history_timeout`、`publication_history_limit`。
        TurnCancelled: `cancel`已置位。
        asyncio.CancelledError: 父Task被取消。
    """
    if (
        type(thread_id) is not UUID
        or not isinstance(cancel, CancelToken)
        or type(deadline) is not float
        or not math.isfinite(deadline)
        or (checkpoint is not None and not callable(checkpoint))
    ):
        raise KernelError("invalid_history_request", "历史读取参数无效")
    publication = store._publication
    if publication is None:
        raise unproven()
    control = _HistoryReadControl(store, publication, cancel, deadline, checkpoint)
    try:
        control.checkpoint()
        return await _read_in_transaction(store, thread_id, publication, control)
    except _OwnerCheckpointFailure as error:
        raise error.original from None


async def _read_in_transaction(
    store: SQLiteSessionStore,
    thread_id: UUID,
    publication: SessionPublicationBinding,
    control: _HistoryReadControl,
) -> AuthenticatedThreadHistory:
    """在一个只读连接的一个读事务里取得认证投影与全部事件，并确认投影等于事件的重放结果。

    流程：
    1. 打开只读连接（不做连接级认证核对），装上进度回调，使SQL执行期间也能被停止信号中断；
    2. 检查点后`BEGIN`读事务，读取并认证投影；Thread不存在时抛`thread_not_found`；
    3. 认证并读取全部事件，同时收集每条事件原字节的摘要；
    4. 重放事件，结果必须等于投影，否则抛`publication_history_unproven`；
    5. 组装候选结果；连接关闭（读事务随之结束）之后再做一次检查点才交付。
    SQL被进度回调中断时，抛出的是进度回调记下的首个原因，而不是驱动的中断错误；
    父Task被取消时先置位停止信号再让连接回滚与关闭。每一步之间都调用一次检查点。

    Args:
        store: 已绑定Binding的Store。
        thread_id: 要读取的Thread。
        publication: 读取开始时Store的Binding。
        control: 本次读取的停止控制。

    Returns:
        认证通过的投影、全部事件与原字节摘要。

    Raises:
        KernelError: `thread_not_found`、`publication_history_unproven`、
            `publication_history_timeout`、`publication_history_limit`，以及存储错误码。
        TurnCancelled: 取消令牌已置位。
        asyncio.CancelledError: 父Task被取消。
        _OwnerCheckpointFailure: 宿主回调抛出`OSError`或`sqlite3.Error`。
    """
    async with store._connection(authenticate=False, read_only=True) as database:
        await database.set_progress_handler(control.interrupt, 1000)
        try:
            control.checkpoint()
            await database.execute("BEGIN")
            thread = await store._snapshot(database, thread_id)
            control.checkpoint()
            if thread is None:
                raise KernelError("thread_not_found", "Thread不存在")
            body_refs: list[EventBodyRef] = []
            events = await authenticated_events(
                database,
                publication,
                thread_id,
                0,
                history_checkpoint=control.checkpoint,
                _body_refs=body_refs,
            )
            control.checkpoint()
            if thread != replay(events):
                raise unproven()
            candidate = AuthenticatedThreadHistory(thread, tuple(events), tuple(body_refs))
            control.checkpoint()
        except sqlite3.Error:
            control.rethrow_interruption()
            raise
        except asyncio.CancelledError:
            # 先停止原工作线程，再借用原连接回滚/关闭的取消结算。
            control.stop_for_parent_cancel()
            raise
    control.checkpoint()
    return candidate
