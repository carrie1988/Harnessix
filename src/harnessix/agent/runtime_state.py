"""一个`AgentRuntime`实例的可变调度状态：打开标志、Thread锁表、正在执行的Turn表与增量订阅者。

`RuntimeState`是这些状态的唯一持有者。各生命周期协作者（Thread操作、Turn的接纳、执行、续跑、取消，
审批与提问的答复，启动与关闭）都持有同一个`RuntimeState`，经它的属性与方法读写；`KernelServices`的
三个回调（`thread_lock`、`active_token`、`emit_delta`）也绑定到它的方法。协作者之间因此不必读取
`AgentRuntime`或彼此的私有成员。

并发约定：同一Thread的状态命令在该Thread的`RuntimeThreadLock`内串行执行，锁不可重入；不同Thread
可以并行。本模块的全部成员只在创建Runtime的事件循环里读写。

本模块不负责：读写Session、取得Session的宿主身份（`RuntimeLifetime`）、驱动或终结Turn。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import UUID

from harnessix.agent.runtime_thread_lock import RuntimeThreadLock
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.thread.models import (
    ItemDelta,
)

# 一个正在本Runtime执行的Turn的登记：Turn所在的Thread ID、本次执行的取消令牌、执行它的asyncio Task。
type ActiveTurn = tuple[UUID, CancelToken, asyncio.Task[object]]


class RuntimeState:
    """一个`AgentRuntime`实例里各生命周期协作者共用的可变调度状态。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类是下列状态的唯一持有者，协作者不保存副本。
    并发：全部成员只在创建Runtime的事件循环里读写；每次读写之间没有`await`，不需要另加锁。

    Attributes:
        open: 公共方法是否可用（`ensure_open`）；`RuntimeLifetime.open`取得宿主身份后置为True，
            `RuntimeLifetime.close`一开始就置为False，关闭期间到达的新调用以`runtime_closed`拒绝。
        locks: Thread ID到该Thread的Runtime锁；首次使用时登记，此后在本Runtime存续期间不删除。
        active: 正在本Runtime执行的Turn：Turn ID到`ActiveTurn`。`TurnRunner.run_turn`、
            `TurnRetrier.retry_turn`与`TurnResumer`登记并在结束时移除；`TurnCanceller.cancel`经
            令牌通知执行方，`RuntimeLifetime`关闭时取消令牌并等待这些Task结束。
    """

    def __init__(self, on_delta: Callable[[ItemDelta], None] | None) -> None:
        """建立初始状态：未打开，没有锁、没有正在执行的Turn、没有订阅者。

        Args:
            on_delta: 宿主的live-only增量回调，在所有订阅者之前调用；None表示不回调。
        """
        # 宿主在构造`AgentRuntime`时给出的增量回调；没有给出时是不做任何事的函数。
        self._on_delta = on_delta or (lambda _: None)
        # `subscribe_deltas`登记的live-only增量订阅者；订阅者故障不影响Provider流。
        self._delta_listeners: set[Callable[[ItemDelta], None]] = set()
        self.open = False
        self.locks: dict[UUID, RuntimeThreadLock] = {}
        self.active: dict[UUID, ActiveTurn] = {}

    def ensure_open(self) -> None:
        """核对Runtime已经打开且尚未开始关闭；公共方法在做任何事之前调用。

        Raises:
            KernelError: `runtime_closed`，不在`async with AgentRuntime`之内，或已开始关闭。
        """
        if not self.open:
            raise KernelError("runtime_closed", "请在 async with AgentRuntime 中执行")

    def lock(self, thread_id: UUID) -> asyncio.Lock:
        """返回Thread的Runtime锁；首次使用时创建并登记，同一Thread总是返回同一把锁。

        锁不可重入，只能由取得它的Task释放（见`RuntimeThreadLock`）。

        Args:
            thread_id: 要串行化状态命令的Thread。

        Returns:
            该Thread的`RuntimeThreadLock`。
        """
        return self.locks.setdefault(thread_id, RuntimeThreadLock())

    def active_token(self, turn_id: UUID) -> CancelToken | None:
        """返回正在本Runtime执行的Turn的取消令牌；该Turn不在执行中时返回None。

        Args:
            turn_id: 要查询的Turn。

        Returns:
            Turn登记在`active`中时返回其取消令牌；否则为None（Turn停在等待边界、已经终结，
            或由其他Runtime执行）。
        """
        active = self.active.get(turn_id)
        return active[1] if active else None

    def require_thread_lock(self, thread_id: UUID) -> None:
        """仅核对本 Runtime 已登记锁的当前 Task 所有权，不创建锁。

        Args:
            thread_id: 要核对的Thread。

        Raises:
            KernelError: `runtime_thread_lock_unowned`，该Thread还没有登记锁，或当前Task没有
                持有这把锁。
        """
        lock = self.locks.get(thread_id)
        if type(lock) is not RuntimeThreadLock:
            raise KernelError("runtime_thread_lock_unowned", "当前 Task 未持有 Runtime Thread 锁")
        lock.require_current_owner()

    def subscribe_deltas(self, listener: Callable[[ItemDelta], None]) -> Callable[[], None]:
        """订阅live-only文本增量；持久恢复仍以ItemFinished和Replay为准。

        增量不持久化，订阅之前已经发出的增量不会补发。订阅者在发出增量的Task中同步调用，它抛出
        的`Exception`被忽略。本方法不要求Runtime已经打开。

        Args:
            listener: 见`AgentRuntime.subscribe_deltas`的同名参数。

        Returns:
            见`AgentRuntime.subscribe_deltas`。
        """

        self._delta_listeners.add(listener)

        def unsubscribe() -> None:
            """移除本次订阅的回调；回调已经移除时什么也不做。"""
            self._delta_listeners.discard(listener)

        return unsubscribe

    def emit_delta(self, delta: ItemDelta) -> None:
        """把一条live-only增量交给构造时的`on_delta`回调与全部订阅者；不持久化。

        先调用`on_delta`，它抛出的异常原样抛出；再按订阅快照逐个调用订阅者，订阅者抛出的
        `Exception`被忽略，不影响其他订阅者。

        Args:
            delta: 内核协作者发出的live-only增量：模型正文、思考预览、生成进度与压缩提示。
        """
        self._on_delta(delta)
        for listener in tuple(self._delta_listeners):
            try:
                listener(delta)
            except Exception:
                # live-only消费者故障不能破坏Provider流或持久Session。
                continue
