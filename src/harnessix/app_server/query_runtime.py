"""只读查询的原输入、原DTO与错误公开边界，以及无持久副作用的事件长轮询。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from harnessix.agent.runtime import AgentRuntime
from harnessix.app_server.command_runtime import AgentServiceError, service_error
from harnessix.domain.errors import KernelError
from harnessix.protocol.contracts import (
    EventsNextParams,
    EventsNextResult,
    EventsReplayParams,
    EventsReplayResult,
    ProtocolModel,
)
from harnessix.protocol.projection import project_replay
from harnessix.session.append_signal import AppendSignal
from harnessix.session.ports import SessionStore
from harnessix.thread.models import Thread, TurnStatus

# Turn停在这些状态时在等客户端作决定；这时的Session追加要立即唤醒长轮询。
_AWAITING_CLIENT = frozenset({TurnStatus.WAITING_APPROVAL, TurnStatus.WAITING_INPUT})
# 没有信号时events/next重读存储的间隔。
_REREAD_SECONDS = 0.05


class UnexpectedQueryError(AgentServiceError):
    """查询宿主意外失败的固定公开错误；Server仍使用既有JSON-RPC内部错误分类。"""

    def __init__(self) -> None:
        """创建固定的`internal_error`错误；说明文字固定，不含原始异常内容。"""
        super().__init__("internal_error", "服务端内部错误；原始异常未公开")


async def execute_query[Params: ProtocolModel, Result: ProtocolModel](
    runtime: AgentRuntime,
    params: Params,
    operation: Callable[[], Awaitable[Result]],
    *,
    after_result: Callable[[Result], None] | None = None,
) -> Result:
    """执行一条只读查询：参数先过公开数据保护，结果通过保护之后才返回。

    Args:
        runtime: 提供公开数据保护的Agent Runtime。
        params: 已通过合同校验的参数。
        operation: 真正执行查询的协程。
        after_result: 结果确定可以公开之后调用的回调；在这之前不得调度任何后台工作。

    Returns:
        查询结果。

    Raises:
        AgentServiceError: 参数或结果未通过公开数据保护、查询失败；意外异常以固定的
            `UnexpectedQueryError`（`internal_error`）报告，不带原始异常内容。
    """
    try:
        await runtime.validate_public_input(
            params.model_dump(mode="json", by_alias=True, warnings="error")
        )
    except KernelError as error:
        raise service_error(error) from None
    except Exception:
        raise AgentServiceError("invalid_params", "协议参数无效") from None
    try:
        result = await operation()
        await runtime.validate_public_output(
            result.model_dump(mode="json", by_alias=True, warnings="error")
        )
        if after_result is not None:
            after_result(result)
        return result
    except (KernelError, AgentServiceError) as error:
        failure = error if isinstance(error, AgentServiceError) else service_error(error)
        try:
            await runtime.validate_public_output(
                {
                    "code": failure.code,
                    "message": failure.message,
                    "retryable": failure.retryable,
                }
            )
        except KernelError as protection_error:
            failure = service_error(protection_error)
        raise failure from None
    except Exception:
        raise UnexpectedQueryError() from None


async def replay_snapshot(store: SessionStore, params: EventsReplayParams) -> EventsReplayResult:
    """构造一页持久Replay候选；只供本包内部复用，候选必须经`execute_query`的出站保护后才能公开。

    流程：读取`after_cursor`之后的全部认证事件，取前`limit`个作为本页，
    扫描位置取本页最后一个事件的序号（本页为空时等于`after_cursor`），再投影成公开页面。

    Args:
        store: Session。
        params: Replay参数。

    Returns:
        公开Replay页面；`has_more`表示本页之后还有事件。

    Raises:
        KernelError: Session读取与认证的错误码。
        TypeError: 某个Item事件的内容没有公开对应物。
    """
    events = await store.events(params.thread_id, after=params.after_cursor)
    page = events[: params.limit]
    scanned = page[-1].sequence if page else params.after_cursor
    return project_replay(
        params.thread_id,
        page,
        scanned_through=scanned,
        has_more=len(events) > len(page),
    )


class ThreadSignals(dict[UUID, asyncio.Event]):
    """每个Thread一个唤醒信号，置位后长轮询立即重读；只有等待过的Thread才有信号。

    文本增量每次都唤醒。Session追加只在Turn停下来等客户端（审批、提问）或已经结束时唤醒：
    这时晚到的每一毫秒都是Turn的等待时间；其余追加仍由定时重读成批取走，不为每次提交多一轮往返。
    """

    def __init__(self, appends: AppendSignal) -> None:
        """创建空的信号表，并订阅Session的追加通知。

        Args:
            appends: Session的追加通知；`close`时取消订阅。
        """
        super().__init__()
        self._unsubscribe = appends.subscribe(self._appended)

    def wake(self, thread_id: UUID) -> None:
        """置位某个Thread的信号，让正在等它的长轮询立即重读；没有人等过的Thread不作处理。

        Args:
            thread_id: 有新内容的Thread。
        """
        event = self.get(thread_id)
        if event is not None:
            event.set()

    def _appended(self, thread: Thread) -> None:
        """Session追加回调：Thread没有活动Turn（例如Turn刚结束）或活动Turn在等客户端（审批、
        提问）时唤醒。

        Args:
            thread: 追加提交后的Thread。
        """
        active = next(
            (turn for turn in thread.turns if turn.turn_id == thread.active_turn_id), None
        )
        if active is None or active.status in _AWAITING_CLIENT:
            self.wake(thread.thread_id)

    def close(self) -> None:
        """停止接收追加通知并放行全部等待者，由它们按关闭状态收尾。"""
        self._unsubscribe()
        for event in self.values():
            event.set()


async def poll_events(
    params: EventsNextParams,
    *,
    signal: asyncio.Event,
    snapshot: Callable[[], Awaitable[EventsNextResult | None]],
    replay: Callable[[], Awaitable[EventsReplayResult]],
    closed: Callable[[], bool],
) -> EventsNextResult:
    """长轮询：反复取快照，直到有内容、到时或服务关闭。

    信号置位即重读，另外每50毫秒定时重读一次。结果的公开数据保护由外层的查询边界统一执行。

    Args:
        params: 查询参数；`wait_ms`决定最长等待时间。
        signal: 该Thread的唤醒信号。
        snapshot: 取一次快照；有可返回的事件或增量时给出结果，否则`None`。
        replay: 只读持久事件的快照，用于到时后的最后一次检查。
        closed: 服务是否正在关闭；关闭时不再等待。

    Returns:
        有内容的一页；到时或关闭时仍没有内容则是`timed_out=True`的空页。
    """
    loop = asyncio.get_running_loop()
    # 等待截止时刻，单位是事件循环时钟的秒；`wait_ms`为0时只取一次快照。
    deadline = loop.time() + params.wait_ms / 1000
    while True:
        ready = await snapshot()
        if ready is not None:
            return ready
        remaining = deadline - loop.time()
        if remaining <= 0 or closed():
            break
        signal.clear()
        # clear与wait之间重新读取，避免Delta或追加恰在注册窗口到达而沉睡。
        # 审批、提问和终态随追加通知唤醒（ADR 0168）；其余不产生Delta的事件仍靠50ms重读取走。
        ready = await snapshot()
        if ready is not None:
            return ready
        try:
            async with asyncio.timeout(min(_REREAD_SECONDS, remaining)):
                await signal.wait()
        except TimeoutError:
            pass
    # 等待结束后最后再取一次快照；仍没有内容时只读持久事件，确认没有前进才报告超时。
    ready = await snapshot()
    if ready is not None:
        return ready
    final = await replay()
    if final.scanned_through > params.after_cursor or final.has_more:
        return EventsNextResult(replay=final)
    return EventsNextResult(replay=final, timed_out=True)
