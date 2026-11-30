"""两个Provider适配器共用的尝试与I/O规则。

包括：尝试结束事件与零用量、退避与Retry-After、凭据读取与校验、带期限与取消的I/O等待、流式响应的
静默期限，以及哪些已交出的事件允许请求断开后作废重来。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from uuid import UUID

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure
from harnessix.domain.usage import ModelAttemptFinished, ModelUsageObserved, UsageObservation
from harnessix.models._bounded_http import TRANSFER_ACTIVITY
from harnessix.models.config import ModelHTTPConfig
from harnessix.models.contracts import (
    ProviderEvent,
    ReasoningDelta,
    ResponseFailed,
    ResponseStarted,
    TextDelta,
    TextStarted,
    ToolArgumentsProgress,
)

# API Key的长度上限：8192 个字符；Key只允许可打印ASCII，字符数即字节数。
MAX_PROVIDER_API_KEY_BYTES = 8 * 1024
# 采纳服务端Retry-After的上限，单位秒；更大的值按 60 秒等待，退避等待仍受请求总期限约束。
MAX_RETRY_AFTER_SECONDS = 60.0


def unbilled_usage(attempt_id: UUID) -> ModelUsageObserved:
    """服务端明确拒绝或连接未建立的尝试没有消耗模型，记为完整的零用量。

    适配器只在尚未拿到响应流、且异常表明请求没有被模型处理（HTTP状态不小于 400，或TCP/TLS连接
    没有建立）时调用，让尝试账本把这次尝试记为确定的零费用，而不是用量未知。

    Args:
        attempt_id: 这次尝试的ID，与它的`ModelAttemptStarted`相同。

    Returns:
        输入与输出都为 0、完整度为`complete`的用量观测事件。
    """

    return ModelUsageObserved(
        attempt_id=attempt_id,
        usage=UsageObservation(completeness="complete", input_tokens=0, output_tokens=0),
    )


def retry_after_seconds(error: Exception) -> float:
    """读取错误响应的Retry-After秒数并限制上限；缺失或不是数字时返回0。

    只认秒数形式；HTTP日期形式解析失败，按 0 处理。负数按 0，大于`MAX_RETRY_AFTER_SECONDS`的按上限。

    Args:
        error: 尝试抛出的异常；带`response.headers`的SDK错误才可能有Retry-After。

    Returns:
        要等待的秒数，0 到`MAX_RETRY_AFTER_SECONDS`。
    """

    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    try:
        seconds: float = float(headers.get("retry-after")) if headers is not None else 0.0
    except (TypeError, ValueError):
        return 0.0
    return min(max(0.0, seconds), MAX_RETRY_AFTER_SECONDS)


def retry_delay_seconds(base: float, attempt: int, retry_after: float) -> float:
    """指数退避与服务端要求的等待时间取较大值。

    公式：等待 = max(`base` × 2^`attempt`, `retry_after`)。

    Args:
        base: 退避基数，单位秒（`ModelHTTPConfig.retry_delay_seconds`）。
        attempt: 刚失败的尝试的序号，从 0 起；第一次重试前为 0。
        retry_after: 服务端要求的等待秒数（`retry_after_seconds`的结果），没有时为 0。

    Returns:
        下一次尝试之前要等待的秒数。
    """

    return max(base * float(2**attempt), retry_after)


def finish_attempt(attempt_id: UUID, failure: ResponseFailed | None = None) -> ModelAttemptFinished:
    """尝试结束事件：没有失败时为completed，否则为failed并带`provider_<失败分类>`错误。

    Args:
        attempt_id: 这次尝试的ID。
        failure: 这次尝试的失败分类；None表示尝试成功。

    Returns:
        尝试结束事件；失败时错误码为`provider_<failure.code>`，消息固定为“Provider 返回结构化失败”，
        是否可重试取自`failure.retryable`。
    """
    return ModelAttemptFinished(
        attempt_id=attempt_id,
        outcome="failed" if failure else "completed",
        error=AgentFailure(
            code="provider_" + failure.code,
            message="Provider 返回结构化失败",
            retryable=failure.retryable,
        )
        if failure
        else None,
    )


async def wait_for_io[T](operation: Awaitable[T], cancel: CancelToken, deadline: float) -> T:
    """在总期限内可取消地等待一次I/O。

    Args:
        operation: 要等待的I/O（SDK调用或退避用的`asyncio.sleep`）。
        cancel: Turn的取消令牌；取消时中止等待。
        deadline: 总期限，事件循环时间（`loop.time()`）；已过期时立即超时。

    Returns:
        `operation`的结果。

    Raises:
        TimeoutError: 到达期限。
        TurnCancelled: 被取消。
    """
    # 每次 anext 可来自不同 Task，不能让 timeout 上下文跨越 yield。
    async with asyncio.timeout(max(0, deadline - asyncio.get_running_loop().time())):
        return await cancel.run(operation)


class StreamSilence:
    """一次流式尝试允许的静默（ADR 0166）。

    工具调用开始之前，连续io_timeout_seconds收不到任何字节按读取超时处理，与HTTP客户端读取期限
    原有的语义相同（可重试的传输失败），从请求交给传输层发送时开始计时。工具调用开始之后服务端
    仍在生成：有的服务只边生成边发送字符串参数，数组、对象等参数写完才整段发出（实测vLLM的Qwen
    工具解析器），期间连接上没有字节；此后静默只受本次请求的总期限约束。字节到达由传输层回调，
    这里不解析内容。
    """

    def __init__(
        self,
        idle_seconds: float,
        deadline: float,
        timeout: Callable[[], Exception],
        tool_call_started: Callable[[], bool],
    ) -> None:
        """为一次流式尝试建立静默计时；必须在事件循环里构造。

        Args:
            idle_seconds: 工具调用开始之前允许的最长静默，单位秒（`io_timeout_seconds`）。
            deadline: 本次请求的总期限（事件循环时间）。
            timeout: 静默超限时要抛出的异常（适配器HTTP库的读取超时）。
            tool_call_started: 流状态是否已开始工具调用。
        """
        self._loop = asyncio.get_running_loop()
        self._idle = idle_seconds
        self._deadline = deadline
        self._timeout = timeout
        self._tool_call_started = tool_call_started
        # 最近一次传输活动的事件循环时间；None表示请求还没有交给传输层。请求交给传输层之前没有读取
        # 期限（与HTTP客户端相同），只受总期限约束。
        self._activity: float | None = None
        # 当前正在进行的等待所用的超时范围；收到字节时把它的到期时间往后推。不在等待时为None。
        self._scope: asyncio.Timeout | None = None

    def received(self) -> None:
        """记录一次传输活动并推迟当前等待的到期时间。

        传输层在把请求交给下层发送时、以及响应每收到一批字节（含SSE注释与心跳）时，经
        `TRANSFER_ACTIVITY`调用这个方法。
        """
        self._activity = self._loop.time()
        self._reschedule()

    def limit(self) -> float:
        """当前允许等到的时刻：请求交出前或工具调用开始后只受总期限约束，否则为最近活动加静默期限。

        Returns:
            事件循环时间；请求交出前或工具调用开始后为总期限，否则为
            min(总期限, 最近活动 + `idle_seconds`)。
        """
        if self._activity is None or self._tool_call_started():
            return self._deadline
        return min(self._deadline, self._activity + self._idle)

    async def wait[T](self, operation: Awaitable[T], cancel: CancelToken) -> T:
        """与wait_for_io相同的取消与总期限；静默超限时抛出适配器的读取超时。

        流程：
        1. 按`limit()`建立超时范围并记在`_scope`上，期间每次`received`都会把到期时间往后推；
        2. 在子Task里登记传输活动回调后执行`operation`（`_attributed`）；
        3. 超时范围到期时，若是静默超过`idle_seconds`（`_silent_too_long`），改抛`timeout()`给出的
           读取超时；否则是总期限到达，原样抛出`TimeoutError`。

        Args:
            operation: 要等待的I/O：发起请求，或取下一个分片。
            cancel: Turn的取消令牌。

        Returns:
            `operation`的结果。

        Raises:
            TimeoutError: 总期限到达。
            Exception: 静默超限时`timeout()`返回的异常（`httpx.ReadTimeout`或
                `httpx2.ReadTimeout`）。
            TurnCancelled: 被取消。
        """
        scope = asyncio.timeout(max(0.0, self.limit() - self._loop.time()))
        try:
            async with scope:
                self._scope = scope
                try:
                    return await cancel.run(self._attributed(operation))
                finally:
                    self._scope = None
        except TimeoutError:
            if scope.expired() and self._silent_too_long():
                raise self._timeout() from None
            raise

    async def chunks[T](
        self, stream: AsyncIterator[T], cancel: CancelToken
    ) -> AsyncGenerator[T, None]:
        """逐个取流式响应的分片；每次等待都受静默与总期限约束。

        Args:
            stream: SDK的异步分片流。
            cancel: Turn的取消令牌。

        Yields:
            按到达顺序的分片；流正常结束时停止。

        Raises:
            TimeoutError: 总期限到达。
            Exception: 静默超限时的读取超时，见`wait`。
            TurnCancelled: 被取消。
        """
        while True:
            try:
                chunk = await self.wait(anext(stream), cancel)
            except StopAsyncIteration:
                return
            yield chunk

    async def _attributed[T](self, operation: Awaitable[T]) -> T:
        """在执行这次I/O的子Task里登记传输活动回调，再等待`operation`。

        `cancel.run`把这个协程包成单独的Task执行，上下文变量的设置只对这次I/O可见，不影响其他请求。

        Args:
            operation: 要等待的I/O。

        Returns:
            `operation`的结果。
        """
        # 在执行这次IO的子Task里登记回调：请求交给传输层发送时开始计时，之后每批字节都算活动。
        TRANSFER_ACTIVITY.set(self.received)
        return await operation

    def _silent_too_long(self) -> bool:
        """判断超时是否由静默超过`idle_seconds`引起。

        Returns:
            请求已交出、工具调用尚未开始、且距最近活动已不少于`idle_seconds`时为真；否则为假
            （超时来自总期限）。
        """
        # 只有真正静默超过读取期限才改报读取超时；总期限到达仍按原来的期限超时处理。
        activity = self._activity
        return (
            activity is not None
            and not self._tool_call_started()
            and self._loop.time() >= activity + self._idle
        )

    def _reschedule(self) -> None:
        """把正在进行的等待的到期时间改为最新的`limit()`；没有等待或已到期时什么也不做。"""
        scope = self._scope
        if scope is not None and not scope.expired():
            scope.reschedule(self.limit())


def validate_key(key: str, *, headers_env: str) -> str:
    """校验API Key是不超长的可打印ASCII，并拒绝设置了自定义Header环境变量的环境。

    SDK构造客户端时会把`headers_env`指定的环境变量（每行一个`名称: 值`）并入默认Header；设置了它
    时拒绝构造Provider，避免为别的端点准备的认证Header被发到当前端点。

    Args:
        key: API Key明文；只允许ASCII 33 到 126 的字符，长度 1 到`MAX_PROVIDER_API_KEY_BYTES`。
        headers_env: SDK读取自定义Header的环境变量名（`OPENAI_CUSTOM_HEADERS`或
            `ANTHROPIC_CUSTOM_HEADERS`）。

    Returns:
        原样的`key`。

    Raises:
        ValueError: Key缺失或格式无效，或headers_env指定的环境变量非空。
    """
    if (
        not key
        or len(key) > MAX_PROVIDER_API_KEY_BYTES
        or any(ord(char) < 33 or ord(char) > 126 for char in key)
    ):
        raise ValueError("Provider API Key未配置或格式无效")
    if os.environ.get(headers_env):
        raise ValueError("请移除 Provider 自定义环境 Header，避免跨端点认证污染")
    return key


def read_key(config: ModelHTTPConfig, *, headers_env: str) -> str:
    """从配置指定的环境变量读取API Key并校验（规则见`validate_key`）。

    Args:
        config: Provider配置；读取`config.api_key_env`指定的环境变量，未设置时按空串处理。
        headers_env: 见`validate_key`。

    Returns:
        校验通过的API Key。

    Raises:
        ValueError: 环境变量未设置或Key格式无效，或`headers_env`指定的环境变量非空。
    """
    return validate_key(os.environ.get(config.api_key_env, ""), headers_env=headers_env)


# 断开前只出现过这些事件时，丢弃重来是安全的（ADR 0144）：
# - 响应开始、思考增量与工具参数进度只作界面的临时显示，不建Item、不进模型历史；
#   用量快照由尝试账本记账（ADR 0144第3版）。
# - 正文开始与正文增量：正文Item到TextCompleted才写入内容，运行时把未完成的正文标为失败、
#   界面撤下这段正文，新尝试从头生成（ADR 0144第5版）。
# 两个适配器都只在完整回复后才交出正文终值、工具调用与终态。
_DISCARDABLE_EVENTS = (
    ModelUsageObserved,
    ResponseStarted,
    ReasoningDelta,
    ToolArgumentsProgress,
    TextStarted,
    TextDelta,
)


def persistent_output(event: ProviderEvent) -> bool:
    """这个事件会留下不能作废的结果（完整正文、工具调用、终态）；出现过之后请求断开不再重试。

    Args:
        event: 适配器即将交出的Provider事件。

    Returns:
        事件不在`_DISCARDABLE_EVENTS`里时为真。
    """

    return not isinstance(event, _DISCARDABLE_EVENTS)
