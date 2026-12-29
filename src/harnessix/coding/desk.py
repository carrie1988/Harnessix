"""进程内登记处：连接正在执行的任务与客户端。

审批、追加说明的通知与实时预览都只对正在执行的任务有意义，因此放在内存里，不写入数据库。进程重启后
任务会重新提出同一个审批，并从数据库读到说明；预览本来就不保存。
"""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from uuid import UUID

from harnessix.protocol.contracts import PublicApprovalDecision, PublicItemDelta

# 每个会话最多缓存的预览片段数。客户端来不及取走时丢弃最早的，并告诉客户端有缺口。
_MAX_DELTAS = 1000

# 把用户追加的说明写入一轮对话的记录，参数为编号与正文。
type Hear = Callable[[UUID, str], Awaitable[None]]


@dataclass(slots=True)
class _Request:
    """一个等待用户决定的审批。

    Attributes:
        fingerprint: 审批内容的摘要，用户的决定必须针对同样的内容。
        decision: 用户的决定。
        recorded: 决定已经写入记录。
    """

    fingerprint: str
    decision: asyncio.Future[PublicApprovalDecision]
    recorded: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(slots=True)
class _Feed:
    """一个会话还没有取走的预览片段。

    Attributes:
        deltas: 片段，先进先出。
        gap: 是否丢弃过片段。
    """

    deltas: deque[PublicItemDelta] = field(default_factory=deque)
    gap: bool = False


class Desk:
    """登记等待中的审批、正在执行的对话与实时预览。

    Attributes:
        closing: 本机宿主正在关闭。没有完成的任务会在下次启动时继续，不能记为已取消。
    """

    def __init__(self) -> None:
        """创建空的登记处。"""
        self.closing = False
        self._requests: dict[UUID, _Request] = {}
        self._hearing: dict[UUID, Hear] = {}
        self._feeds: dict[UUID, _Feed] = {}
        self._listeners: dict[UUID, set[asyncio.Event]] = {}

    @contextmanager
    def listening(self, thread_id: UUID) -> Iterator[asyncio.Event]:
        """订阅一个会话的变化。

        Args:
            thread_id: 会话。

        Yields:
            有新内容时置位的事件。
        """
        event = asyncio.Event()
        listeners = self._listeners.setdefault(thread_id, set())
        listeners.add(event)
        try:
            yield event
        finally:
            listeners.discard(event)
            if not listeners:
                self._listeners.pop(thread_id, None)

    def wake(self, thread_id: UUID) -> None:
        """通知等待这个会话的客户端。

        Args:
            thread_id: 会话。
        """
        for event in self._listeners.get(thread_id, ()):
            event.set()

    @contextmanager
    def asking(
        self, approval_id: UUID, fingerprint: str
    ) -> Iterator[asyncio.Future[PublicApprovalDecision]]:
        """登记一个审批。应当在其中公布请求、等待决定并写入记录。

        Args:
            approval_id: 审批编号。
            fingerprint: 审批内容的摘要。

        Yields:
            用户的决定。
        """
        request = _Request(fingerprint, asyncio.get_running_loop().create_future())
        self._requests[approval_id] = request
        try:
            yield request.decision
        finally:
            del self._requests[approval_id]
            request.recorded.set()

    def waiting(self, approval_id: UUID) -> str | None:
        """查询一个审批是否在等待决定。

        Args:
            approval_id: 审批编号。

        Returns:
            审批内容的摘要；没有在等待时为 None。
        """
        request = self._requests.get(approval_id)
        return request.fingerprint if request and not request.decision.done() else None

    async def decide(self, approval_id: UUID, decision: PublicApprovalDecision) -> None:
        """交付用户的决定，写入记录后返回。

        Args:
            approval_id: 正在等待决定的审批，见 `waiting`。
            decision: 决定。
        """
        request = self._requests[approval_id]
        request.decision.set_result(decision)
        await request.recorded.wait()

    @contextmanager
    def hearing(self, turn_id: UUID, hear: Hear) -> Iterator[None]:
        """登记正在执行的一轮对话。

        Args:
            turn_id: 一轮对话。
            hear: 收到说明时调用。

        Yields:
            没有值，在其中执行这一轮。
        """
        self._hearing[turn_id] = hear
        try:
            yield
        finally:
            del self._hearing[turn_id]

    async def tell(self, turn_id: UUID, note_id: UUID, text: str) -> None:
        """用户追加了说明，立即写入记录，不必等模型读到。没有在执行时不处理，执行时会从数据库读到。

        Args:
            turn_id: 一轮对话。
            note_id: 说明的编号。
            text: 正文。
        """
        if hear := self._hearing.get(turn_id):
            await hear(note_id, text)

    def show(self, delta: PublicItemDelta) -> None:
        """缓存一个预览片段。

        Args:
            delta: 片段。
        """
        feed = self._feeds.setdefault(delta.thread_id, _Feed())
        if len(feed.deltas) >= _MAX_DELTAS:
            feed.deltas.popleft()
            feed.gap = True
        feed.deltas.append(delta)
        self.wake(delta.thread_id)

    def take(self, thread_id: UUID, limit: int) -> tuple[list[PublicItemDelta], bool, bool]:
        """取走一个会话的预览片段。

        Args:
            thread_id: 会话。
            limit: 最多取走的片段数。

        Returns:
            片段、是否还有剩余、上次取走之后是否丢弃过片段。
        """
        feed = self._feeds.pop(thread_id, _Feed())
        taken = [feed.deltas.popleft() for _ in range(min(limit, len(feed.deltas)))]
        if feed.deltas:
            self._feeds[thread_id] = _Feed(feed.deltas)
        return taken, bool(feed.deltas), feed.gap
