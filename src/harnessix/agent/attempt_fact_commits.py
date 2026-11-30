"""calling_model内模型尝试事实的提交时机（ADR 0168 D3）：成功尝试的终态事实与响应终态合并提交。

职责：决定模型尝试事实（尝试开始、用量、尝试结束）与响应终态（UsageRecorded）各在哪次提交里落盘。
“尝试开始”始终单独、最先提交；成功尝试的完整用量与“尝试完成”先留在内存，与响应终态同一事务提交。
在此之前，若收到其他Provider事件（正文、思考、下一次尝试、失败等）或处理以任何方式结束，先按原顺序
把留存的事实提交。每个事实的公开输出检查仍在收到时单独进行，与原来逐个提交时的调用相同。
非职责：不校验Provider事件顺序、不做预算判断、不发起模型请求、不决定事实的内容。
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field

from harnessix.domain.errors import KernelError
from harnessix.domain.usage import ModelAttemptFinished, ModelAttemptStarted, ModelUsageObserved
from harnessix.models.contracts import (
    ProviderEvent,
    ResponseCompleted,
    ToolCallCompleted,
    ToolCallRejected,
)
from harnessix.thread.models import EventPayload, Thread, UsageRecorded

# 模型尝试事实：Provider流里的“尝试开始”、“用量观察”与“尝试结束”三种事件，本模块决定它们的提交时机。
AttemptFact = ModelAttemptStarted | ModelUsageObserved | ModelAttemptFinished


def holds(event: ProviderEvent) -> bool:
    """判断一个事件是否要先留存、等响应终态一起提交。

    成功尝试的完整用量与“尝试完成”：后面紧跟的就是本次响应的终态，可以与它一起提交。

    Args:
        event: 刚收到的Provider事件。

    Returns:
        `completeness`为`complete`的`ModelUsageObserved`，或`outcome`为`completed`的
        `ModelAttemptFinished`时为True；其余事件为False。
    """
    if isinstance(event, ModelUsageObserved):
        return event.usage.completeness == "complete"
    return isinstance(event, ModelAttemptFinished) and event.outcome == "completed"


def _passes_held_facts(event: ProviderEvent) -> bool:
    """判断一个事件在处理时是否可以跨过留存的事实，不必先把它们提交。

    处理时不提交任何事实、可以跨过留存事实的事件：工具调用提案只在内存中收集，响应终态与它们合并。

    Args:
        event: 即将处理的Provider事件。

    Returns:
        事件本身也要留存（`holds`为真），或是`ToolCallCompleted`、`ToolCallRejected`、
        `ResponseCompleted`时为True；其余事件（正文、思考、下一次尝试开始、失败等）为False。
    """
    return holds(event) or isinstance(
        event, ToolCallCompleted | ToolCallRejected | ResponseCompleted
    )


@dataclass
class AttemptFactCommits:
    """一个模型步骤内的模型尝试事实提交。

    protect：一个事实的公开输出检查（与原来单独提交时的调用相同）；append：已检查的事实在Thread锁内
    CAS追加；durable：事实落盘之后的处理（尝试状态、用量遥测、故障注入点），按事实顺序逐个调用。

    `ModelSampler`每次采样创建一个实例，只在那一次采样的Task里使用，不跨步骤复用。

    失败语义：合并提交的批次被Reducer以`invalid_event`拒绝时，按原来逐个提交的方式重做，使持久结果
    与错误和逐个提交时相同；单个尝试事实被拒绝时抛出`KernelError("invalid_provider_output")`。
    """

    # 一个或一批事实的公开输出检查；拒绝时抛出`KernelError`，Turn被取消时抛出`TurnCancelled`。
    protect: Callable[[Sequence[EventPayload]], Awaitable[None]]
    # 在Thread锁内以CAS追加一批已检查的事实，返回追加后的Thread投影。
    append: Callable[[Sequence[EventPayload]], Awaitable[Thread]]
    # 事实落盘之后的处理，参数是该事实与已包含它的Thread投影。
    durable: Callable[[AttemptFact, Thread], None]
    # 已检查、尚未提交的成功尝试终态事实，按收到顺序排列；提交后清空。
    held: list[AttemptFact] = field(default_factory=list)

    async def flushing(
        self, events: AsyncGenerator[ProviderEvent, None]
    ) -> AsyncGenerator[ProviderEvent, None]:
        """Provider事件原样传下去。事件流结束或被关闭时（正常结束、异常或取消离开），先提交留存的
        事实，再关闭Provider的流；提交失败的错误优先抛出，因为按原顺序它本来发生在先。

        Args:
            events: Provider的事件流；本生成器结束时负责关闭它。

        Yields:
            `events`里的每个事件，顺序与内容不变。

        Raises:
            KernelError: 结束时提交留存事实失败；它取代离开时正在传播的异常。
        """
        async with aclosing(events) as source:
            try:
                async for event in source:
                    yield event
            finally:
                await self.flush()

    async def before(self, event: ProviderEvent) -> None:
        """处理下一个Provider事件之前：它不能跨过留存的事实时，先把它们提交。

        Args:
            event: 即将处理的Provider事件。

        Raises:
            KernelError: 提交留存事实失败。
        """
        if self.held and not _passes_held_facts(event):
            await self.flush()

    async def record(self, fact: AttemptFact) -> None:
        """检查并提交一个模型尝试事实；成功尝试的终态事实先留存，等响应终态一起提交。

        流程：
        1. 对该事实做公开输出检查（收到时立即检查，与逐个提交时相同）；
        2. 需要留存的事实放入`held`后返回；
        3. 其余事实先提交已留存的事实，再单独提交本事实，并调用`durable`。

        Args:
            fact: 刚收到的模型尝试事实。

        Raises:
            KernelError: 公开输出检查拒绝；或提交失败，其中本事实被Reducer拒绝时错误码是
                `invalid_provider_output`。
            TurnCancelled: 检查期间Turn被取消。
        """
        await self.protect([fact])
        if holds(fact):
            self.held.append(fact)
            return
        await self.flush()
        self.durable(fact, await self._append_fact(fact))

    async def commit_with_terminal(self, terminal: UsageRecorded) -> Thread:
        """响应终态与留存的事实同一事务提交；终态本身的错误由调用方按原规则映射。

        流程：
        1. 对终态做公开输出检查；
        2. 没有留存事实时单独提交终态；
        3. 否则把留存事实与终态作为一个批次提交，成功后按顺序对每个留存事实调用`durable`；
        4. 批次被Reducer以`invalid_event`拒绝时，逐个重新提交留存事实，再单独提交终态，
           错误与逐个提交时相同。

        Args:
            terminal: 本次响应的用量终态事实。

        Returns:
            提交终态之后的Thread投影。

        Raises:
            KernelError: 公开输出检查拒绝，或提交失败；终态本身被拒绝时原样抛出`invalid_event`等
                错误码，由调用方映射。
            TurnCancelled: 检查期间Turn被取消。
        """
        await self.protect([terminal])
        held, self.held = self.held, []
        if not held:
            return await self.append([terminal])
        try:
            snapshot = await self.append([*held, terminal])
        except KernelError as error:
            if error.code != "invalid_event":
                raise
            # 合并批次被Reducer拒绝：按原来的逐个提交重做，得到原来的持久结果与错误。
            await self._append_each(held)
            return await self.append([terminal])
        for fact in held:
            self.durable(fact, snapshot)
        return snapshot

    async def flush(self) -> None:
        """按原顺序把留存的事实作为一个批次提交。

        没有留存事实时什么都不做。批次被Reducer以`invalid_event`拒绝时改为逐个提交，使持久结果与
        错误和逐个提交时相同。

        Raises:
            KernelError: 提交失败；某个事实被Reducer拒绝时错误码是`invalid_provider_output`。
        """
        held, self.held = self.held, []
        if not held:
            return
        try:
            snapshot = await self.append(held)
        except KernelError as error:
            if error.code != "invalid_event":
                raise
            await self._append_each(held)
            return
        for fact in held:
            self.durable(fact, snapshot)

    async def _append_each(self, facts: Sequence[AttemptFact]) -> None:
        """按顺序逐个提交事实，每个提交成功后调用`durable`。

        Args:
            facts: 要提交的事实，已经过公开输出检查。

        Raises:
            KernelError: 某个事实提交失败；它之前的事实已落盘，之后的事实不再提交。
        """
        for fact in facts:
            self.durable(fact, await self._append_fact(fact))

    async def _append_fact(self, fact: AttemptFact) -> Thread:
        """单独提交一个事实，把Reducer拒绝转成Provider输出错误。

        Args:
            fact: 要提交的事实，已经过公开输出检查。

        Returns:
            追加后的Thread投影。

        Raises:
            KernelError: Reducer拒绝（`invalid_event`）时改抛`invalid_provider_output`；其余提交错误
                原样抛出。
        """
        try:
            return await self.append([fact])
        except KernelError as error:
            if error.code == "invalid_event":
                raise KernelError("invalid_provider_output", "模型尝试事实不符合契约") from None
            raise
