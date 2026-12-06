"""OpenAI-compatible Chat Completions的Provider实现。

把`ModelRequest`映射为流式请求（`_chat_mapping`），在有界传输（`_bounded_http`）上读取SSE，由
`_chat_stream`校验分片并还原正文、工具调用与用量；失败按服务的错误码与HTTP状态归一为`ResponseFailed`。
可重试的失败在尚未交出不可作废的输出时退避重试，全部尝试共用一个总期限。

不负责：按环境选择代理（`models.proxy`）、持久化事件（`agent.runtime`）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from types import TracebackType
from typing import Any, Self, cast
from uuid import UUID

import httpx
from openai import APIConnectionError, APIError, APIStatusError, AsyncOpenAI, AsyncStream
from openai.types.chat import ChatCompletionChunk
from openai.types.chat.completion_create_params import CompletionCreateParamsStreaming

from harnessix.agent.model_input_budget import INCREMENTAL_REQUEST_OVERHEAD_TOKEN_UPPER_BOUND
from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.ids import new_id
from harnessix.domain.usage import ModelAttemptFinished, ModelAttemptStarted
from harnessix.models._bounded_http import BoundedStream, BoundedTransport, InvalidWireData
from harnessix.models._chat_errors import diagnostic_failure
from harnessix.models._chat_input_anchor import CompletedChatInput
from harnessix.models._chat_mapping import build_request
from harnessix.models._chat_stream import ChatStream, ContentRefused, validate_frame
from harnessix.models._history import InvalidModelRequest, encode_json
from harnessix.models._provider_io import (
    StreamSilence,
    finish_attempt,
    persistent_output,
    read_key,
    retry_after_seconds,
    retry_delay_seconds,
    unbilled_usage,
    validate_key,
    wait_for_io,
)
from harnessix.models.config import OpenAIChatConfig
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ResponseCompleted,
    ResponseFailed,
)
from harnessix.thread.models import Item


def _failure(error: Exception) -> ResponseFailed:
    """把异常归一为Provider中立的失败分类；无法识别的异常按invalid_provider_output处理。

    顺序：请求映射失败 → 服务端拒绝生成 → 按SDK错误码归类（`_error_code_failure`）→ 按HTTP状态
    归类（`_status_failure`）→ 连接与超时 → 其他SDK错误 → 其他异常。

    Args:
        error: 一次流式尝试抛出的异常。

    Returns:
        对应的失败事件；可重试的只有`transport`（连接失败、超时、HTTP 408/409）、`rate_limit`与
        `provider_internal`。
    """
    if isinstance(error, InvalidModelRequest):
        return ResponseFailed(code="invalid_request")
    if isinstance(error, ContentRefused):
        return ResponseFailed(code="content_policy")
    if isinstance(error, APIError):
        by_code = _error_code_failure(error)
        if by_code is not None:
            return by_code
    if isinstance(error, APIStatusError):
        return _status_failure(error.status_code)
    if isinstance(error, APIConnectionError | httpx.TransportError | TimeoutError):
        return ResponseFailed(code="transport", retryable=True)
    if isinstance(error, APIError):
        return ResponseFailed(code="provider_internal", retryable=True)
    return ResponseFailed(code="invalid_provider_output")


def _error_code_failure(error: APIError) -> ResponseFailed | None:
    """按SDK错误的成因与错误码归类；无法据此归类时返回None，交给后续规则。

    Args:
        error: SDK错误。

    Returns:
        线上数据不符合协议时为`invalid_provider_output`；错误码表示配额、上下文超长或内容策略时为
        对应分类；其他情况为None。
    """
    if isinstance(error.__cause__, InvalidWireData):
        return ResponseFailed(code="invalid_provider_output")
    if error.code in ("insufficient_quota", "quota_exceeded"):
        return ResponseFailed(code="quota")
    if error.code == "context_length_exceeded":
        return ResponseFailed(code="context_overflow")
    if error.code in ("content_policy_violation", "content_filter"):
        return ResponseFailed(code="content_policy")
    return None


def _status_failure(status: int) -> ResponseFailed:
    """按HTTP状态码归类：401/403认证，429限流，5xx服务端内部错误，408/409传输，其余请求无效。

    Args:
        status: SDK错误携带的HTTP状态码。

    Returns:
        对应的失败事件；限流、5xx与408/409标为可重试。
    """
    if status in (401, 403):
        return ResponseFailed(code="authentication")
    if status == 429:
        return ResponseFailed(code="rate_limit", retryable=True)
    if status >= 500:
        return ResponseFailed(code="provider_internal", retryable=True)
    if status in (408, 409):
        return ResponseFailed(code="transport", retryable=True)
    return ResponseFailed(code="invalid_request")


def _silence(config: OpenAIChatConfig, deadline: float, state: ChatStream) -> StreamSilence:
    """静默超过读取期限按HTTP客户端的读取超时处理，可重试（ADR 0166）。

    Args:
        config: Provider配置；静默期限取`io_timeout_seconds`。
        deadline: 本次请求的总期限（事件循环时间）。
        state: 本次尝试的流状态；它的`tool_call_started`为真之后静默只受总期限约束。

    Returns:
        本次尝试的静默计时；超限时抛出`httpx.ReadTimeout`。
    """
    return StreamSilence(
        config.io_timeout_seconds,
        deadline,
        lambda: httpx.ReadTimeout("流式响应静默超过读取期限"),
        lambda: state.tool_call_started,
    )


def _is_unbilled(error: Exception) -> bool:
    """收到HTTP错误响应，或TCP/TLS连接未建立：请求没有被模型处理。

    调用方只在还没有拿到响应流时使用这个判断；拿到流之后的失败可能已经计费。

    Args:
        error: 一次尝试抛出的异常。

    Returns:
        HTTP状态不小于 400，或异常（SDK连接错误时看它的直接cause）是`httpx.ConnectError`或
        `httpx.ConnectTimeout`时为真。
    """

    if isinstance(error, APIStatusError):
        return error.status_code >= 400
    cause = error.__cause__ if isinstance(error, APIConnectionError) else error
    return isinstance(cause, httpx.ConnectError | httpx.ConnectTimeout)


def _failed_response(
    attempt_id: UUID, error: Exception
) -> tuple[ResponseFailed, ModelAttemptFinished]:
    """复用原错误分类及终态构造，只附加内部受控协议诊断。

    Args:
        attempt_id: 失败的尝试的ID。
        error: 这次尝试抛出的异常。

    Returns:
        (失败分类, 尝试结束事件)；尝试结束事件的消息按`diagnostic_failure`带上封闭的诊断原因。
    """
    failure = _failure(error)
    return failure, diagnostic_failure(error, finish_attempt(attempt_id, failure))


class OpenAIChatProvider:
    """拥有HTTP Client的Chat Completions Adapter；支持宿主注入短生命周期认证。

    由产品的Provider构造（`product_runtime.provider_bundle`）或测试创建，实现`ModelProvider`与
    `ModelInputTokenEstimator`。实例拥有自己的HTTP客户端，用完必须调用`aclose`（或用`async with`）；
    关闭之后`stream`直接以`invalid_request`结束。实例在内存里保存上一次成功请求的封装证明
    （`_completed_input`），只用于估算下一步的输入上界，不持久化。

    Attributes:
        config: 构造时深拷贝并重新校验过的配置。
    """

    def __init__(
        self,
        config: OpenAIChatConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        api_key: str | None = None,
    ) -> None:
        """校验配置与凭据，建立不读环境代理、不跟随重定向、只接受未压缩响应的HTTP客户端。

        Args:
            config: Provider配置；在这里深拷贝并重新校验。
            transport: 替换底层HTTP传输（测试，或产品按环境选定的代理）；None时按配置直连或经
                本机代理。
            api_key: 宿主注入的短期凭据；None时从config.api_key_env指定的环境变量读取。

        Raises:
            ValueError: API Key缺失或格式无效，或环境里设置了OPENAI_CUSTOM_HEADERS。
        """
        # 深拷贝并重新校验配置，调用方之后修改原对象不影响实例。
        self.config = OpenAIChatConfig.model_validate_json(config.model_dump_json())
        key = (
            read_key(self.config, headers_env="OPENAI_CUSTOM_HEADERS")
            if api_key is None
            else validate_key(api_key, headers_env="OPENAI_CUSTOM_HEADERS")
        )
        # HTTP客户端：底层传输外包一层有界传输；不读环境代理、不跟随重定向；读取期限关闭，
        # 静默由`StreamSilence`判断。
        client = httpx.AsyncClient(
            transport=BoundedTransport(
                transport
                or httpx.AsyncHTTPTransport(
                    trust_env=False,
                    retries=self.config.connect_retries,
                    proxy=self.config.proxy_url,
                ),
                self.config,
                validate_frame=validate_frame,
            ),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(config.io_timeout_seconds, read=None),
        )
        # 管理Key、组织、项目与Webhook密钥显式传空串：传None时SDK会从`OPENAI_ADMIN_KEY`、
        # `OPENAI_ORG_ID`等环境变量读取。SDK自身不重试（`max_retries=0`），重试由`stream`负责。
        self._client = AsyncOpenAI(
            api_key=key,
            admin_api_key="",
            organization="",
            project="",
            webhook_secret="",
            base_url=config.base_url,
            max_retries=0,
            http_client=client,
            # 读取静默由StreamSilence判断（ADR 0166）；连接、写入与连接池期限不变。
            timeout=httpx.Timeout(config.io_timeout_seconds, read=None),
            default_headers={"Accept-Encoding": "identity"},
        )
        # 为真表示已经调用过`aclose`。
        self._closed = False
        # 上一次以completed或tool_calls结束的请求的封装证明；None表示没有（刚构造、上一请求失败、
        # 或已关闭）。
        self._completed_input: CompletedChatInput | None = None

    @property
    def input_token_identity(self) -> tuple[str, str]:
        """估算口径身份：("openai_chat", 模型名)。"""
        return "openai_chat", self.config.model

    def estimate_input_tokens(self, request: ModelRequest, *, prefix_items: int = 0) -> int:
        """复用出站映射；extra_body 的额外 wrapper 也计入上界，不访问认证或 HTTP。

        流程：
        1. 校验`prefix_items`是 0 到历史长度之间的整数；
        2. 把完整请求映射成请求体，计它的紧凑JSON的UTF-8字节数（`body_bytes`）；
        3. `prefix_items`大于 0 时，减去只含前`prefix_items`个历史Item的请求体的字节数；若有上一次
           成功请求的封装证明，再减去与上一请求相同的工具定义与指令的字节数（`unchanged_wrapper_bytes`），
           结果不小于 0；
        4. 加上固定余量`INCREMENTAL_REQUEST_OVERHEAD_TOKEN_UPPER_BOUND`（512）。

        Args:
            request: 要估算的模型请求。
            prefix_items: 已由上一请求的Provider用量覆盖的历史Item个数；0 表示估算完整输入。

        Returns:
            输入 Token 上界：UTF-8字节数加 512。一个Token至少对应一个UTF-8字节，所以它不小于真实
            输入Token数；Runtime把它当作输入 Token 上界使用（见`agent.model_input_budget`）。

        Raises:
            InvalidModelRequest: `prefix_items`不是整数或超出范围，或请求无法映射。
        """
        if type(prefix_items) is not int or not 0 <= prefix_items <= len(request.history):
            raise InvalidModelRequest("输入预算前缀长度无效")
        body, _ = build_request(request, self.config)
        body_bytes = len(encode_json(body).encode("utf-8"))
        if prefix_items:
            # 重启、改写、跨 Turn 或失败请求没有封装证明，仍全额计入当前工具和指令。
            prefix_body = self._history_body(request.history[:prefix_items], request)
            body_bytes = max(0, body_bytes - len(encode_json(prefix_body).encode("utf-8")))
            anchor = getattr(self, "_completed_input", None)
            if anchor is not None:
                unchanged_wrapper_utf8_bytes = anchor.unchanged_wrapper_bytes(
                    request, body, prefix_body, self.config, prefix_items
                )
                body_bytes = max(0, body_bytes - unchanged_wrapper_utf8_bytes)
        return body_bytes + INCREMENTAL_REQUEST_OVERHEAD_TOKEN_UPPER_BOUND

    def _history_body(self, history: tuple[Item, ...], request: ModelRequest) -> dict[str, Any]:
        """只含历史消息的出站映射；工具、指令与动态说明不属于可复用历史。

        Args:
            history: 要映射的历史前缀。
            request: 当前请求；其余字段沿用它，但清空工具、指令与已用量（不生成预算说明），工具选择
                改为`auto`，也不附加目录说明。

        Returns:
            只含这段历史的请求体。

        Raises:
            InvalidModelRequest: 这段历史无法映射（例如调用与结果没有配对）。
        """
        only_history = request.model_copy(
            update={
                "history": history,
                "tools": (),
                "instructions": None,
                "consumed_usage": None,
                "tool_choice": "auto",
                "forced_tool": None,
            }
        )
        body, _ = build_request(only_history, self.config, include_catalog_note=False)
        return body

    async def __aenter__(self) -> Self:
        """进入`async with`；已关闭的实例抛出`RuntimeError`。"""
        if self._closed:
            raise RuntimeError("Provider 已关闭")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出`async with`时关闭实例（见`aclose`），不吞掉异常。"""
        await self.aclose()

    async def aclose(self) -> None:
        """关闭HTTP客户端并丢弃上一请求的封装证明；之后的stream直接以invalid_request失败。"""
        self._closed = True
        self._completed_input = None
        await self._client.close()

    async def probe_model_availability(self, cancel: CancelToken) -> bool:
        """只读查询当前凭据可见模型；调用方应在费用预留和推理请求前执行。

        读取`GET /models`的第一页，整个查询限制在`io_timeout_seconds`内；不发起推理，也不切换模型。

        Args:
            cancel: 取消令牌；查询前后与等待期间都响应取消。

        Returns:
            模型目录里有与`config.model`完全相同的ID时为真，否则为假。

        Raises:
            RuntimeError: Provider已关闭。
            InvalidWireData: 模型目录还有下一页，无法完整判定。
            TimeoutError: 查询超过`io_timeout_seconds`。
            TurnCancelled: 被取消。
            openai.APIError: SDK报告的请求失败（认证、状态码或连接错误），原样传出。
        """
        cancel.checkpoint()
        if self._closed:
            raise RuntimeError("Provider 已关闭")
        deadline = asyncio.get_running_loop().time() + self.config.io_timeout_seconds
        page = await wait_for_io(self._client.models.list(), cancel, deadline)
        cancel.checkpoint()
        if page.has_next_page():
            raise InvalidWireData("模型目录分页无法完整判定")
        return any(model.id == self.config.model for model in page.data)

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncGenerator[ProviderEvent, None]:
        """为一个模型步骤发起流式请求并交出Provider事件（端口合同见`ModelProvider.stream`）。

        每个尝试都交出ModelAttemptStarted与ModelAttemptFinished；连接未建立或服务端明确拒绝的尝试另记
        完整的零用量。只有尚未交出不可作废的输出（`_provider_io.persistent_output`）、失败可重试、尝试
        次数未用完且未到总期限时才退避重试。请求无法映射或Provider已关闭时直接交出invalid_request。

        以completed或tool_calls成功结束时记下本次请求的封装证明，供下一步估算输入上界时扣除重复部分。

        流程：
        1. Provider已关闭时交出`invalid_request`并结束；
        2. 丢弃上一请求的封装证明，映射请求体并准备本次的候选封装证明；映射失败交出`invalid_request`
           并结束（不产生尝试）；
        3. 总期限 = 现在 + `timeout_seconds`，所有尝试与退避共用；
        4. 每个尝试：交出`ModelAttemptStarted`；发起流式请求；响应的Content-Type必须是
           `text/event-stream`；逐个分片交给`ChatStream.feed`并实时交出事件；读完后按传输层是否见到
           `[DONE]`调用`finish`；成功时交出`ModelAttemptFinished`（completed）与正文终值、工具调用、
           终态，然后结束；
        5. 尝试失败（取消除外）：按`_failure`归类，尝试结束事件带诊断；还没拿到响应流且请求未被
           处理时先交出零用量；无论成败都关闭响应流，关闭最多等 min(5, `io_timeout_seconds`) 秒，
           关闭失败忽略；
        6. 失败不可重试、已交出不可作废的输出、尝试次数用完或已到总期限时，交出`ResponseFailed`
           并结束；
        7. 否则按`retry_delay_seconds`退避后进入下一个尝试；退避等待撞上总期限时交出可重试的
           `transport`失败并结束。

        Args:
            request: 本步的模型请求。
            cancel: Turn的取消令牌。

        Yields:
            Provider事件，最后一个是`ResponseCompleted`或`ResponseFailed`。

        Raises:
            TurnCancelled: 请求被取消。
        """
        cancel.checkpoint()
        if self._closed:
            yield ResponseFailed(code="invalid_request")
            return
        # 第 2 步：先丢弃旧证明，本次请求成功之前下一步估算不能沿用上一请求的封装。
        self._completed_input = None
        try:
            body, names = build_request(request, self.config)
            input_candidate = CompletedChatInput.capture(request, body, self.config)
        except (ValueError, TypeError, OverflowError):
            yield ResponseFailed(code="invalid_request")
            return
        # 第 3 步：全部尝试与退避共用的总期限（事件循环时间）。
        deadline = asyncio.get_running_loop().time() + self.config.timeout_seconds
        # 是否已经交出过不可作废的事件；为真之后失败不再重试。
        exposed = False
        for attempt in range(self.config.max_attempts):
            cancel.checkpoint()
            attempt_id = new_id()
            yield ModelAttemptStarted(
                attempt_id=attempt_id,
                step=request.step,
                index=attempt + 1,
                provider="openai_chat",
                requested_model=self.config.model,
            )
            # 本次尝试的SDK响应流；None表示还没有拿到响应（零用量判断与关闭都依赖它）。
            stream: AsyncStream[ChatCompletionChunk] | None = None
            failure: ResponseFailed | None = None
            # 为真表示请求确定没有被模型处理，尝试记为零用量。
            unbilled = False
            # 服务端要求的最短等待，单位秒。
            retry_after = 0.0
            try:
                cancel.checkpoint()
                state = ChatStream(
                    request,
                    names,
                    parallel=self.config.capabilities.parallel_tool_calls,
                    attempt_id=attempt_id,
                    repair_arguments=self.config.repair_tool_arguments,
                    implicit_cache=self.config.implicit_cache_usage,
                )
                silence = _silence(self.config, deadline, state)
                stream = await silence.wait(
                    self._client.chat.completions.create(
                        **cast(CompletionCreateParamsStreaming, body)
                    ),
                    cancel,
                )
                content_type = stream.response.headers.get("content-type", "").split(";")[0]
                if content_type.strip().lower() != "text/event-stream":
                    raise InvalidWireData("响应不是 SSE")
                # 第 4 步：逐个分片解析，实时事件立即交出。
                async for chunk in silence.chunks(stream, cancel):
                    for event in state.feed(chunk):
                        cancel.checkpoint()
                        exposed = exposed or persistent_output(event)
                        yield event
                # 流读完后由传输层的有界流判断是否见到`[DONE]`。
                bounded = stream.response.extensions.get("harnessix_stream")
                if not isinstance(bounded, BoundedStream):
                    raise InvalidWireData("响应缺少传输预算")
                completed = state.finish(seen_done=bounded.seen_done)
                if any(
                    isinstance(event, ResponseCompleted)
                    and event.finish_reason in {"completed", "tool_calls"}
                    for event in completed
                ):
                    self._completed_input = input_candidate
                yield finish_attempt(attempt_id)
                for event in completed:
                    cancel.checkpoint()
                    exposed = True
                    yield event
                return
            except TurnCancelled:
                raise
            except Exception as error:
                # 第 5 步：归类失败；只有还没拿到响应流时才可能是零用量。
                failure, terminal = _failed_response(attempt_id, error)
                unbilled = stream is None and _is_unbilled(error)
                retry_after = retry_after_seconds(error)
            finally:
                if stream is not None:
                    try:
                        async with asyncio.timeout(min(5, self.config.io_timeout_seconds)):
                            await stream.close()
                    except Exception:
                        # 清理故障不能泄露原始异常或覆盖取消；SDK/HTTPX 本身仍负责关闭连接池。
                        pass
            if unbilled:
                yield unbilled_usage(attempt_id)
            yield terminal
            # 第 6 步：不能再试时以这次的失败结束整个请求。
            if (
                failure is None
                or exposed
                or not failure.retryable
                or attempt + 1 == self.config.max_attempts
                or asyncio.get_running_loop().time() >= deadline
            ):
                yield failure or ResponseFailed(code="unknown")
                return
            # 第 7 步：退避等待，同样受取消与总期限约束。
            try:
                await wait_for_io(
                    asyncio.sleep(
                        retry_delay_seconds(self.config.retry_delay_seconds, attempt, retry_after)
                    ),
                    cancel,
                    deadline,
                )
            except TimeoutError:
                yield ResponseFailed(code="transport", retryable=True)
                return
