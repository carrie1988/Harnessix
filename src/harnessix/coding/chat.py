"""模型调用的共同部分：实时预览、重试，以及修复工具参数。

各家服务的实现见 `compatible_chat` 与 `claude_chat`。它们的 SDK 加载很慢，只加载用到的一个。
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

import httpx2
from agentweft.adapters.http import transport_error
from agentweft.contracts import AgentWeftError, ErrorCode, Phase
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.chat_models import BaseChatModel, agenerate_from_stream
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult

from harnessix.coding.arguments import repaired_object, unquoted_containers
from harnessix.coding.previews import Preview, current_preview

# 退避时间的上限，秒。
_MAX_DELAY_S = 60.0
# 连接中断或服务没有回应。
_NETWORK = (httpx2.TransportError, TimeoutError, ConnectionError)
# 其中属于超时的错误。
_TIMEOUTS = (httpx2.TimeoutException, TimeoutError)
# 服务给出的错误类型中，重试也不会成功的。
_PERMANENT = frozenset(
    {
        *("insufficient_quota", "quota_exceeded", "billing_error"),
        *("content_policy_violation", "content_filter"),
    }
)
# 稍后可能恢复的错误类型。
_TEMPORARY = frozenset({"overloaded_error", "api_error", "timeout_error"})
# 值得重试的状态码；5xx 都值得重试。
_RETRYABLE = frozenset({408, 409, 429})
# 表示达到输出上限的停止原因，两种接口的名称不同。
_LIMIT_REACHED = frozenset({"length", "max_tokens"})


@dataclass(frozen=True, slots=True)
class ServiceErrors:
    """一家 SDK 的异常类型。

    Attributes:
        connection: 连接中断。
        timeout: 超时。
        reported: 模型服务报告的错误。
        explained: 回复中途报告的错误是否说明了类型；没有说明时按临时故障处理。
    """

    connection: type[Exception]
    timeout: type[Exception]
    reported: type[Exception]
    explained: bool


class LiveChat(BaseChatModel):
    """逐段接收回复，同时推送预览；失败时重试。

    Attributes:
        errors: 所用 SDK 的异常类型。
        attempts: 一次调用最多尝试几次。
        retry_delay_s: 首次重试前的等待时间，之后逐次加倍。
        attempt_timeout_s: 一次尝试的时长上限。
        repair_arguments: 是否修复格式有误的工具参数。
        unquote_arguments: 是否还原写成字符串的数组与对象。
    """

    errors: ClassVar[ServiceErrors]
    attempts: int = 1
    retry_delay_s: float = 0.5
    attempt_timeout_s: float = 600
    repair_arguments: bool = False
    unquote_arguments: bool = False

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        """执行一次模型调用，见类说明。

        Args:
            messages: 对话内容。
            stop: 停止词，由上游传入。
            run_manager: LangChain 的回调，据此识别压缩上下文的调用。
            kwargs: 传给模型服务的其他参数。

        Returns:
            完整的回复。
        """
        preview = current_preview.get()
        summarizing = run_manager and run_manager.metadata.get("lc_source") == "summarization"
        if preview and summarizing:
            preview.compacting()
            preview = None
        for attempt in range(1, self.attempts + 1):
            pieces = self._astream(messages, stop, run_manager, **kwargs)
            try:
                async with asyncio.timeout(self.attempt_timeout_s):
                    result = await agenerate_from_stream(_watched(pieces, preview))
                return self._corrected(result, kwargs.get("tools") or ())
            except Exception as error:
                failure = _failure_kind(error, self.errors)
                if failure is None:
                    raise
                if attempt == self.attempts:
                    raise _final(error, failure, self.errors) from error
                if preview:
                    preview.retrying(failure)
                await asyncio.sleep(_delay_s(error, self.retry_delay_s * 2 ** (attempt - 1)))
        raise AssertionError("不会到达")

    def _corrected(self, result: ChatResult, tools: Any) -> ChatResult:
        """按设置修复回复中的工具参数。

        Args:
            result: 模型的回复。
            tools: 提供给模型的工具，OpenAI 格式。

        Returns:
            修复后的回复。
        """
        generation = result.generations[0]
        message = generation.message
        if not isinstance(message, AIMessage):
            return result
        # OpenAI 的停止原因此时还在 `generation_info` 中，之后才由 LangChain 合并到消息。
        if was_cut_off({**message.response_metadata, **(generation.generation_info or {})}):
            # LangChain 会把写到一半的参数补成有效的调用，照做会写入半个文件。全部去掉，再由
            # `Continuing` 说明原因，要求拆成更小的调用。
            message.tool_calls, message.invalid_tool_calls = [], []
        if self.repair_arguments and message.invalid_tool_calls:
            _repair_calls(message)
        if self.unquote_arguments and message.tool_calls:
            functions = [item["function"] for item in tools if "function" in item]
            schemas = {item["name"]: item.get("parameters", {}) for item in functions}
            for call in message.tool_calls:
                call["args"] = unquoted_containers(call["args"], schemas.get(call["name"], {}))
        return result


def was_cut_off(details: Mapping[str, Any]) -> bool:
    """判断回复是否因为达到输出上限而中断。

    Args:
        details: 随回复给出的信息，其中有停止原因。

    Returns:
        没有写完为 True。
    """
    return bool({details.get("finish_reason"), details.get("stop_reason")} & _LIMIT_REACHED)


def _repair_calls(message: AIMessage) -> None:
    """把参数格式有误但可以修复的工具调用改为有效的调用。

    Args:
        message: 模型的回复，直接修改。
    """
    remaining = []
    for call in message.invalid_tool_calls:
        arguments = repaired_object(call["args"] or "")
        if arguments is None:
            remaining.append(call)
        else:
            name, identity = call["name"] or "", call["id"]
            message.tool_calls.append(
                {"name": name, "args": arguments, "id": identity, "type": "tool_call"}
            )
    message.invalid_tool_calls = remaining


async def _watched(
    pieces: AsyncIterator[ChatGenerationChunk], preview: Preview | None
) -> AsyncIterator[ChatGenerationChunk]:
    """在接收回复的同时推送预览。

    Args:
        pieces: 回复的片段。
        preview: 预览；None 表示不推送。

    Yields:
        原样的片段。
    """
    async for piece in pieces:
        message = piece.message
        if preview and isinstance(message, AIMessageChunk):
            if thinking := _thinking_of(message):
                preview.reasoning(thinking)
            if text := message.text:
                preview.text(text)
            for call in message.tool_call_chunks:
                preview.arguments(call["name"], call["args"] or "")
        yield piece


def _thinking_of(message: AIMessageChunk) -> str:
    """取出片段中的思考文字。

    Args:
        message: 回复片段。

    Returns:
        思考文字；没有时为空。
    """
    if text := message.additional_kwargs.get("reasoning_content"):
        return str(text)
    blocks = message.content if isinstance(message.content, list) else []
    return "".join(str(block.get("thinking", "")) for block in blocks if isinstance(block, Mapping))


def _failure_kind(error: BaseException, known: ServiceErrors) -> str | None:
    """判断一次失败是否值得重试。

    Args:
        error: 异常。
        known: 所用 SDK 的异常类型。

    Returns:
        失败类别，见 `live_streams.FAILURE_KINDS`；不值得重试时为 None。
    """
    if any(isinstance(item, (known.connection, *_NETWORK)) for item in _causes(error)):
        return "network"
    if not isinstance(error, known.reported) or isinstance(error, ContextOverflowError):
        return None
    return _service_failure_kind(error, explained=known.explained)


def _service_failure_kind(error: BaseException, *, explained: bool) -> str | None:
    """判断模型服务报告的错误是否是临时的。

    Args:
        error: 异常。
        explained: 见 `ServiceErrors.explained`。

    Returns:
        失败类别；不值得重试时为 None。
    """
    status = _status_of(error)
    reasons = {getattr(error, "code", None), getattr(error, "type", None)}
    if reasons & _PERMANENT:
        return None
    if status == 429 or "rate_limit_error" in reasons:
        return "rate_limit"
    if status is None:
        # 回复中途报告的错误没有状态码。
        return "server" if not explained or reasons & _TEMPORARY else None
    return "server" if status in _RETRYABLE or status >= 500 else None


def _status_of(error: BaseException) -> int | None:
    """取出服务拒绝请求的状态码。

    Args:
        error: 异常。

    Returns:
        状态码；请求已经接受，错误在回复中途报告时为 None。
    """
    status = getattr(error, "status_code", None)
    return status if isinstance(status, int) and status >= 300 else None


def _final(error: Exception, failure: str, known: ServiceErrors) -> Exception:
    """得出重试用完之后要报告的错误，使框架能改用备用模型。

    Args:
        error: 最后一次的异常。
        failure: 失败类别。
        known: 所用 SDK 的异常类型。

    Returns:
        要抛出的异常。框架能按状态码识别的保持不变。
    """
    if failure == "network":
        # 各层都会再包装一次，框架只看得到最外两层，因此在这里转换。
        timed_out = any(isinstance(item, (known.timeout, *_TIMEOUTS)) for item in _causes(error))
        return transport_error(error, timed_out=timed_out)
    if _status_of(error) is not None:
        return error
    throttled = failure == "rate_limit"
    code = ErrorCode.UPSTREAM_THROTTLED if throttled else ErrorCode.UPSTREAM_UNAVAILABLE
    return AgentWeftError(code, "模型服务在回复中途报告错误", phase=Phase.UPSTREAM)


def _causes(error: BaseException | None) -> Iterator[BaseException]:
    """列出异常与引起它的各层异常。

    Args:
        error: 异常。

    Yields:
        异常，由外到内。
    """
    while error:
        yield error
        error = error.__cause__


def _delay_s(error: BaseException, default_s: float) -> float:
    """得出重试前的等待时间。

    Args:
        error: 异常；服务可能在其中说明了等待时间。
        default_s: 服务没有说明时的等待时间。

    Returns:
        秒数，加上少量随机值以免多个请求同时重试。
    """
    headers = getattr(getattr(error, "response", None), "headers", {})
    given = str(headers.get("retry-after", ""))
    wait_s = float(given) if given.isdecimal() else default_s
    return min(wait_s, _MAX_DELAY_S) * random.uniform(1.0, 1.2)
