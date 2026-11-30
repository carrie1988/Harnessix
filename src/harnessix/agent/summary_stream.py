"""摘要流的读取：向摘要Provider发出压缩摘要请求，按契约读完流，落账摘要尝试事实并校验正文。

`SummaryReader`承担`CompactionCoordinator`原先内联的这部分流程：请求的公开检查与界面宣布；请求意图
（`ModelAttemptStarted`）先落账，Provider才能发起付费请求；用量与尝试终态逐条落账；正文只允许一个文本块
且不超过候选窗口的预留；响应终态与已落账的尝试一致。正文超过预留时照常读完流，用量落账后在响应终态处
以`context_compaction_summary_overflow`拒绝，与被输出上限截断的摘要同样处理（ADR 0182第2版）。

本模块不负责：规划压缩、构造摘要请求、校验候选历史与激活窗口（`CompactionCoordinator`），也不在意图
落账之后关闭压缩记录（由`CompactionCoordinator._run_compaction`统一关闭）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from uuid import UUID

from harnessix.agent.compaction_closing import close_compaction
from harnessix.agent.compaction_summary_request import summary_tool_call_error
from harnessix.agent.generation_progress import announce_compaction
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.model_history_runtime import (
    SUMMARY_EMPTY,
    SUMMARY_OVERFLOW,
    SUMMARY_TRUNCATED,
)
from harnessix.agent.model_text import protect_request
from harnessix.agent.telemetry import AccountedUsage
from harnessix.context.compaction_ledger_contracts import (
    CompactionAttemptFinished,
    CompactionAttemptStarted,
    CompactionUsageObserved,
)
from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.domain.usage import (
    ModelAttempt,
    ModelAttemptFinished,
    ModelAttemptStarted,
    ModelUsageObserved,
)
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ReasoningDelta,
    ResponseCompleted,
    ResponseFailed,
    ResponseStarted,
    TextCompleted,
    TextDelta,
    TextStarted,
    ToolArgumentsProgress,
    ToolCallCompleted,
    ToolCallRejected,
)
from harnessix.thread.models import AgentFailure, EventPayload, Usage
from harnessix.thread.reducer import get_turn


def _reported_attempt_usage(attempt: ModelAttempt | None) -> Usage | None:
    """返回摘要尝试报回的完整用量；没有尝试，或输入、输出用量有一项未报回时返回None。

    用于和`ResponseCompleted.usage`逐项比较：两者都为None也算一致。

    Args:
        attempt: 压缩记录里的摘要尝试；None表示记录还没有尝试。

    Returns:
        输入、输出都已报回时返回对应的`Usage`（Provider报告的 Token 数）；否则返回None。
    """
    if (
        attempt is not None
        and attempt.usage.input_tokens is not None
        and attempt.usage.output_tokens is not None
    ):
        return Usage(
            input_tokens=attempt.usage.input_tokens,
            output_tokens=attempt.usage.output_tokens,
        )
    return None


# 一次摘要请求最多接受的Provider事件数（10000 个，请求意图算第 1 个）；超过时以
# `provider_event_limit`结束，防止失控的流无限占用内存与提交次数。
_MAX_SUMMARY_EVENT_COUNT = 10000


@dataclass(slots=True, kw_only=True)
class _SummaryStreamState:
    """一次摘要请求消费Provider流期间的可变状态，以及只读写这些状态的正文校验。

    生命周期：`SummaryReader.read_summary_text`为每次摘要请求新建一个实例，流结束后调用方只读取
    `text`。所有权与并发：实例只属于那一次摘要请求，不跨Task共享。
    """

    # 本次摘要请求；提交事实时取其中的Thread与Turn身份，工具调用的错误按它的形态选择。
    request: ModelRequest
    # 本次压缩的身份；摘要尝试事实都挂在这条压缩记录上。
    compaction_id: UUID
    # 摘要正文的字节上限，即候选窗口为它预留的空间。
    reserve_utf8_bytes: int
    # 已经上报遥测的Turn用量；收到用量事实时前进。
    accounted: AccountedUsage
    # `ResponseStarted`给出的响应ID；收到之前为None。
    response_id: str | None = None
    # 唯一文本块的ID；收到`TextStarted`之前为None。
    content_id: str | None = None
    # 已累计的摘要正文；流结束后调用方只读取它。正文超过预留后清空，不再累计。
    text: str = ""
    # 唯一文本块是否已由`TextCompleted`结束。
    is_text_finished: bool = False
    # 正文的UTF-8字节数是否已超过`reserve_utf8_bytes`。为True之后不再保存正文，`text`清空；流照常
    # 读完，让这次尝试的用量与终态落账，再由`_complete_summary_response`以`SUMMARY_OVERFLOW`拒绝。
    is_over_reserve: bool = False
    # `ResponseCompleted`是否已通过核对；为True之后流里不得再有事件。
    is_completed: bool = False
    # 已经收到的事件数，请求意图算第 1 个。
    event_count: int = 1

    def start_response(self, event: ResponseStarted) -> None:
        """记下摘要响应的响应ID。

        Args:
            event: Provider的响应开始事件。

        Raises:
            KernelError: `invalid_provider_output`，摘要响应已经开始过。
        """
        if self.response_id is not None:
            raise KernelError("invalid_provider_output", "摘要响应重复开始")
        self.response_id = event.response_id

    def accept_text(self, event: TextStarted | TextDelta | TextCompleted) -> None:
        """接受摘要的一个正文事件：只允许一个文本块，正文累计字节超过`reserve_utf8_bytes`时记下超出。

        `TextDelta`的增量追加到正文；`TextCompleted`的终值必须与已收到的增量一致（没有增量时直接
        采用终值），之后文本块结束。正文超过预留之后不再保存，也不再比对终值（见`is_over_reserve`）。

        Args:
            event: 正文事件：`TextStarted`开始唯一的文本块，`TextDelta`追加增量，`TextCompleted`
                给出终值并结束文本块。

        Raises:
            KernelError: `invalid_provider_output`，出现第二个文本块、文本块未开始或已结束、正文
                不是合法的UTF-8、终值与增量不一致。
        """
        if isinstance(event, TextStarted):
            if self.content_id is not None:
                raise KernelError("invalid_provider_output", "摘要只能包含一个文本块")
            self.content_id = event.content_id
            return
        if self.content_id != event.content_id or self.is_text_finished:
            raise KernelError("invalid_provider_output", "摘要文本块未开始或已结束")
        if isinstance(event, TextDelta):
            self._append_delta(event)
        else:
            self._finish_text(event)

    def _append_delta(self, event: TextDelta) -> None:
        """把一个正文增量追加到摘要正文；追加后超过`reserve_utf8_bytes`时记下超出并丢弃正文。

        Args:
            event: 属于当前文本块的增量事件。

        Raises:
            KernelError: `invalid_provider_output`，增量不是合法的UTF-8。
        """
        try:
            event.delta.encode()
        except UnicodeEncodeError:
            raise KernelError("invalid_provider_output", "摘要包含无效UTF-8文本") from None
        if self.is_over_reserve:
            # 已经超出预留：这段摘要不会被采用，增量只校验编码，不再保存。
            return
        self.text += event.delta
        if len(self.text.encode()) > self.reserve_utf8_bytes:
            self._discard_over_reserve_text()

    def _finish_text(self, event: TextCompleted) -> None:
        """以`TextCompleted`结束文本块：终值必须与已收到的增量一致，没有增量时直接采用终值。

        增量已经超过预留时正文已丢弃，终值无从比对，只结束文本块；终值本身超过预留时记下超出并
        丢弃正文。

        Args:
            event: 属于当前文本块的完成事件。

        Raises:
            KernelError: `invalid_provider_output`，终值与增量不一致或不是合法的UTF-8。
        """
        if self.is_over_reserve:
            self.is_text_finished = True
            return
        if self.text and self.text != event.text:
            raise KernelError("invalid_provider_output", "摘要文本终值与增量不一致")
        if not self.text:
            self.text = event.text
        try:
            encoded = self.text.encode()
        except UnicodeEncodeError:
            raise KernelError("invalid_provider_output", "摘要包含无效UTF-8文本") from None
        if len(encoded) > self.reserve_utf8_bytes:
            self._discard_over_reserve_text()
        self.is_text_finished = True

    def _discard_over_reserve_text(self) -> None:
        """记下正文已超过`reserve_utf8_bytes`，并丢弃已保存的正文。

        摘要写得比预留长，与被输出上限截断一样是模型写多了（ADR 0182第2版）：这里不中断流，
        调用方继续读到响应终态，让这次尝试的用量与终态照常落账；拒绝由`_complete_summary_response`
        在终态处给出。丢弃正文使之后保存的内容不随模型继续输出而增长。
        """
        self.is_over_reserve = True
        self.text = ""


async def _start_summary_attempt(
    services: KernelServices,
    request: ModelRequest,
    compaction_id: UUID,
    stream: AsyncIterator[ProviderEvent],
    token: CancelToken,
) -> None:
    """读取摘要流的第一个事件，它必须是请求意图（`ModelAttemptStarted`），并把它落账。

    意图落账之后经过`runtime.after_compaction_attempt_started`故障注入点，调用方才继续读取。
    以下四种情况都关闭压缩记录、标记“可能有未记账的请求”，并抛出
    `provider_summary_accounting_required`：流在第一个事件之前结束；读取第一个事件时出现
    `TurnCancelled`以外的异常；第一个事件不是请求意图；请求意图不符合账本契约。

    Args:
        services: 内核共用依赖。
        request: 本次摘要请求，提供Thread与Turn身份。
        compaction_id: 本次压缩的身份。
        stream: 摘要Provider的事件流，本函数只读取其中第一个事件。
        token: 当前Turn的取消令牌；读取第一个事件时随它中止。

    Raises:
        KernelError: `provider_summary_accounting_required`。
        TurnCancelled: 读取第一个事件时Turn被取消；此时不关闭记录，由调用方统一结算。
    """
    # 第 1 步：读取第一个事件；读不到或读取出错时，Provider是否已发出请求无法确认。
    try:
        first = await token.run(anext(stream))
    except StopAsyncIteration:
        failure = await _close_unaccounted_summary(
            services, request, compaction_id, "摘要Provider未先提交请求意图"
        )
        raise KernelError(failure.code, failure.message) from None
    except TurnCancelled:
        raise
    except Exception:
        failure = await _close_unaccounted_summary(
            services, request, compaction_id, "摘要Provider在请求意图前异常"
        )
        raise KernelError(failure.code, failure.message) from None
    # 第 2 步：第一个事件必须是请求意图。
    if not isinstance(first, ModelAttemptStarted):
        failure = await _close_unaccounted_summary(
            services, request, compaction_id, "摘要Provider首事件不是请求意图"
        )
        raise KernelError(failure.code, failure.message)
    # 第 3 步：意图落账；落账成功之后Provider才可能发起付费请求。
    try:
        await services.commit(
            request.thread_id,
            request.turn_id,
            [CompactionAttemptStarted(compaction_id=compaction_id, event=first)],
        )
    except KernelError as error:
        failure = await _close_unaccounted_summary(
            services, request, compaction_id, "摘要Provider请求意图不符合账本契约"
        )
        raise KernelError(failure.code, failure.message) from error
    services.fault("runtime.after_compaction_attempt_started")


async def _close_unaccounted_summary(
    services: KernelServices, request: ModelRequest, compaction_id: UUID, message: str
) -> AgentFailure:
    """以`provider_summary_accounting_required`关闭压缩记录，并标记“可能有未记账的请求”。

    标记落账之后，本Turn不再发起付费请求（见`close_compaction`）。

    Args:
        services: 内核共用依赖。
        request: 本次摘要请求，提供Thread与Turn身份。
        compaction_id: 要关闭的压缩记录。
        message: 写入失败记录的说明，指出意图落账之前哪一步出了问题。

    Returns:
        写入记录的失败，调用方据此抛出`KernelError`。
    """
    failure = AgentFailure(code="provider_summary_accounting_required", message=message)
    await close_compaction(
        services,
        request.thread_id,
        request.turn_id,
        compaction_id,
        outcome="failed",
        failure=failure,
        unaccounted_request_possible=True,
    )
    return failure


async def _record_summary_attempt_fact(
    services: KernelServices,
    summary: _SummaryStreamState,
    event: ModelUsageObserved | ModelAttemptFinished,
) -> None:
    """把摘要尝试的一条用量或终态事实落账，并经过对应的故障注入点。

    用量事实的响应ID必须与`ResponseStarted`的响应ID一致（任一方还没有响应ID时不比较）；
    用量落账后上报用量遥测。

    Args:
        services: 内核共用依赖。
        summary: 本次摘要请求的流状态；用量落账后更新其中已上报遥测的用量。
        event: Provider的用量事实或尝试终态。

    Raises:
        KernelError: `invalid_provider_output`，响应ID不一致，或事实不符合账本契约（Session以
            `invalid_event`拒绝）；其余提交失败原样抛出。
    """
    request = summary.request
    payload: EventPayload
    if isinstance(event, ModelUsageObserved):
        if (
            summary.response_id is not None
            and event.response_id is not None
            and event.response_id != summary.response_id
        ):
            raise KernelError("invalid_provider_output", "摘要用量响应身份不一致")
        payload = CompactionUsageObserved(compaction_id=summary.compaction_id, event=event)
    else:
        payload = CompactionAttemptFinished(compaction_id=summary.compaction_id, event=event)
    try:
        snapshot = await services.commit(request.thread_id, request.turn_id, [payload])
    except KernelError as error:
        if error.code == "invalid_event":
            raise KernelError("invalid_provider_output", "摘要尝试事实不符合账本契约") from None
        raise
    if isinstance(event, ModelUsageObserved):
        summary.accounted.record(get_turn(snapshot, request.turn_id))
        services.fault("runtime.after_compaction_usage_observed")
    else:
        services.fault("runtime.after_compaction_attempt_finished")


async def _complete_summary_response(
    services: KernelServices, summary: _SummaryStreamState, event: ResponseCompleted
) -> None:
    """核对摘要响应终态与已落账的尝试一致，并判定摘要正文可用。

    核对依次是：压缩记录的尝试已完成、响应ID与终态一致、终态用量等于尝试报回的用量；正文没有
    超过预留；终态原因不是输出上限截断；终态原因是`completed`；正文去掉空白后不为空；文本块已经
    结束。全部通过后把`summary.is_completed`置为True。

    Args:
        services: 内核共用依赖，用于读取最新的压缩记录。
        summary: 本次摘要请求的流状态。
        event: Provider的响应终态。

    Raises:
        KernelError: `invalid_provider_output`（尝试、响应ID或用量不一致，未正常结束，文本块
            未结束）；`context_compaction_summary_overflow`、`provider_summary_truncated`、
            `provider_summary_empty`（用量已对账、窗口未激活，主动压缩时调用方可以不压缩继续）。
    """
    request = summary.request
    thread = await services.store.get_thread(request.thread_id)
    turn = get_turn(thread, request.turn_id)
    record = next(
        record for record in turn.compactions if record.plan.compaction_id == summary.compaction_id
    )
    attempt = record.attempt
    attempt_usage = _reported_attempt_usage(attempt)
    if (
        attempt is None
        or attempt.status != "completed"
        or attempt.response_id != summary.response_id
        or event.usage != attempt_usage
    ):
        raise KernelError("invalid_provider_output", "摘要响应终态或用量不一致")
    # 以下三种用独立代码：用量已对账、窗口未激活；主动压缩时调用方可不压缩继续。超出预留与截断
    # 同时成立时报超出预留：正文超出在读流时就已确定，截断要到终态才知道。
    if summary.is_over_reserve:
        raise KernelError(SUMMARY_OVERFLOW, "摘要正文超过候选预留")
    if event.finish_reason == "max_output_tokens":
        raise KernelError(SUMMARY_TRUNCATED, "摘要输出达到Token上限，拒绝激活截断窗口")
    if event.finish_reason != "completed":
        raise KernelError("invalid_provider_output", "摘要响应未正常结束")
    if not summary.text.strip():
        raise KernelError(SUMMARY_EMPTY, "摘要没有正文")
    if not summary.is_text_finished:
        raise KernelError("invalid_provider_output", "摘要文本块未结束")
    summary.is_completed = True


class SummaryReader:
    """读取一次压缩的摘要流：落账摘要尝试事实，返回通过校验的摘要正文。

    生命周期：`CompactionCoordinator.__init__`创建一个实例，实例随Runtime存续。
    所有权：本类没有状态；一次摘要请求的流状态（`_SummaryStreamState`）只存在于那一次调用中。
    并发：同一Turn的压缩由驱动该Turn的单个Task顺序执行；提交经`KernelServices`在内部取Thread锁，
    调用方不得已持有该Thread的锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。

        Args:
            services: 内核共用依赖；使用其中的摘要Provider、Session、公开输出保护与遥测。
        """
        self._services = services

    async def read_summary_text(
        self,
        request: ModelRequest,
        compaction_id: UUID,
        reserve_utf8_bytes: int,
        token: CancelToken,
    ) -> str:
        """向摘要Provider发出请求并读完整个流，返回通过校验的摘要正文。

        流必须先给出请求意图（`ModelAttemptStarted`），内核把它落账后才继续读取，Provider
        因而只能在意图持久化之后发起HTTP请求；之后的用量与尝试终态逐条落账。正文只允许
        一个文本块，累计字节超过`reserve_utf8_bytes`时照常读完流，在响应终态处拒绝。

        步骤：
        1. 对请求做公开输出检查，并向界面宣布压缩开始（`announce_compaction`）。
        2. 读取并落账请求意图（`_start_summary_attempt`）。
        3. 逐个校验并处理其余事件（`_accept_summary_event`），直到流结束。
        4. 流在响应终态之前结束时报`provider_stream_incomplete`。

        失败语义：意图落账之前的失败由本方法关闭压缩记录（标记“可能有未记账的请求”）并抛出
        `provider_summary_accounting_required`；意图落账之后的失败只抛出异常，由
        `CompactionCoordinator._run_compaction`统一关闭记录。

        Args:
            request: 摘要请求。
            compaction_id: 本次压缩的身份。
            reserve_utf8_bytes: 摘要正文的字节上限，即候选窗口为它预留的空间。
            token: 取消令牌。

        Returns:
            摘要正文（不含宿主说明头与时点）。

        Raises:
            KernelError: Provider违约（`invalid_provider_output`、`provider_stream_incomplete`、
                `provider_event_limit`）或结构化失败（`provider_*`）。
                `context_compaction_summary_overflow`（正文超出预留）、`provider_summary_truncated`、
                `provider_summary_empty`、`provider_summary_tool_call`表示用量已对账、
                窗口未激活，主动压缩时调用方可以不压缩继续。
            TurnCancelled: 读取期间Turn被取消。
        """
        assert self._services.summary_provider is not None
        # 遥测的用量起点：本次请求开始前Turn已记账的用量，之后只上报增量。
        accounted = AccountedUsage(
            self._services.telemetry,
            get_turn(
                await self._services.store.get_thread(request.thread_id), request.turn_id
            ).usage,
        )

        # 步骤 1：公开检查与界面宣布；检查不通过时尚未写入任何尝试事实。
        await protect_request(request, self._services.public_output_protection, token)
        announce_compaction(request, self._services.emit_delta)
        # `aclosing`保证无论正常结束、出错还是取消，退出时都调用Provider流的`aclose`释放它。
        async with aclosing(self._services.summary_provider.stream(request, token)) as stream:
            # 步骤 2：请求意图落账。
            await _start_summary_attempt(self._services, request, compaction_id, stream, token)
            summary = _SummaryStreamState(
                request=request,
                compaction_id=compaction_id,
                reserve_utf8_bytes=reserve_utf8_bytes,
                accounted=accounted,
            )
            # 步骤 3：逐个读取事件；每次读取前检查取消，读取本身也随令牌中止。
            while True:
                token.checkpoint()
                try:
                    event = await token.run(anext(stream))
                except StopAsyncIteration:
                    break
                await self._accept_summary_event(summary, event)
            # 步骤 4：流已结束却没有通过核对的响应终态。
            if not summary.is_completed:
                raise KernelError("provider_stream_incomplete", "摘要Provider流缺少完整终态")
            return summary.text

    async def _accept_summary_event(
        self, summary: _SummaryStreamState, event: ProviderEvent
    ) -> None:
        """校验并处理摘要流里请求意图之后的一个事件。

        规则：响应终态之后不得再有事件；事件总数不超过`_MAX_SUMMARY_EVENT_COUNT`；摘要请求只允许
        一次尝试；用量与尝试终态逐条落账（`_record_summary_attempt_fact`）；`ResponseStarted`只能
        出现一次，其后才允许正文；思考增量与工具参数进度被忽略；正文只允许一个文本块
        （规则见`_SummaryStreamState.accept_text`）；工具调用一律拒绝；
        `ResponseCompleted`由`_complete_summary_response`核对。

        Args:
            summary: 本次摘要请求的流状态。
            event: 刚读到的Provider事件。

        Raises:
            KernelError: 违反以上任一条时的`invalid_provider_output`、`provider_event_limit`、
                `provider_<code>`（结构化失败）、`_complete_summary_response`给出的错误，或
                `summary_tool_call_error`给出的错误。
        """
        if summary.is_completed:
            raise KernelError("invalid_provider_output", "摘要Provider在终态后继续输出")
        summary.event_count += 1
        if summary.event_count > _MAX_SUMMARY_EVENT_COUNT:
            raise KernelError("provider_event_limit", "摘要事件数超过上限")
        if isinstance(event, ModelAttemptStarted):
            raise KernelError("invalid_provider_output", "摘要请求只允许单次尝试且不得自动重试")
        if isinstance(event, ModelUsageObserved | ModelAttemptFinished):
            await _record_summary_attempt_fact(self._services, summary, event)
            return
        if isinstance(event, ResponseFailed):
            raise KernelError(
                "provider_" + event.code,
                "摘要Provider返回结构化失败",
                retryable=event.retryable,
            )
        if isinstance(event, ResponseStarted):
            summary.start_response(event)
            return
        if summary.response_id is None:
            raise KernelError("invalid_provider_output", "摘要响应尚未开始")
        if isinstance(event, ReasoningDelta | ToolArgumentsProgress):
            return
        if isinstance(event, TextStarted | TextDelta | TextCompleted):
            summary.accept_text(event)
        elif isinstance(event, ToolCallCompleted | ToolCallRejected):
            raise summary_tool_call_error(summary.request, event)
        elif isinstance(event, ResponseCompleted):
            await _complete_summary_response(self._services, summary, event)
        else:
            raise KernelError("invalid_provider_output", "不支持的摘要Provider事件")
