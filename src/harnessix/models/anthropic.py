"""Anthropic Messages API的Provider实现（不开启thinking）。

把`ModelRequest`映射为流式请求（`_anthropic_mapping`），在有界、逐帧校验的传输（`_anthropic_http`）上
读取SSE，由`_anthropic_stream`校验事件并还原正文、工具调用与用量；失败按错误类型与HTTP状态归一为
`ResponseFailed`。重试规则与OpenAI-compatible实现相同。

不负责：按环境选择代理（`models.proxy`）、持久化事件（`agent.runtime`）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from types import TracebackType
from typing import Self, cast

import httpx2
from anthropic import APIConnectionError, APIError, APIStatusError, AsyncAnthropic, AsyncStream
from anthropic.types import RawMessageStreamEvent
from anthropic.types.message_create_params import MessageCreateParamsStreaming

from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.ids import new_id
from harnessix.domain.usage import ModelAttemptStarted
from harnessix.models._anthropic_http import AnthropicTransport
from harnessix.models._anthropic_mapping import build_request
from harnessix.models._anthropic_stream import AnthropicStream
from harnessix.models._bounded_http import InvalidWireData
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
from harnessix.models.config import AnthropicConfig
from harnessix.models.contracts import ModelRequest, ProviderEvent, ResponseFailed


def _failure(error: Exception) -> ResponseFailed:
    """把异常归一为Provider中立的失败分类；无法识别的异常按invalid_provider_output处理。

    顺序：线上数据不符合协议（`InvalidWireData`导致的SDK错误）→ 连接与超时 → 带HTTP状态的错误
    （`_status_failure`）→ 其他异常。

    Args:
        error: 一次流式尝试抛出的异常。

    Returns:
        对应的失败事件；只有连接、超时、限流与服务端内部错误标为可重试。
    """
    if isinstance(error, APIError) and isinstance(error.__cause__, InvalidWireData):
        return ResponseFailed(code="invalid_provider_output")
    if isinstance(error, APIConnectionError | httpx2.TransportError | TimeoutError):
        return ResponseFailed(code="transport", retryable=True)
    if isinstance(error, APIStatusError):
        return _status_failure(error)
    return ResponseFailed(code="invalid_provider_output")


# 2xx状态下仍按“请求无效”处理的Anthropic错误类型；其余2xx错误类型无法归类，记为unknown。
_INVALID_REQUEST_ERROR_TYPES = (
    "invalid_request_error",
    "not_found_error",
    "request_too_large",
    "conflict_error",
)


def _status_failure(error: APIStatusError) -> ResponseFailed:
    """按Anthropic错误类型（响应体`error.type`）与HTTP状态码归类，类型与状态码任一命中即采用。

    依次为：认证（`authentication_error`、`permission_error`、401、403）、配额（`billing_error`、
    402）、限流（`rate_limit_error`、429）、超时（`timeout_error`、408、504）、服务端内部错误
    （`overloaded_error`、`api_error`、5xx）；2xx且错误类型不在`_INVALID_REQUEST_ERROR_TYPES`里时
    为unknown，其余为请求无效。

    Args:
        error: 带HTTP状态的SDK错误。

    Returns:
        对应的失败事件。
    """
    body = error.body
    detail = body.get("error") if isinstance(body, dict) else None
    kind = detail.get("type") if isinstance(detail, dict) else None
    known = _known_failure(kind, error.status_code)
    if known is not None:
        return known
    if 200 <= error.status_code < 300 and kind not in _INVALID_REQUEST_ERROR_TYPES:
        return ResponseFailed(code="unknown")
    return ResponseFailed(code="invalid_request")


def _known_failure(kind: object, status: int) -> ResponseFailed | None:
    """按错误类型或状态码匹配五类已知失败；都不匹配时返回None。

    Args:
        kind: 响应体里的`error.type`；没有时为None。
        status: HTTP状态码。

    Returns:
        认证、配额、限流、超时或服务端内部错误之一；都不匹配时为None。
    """
    if kind in ("authentication_error", "permission_error") or status in (401, 403):
        return ResponseFailed(code="authentication")
    if kind == "billing_error" or status == 402:
        return ResponseFailed(code="quota")
    if kind == "rate_limit_error" or status == 429:
        return ResponseFailed(code="rate_limit", retryable=True)
    if kind == "timeout_error" or status in (408, 504):
        return ResponseFailed(code="transport", retryable=True)
    if kind in ("overloaded_error", "api_error") or status >= 500:
        return ResponseFailed(code="provider_internal", retryable=True)
    return None


def _silence(config: AnthropicConfig, deadline: float, state: AnthropicStream) -> StreamSilence:
    """静默超过读取期限按HTTP客户端的读取超时处理，可重试（ADR 0166）。"""
    return StreamSilence(
        config.io_timeout_seconds,
        deadline,
        lambda: httpx2.ReadTimeout("流式响应静默超过读取期限"),
        lambda: state.tool_call_started,
    )


def _is_unbilled(error: Exception) -> bool:
    """收到HTTP错误响应，或TCP/TLS连接未建立：请求没有被模型处理。"""

    if isinstance(error, APIStatusError):
        return error.status_code >= 400
    cause = error.__cause__ if isinstance(error, APIConnectionError) else error
    return isinstance(cause, httpx2.ConnectError | httpx2.ConnectTimeout)


def _direct_or_proxied(proxy_url: str | None) -> httpx2.AsyncHTTPTransport:
    """不读取环境代理；只经配置的本机代理（ADR 0014）。"""
    return httpx2.AsyncHTTPTransport(trust_env=False, proxy=proxy_url)


class AnthropicProvider:
    """仅支持非 Thinking 的 Messages 配置；拥有独立 SDK 和 HTTPX2 Client。"""

    def __init__(
        self,
        config: AnthropicConfig,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        api_key: str | None = None,
    ) -> None:
        """校验配置与凭据，建立不读环境代理、不跟随重定向、只接受未压缩响应的HTTP客户端。

        Args:
            config: Provider配置；在这里深拷贝并重新校验。
            transport: 替换底层HTTP传输；None时按配置直连或经本机代理。
            api_key: 宿主注入的短期凭据；None时从config.api_key_env指定的环境变量读取。

        Raises:
            ValueError: API Key缺失或格式无效，或环境里设置了ANTHROPIC_CUSTOM_HEADERS。
        """
        self.config = AnthropicConfig.model_validate_json(config.model_dump_json())
        key = (
            read_key(self.config, headers_env="ANTHROPIC_CUSTOM_HEADERS")
            if api_key is None
            else validate_key(api_key, headers_env="ANTHROPIC_CUSTOM_HEADERS")
        )
        client = httpx2.AsyncClient(
            transport=AnthropicTransport(
                transport or _direct_or_proxied(self.config.proxy_url), self.config
            ),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(config.io_timeout_seconds, read=None),
        )
        self._client = AsyncAnthropic(
            api_key=key,
            webhook_key="",
            base_url=config.base_url,
            max_retries=0,
            http_client=client,
            # 读取静默由StreamSilence判断（ADR 0166）；连接、写入与连接池期限不变。
            timeout=httpx2.Timeout(config.io_timeout_seconds, read=None),
            default_headers={"Accept-Encoding": "identity"},
        )
        self._closed = False

    async def __aenter__(self) -> Self:
        if self._closed:
            raise RuntimeError("Provider 已关闭")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """关闭HTTP客户端；之后的stream直接以invalid_request失败。"""
        self._closed = True
        await self._client.close()

    async def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncGenerator[ProviderEvent, None]:
        """为一个模型步骤发起流式请求并交出Provider事件（端口合同见`ModelProvider.stream`）。

        每个尝试都交出ModelAttemptStarted与ModelAttemptFinished；连接未建立或服务端明确拒绝的尝试另记
        完整的零用量。只有尚未交出不可作废的输出（`_provider_io.persistent_output`）、失败可重试、尝试
        次数未用完且未到总期限时才退避重试。请求无法映射或Provider已关闭时直接交出invalid_request。

        Raises:
            TurnCancelled: 请求被取消。
        """
        cancel.checkpoint()
        if self._closed:
            yield ResponseFailed(code="invalid_request")
            return
        try:
            body, names = build_request(request, self.config)
        except (ValueError, TypeError, OverflowError):
            yield ResponseFailed(code="invalid_request")
            return
        deadline = asyncio.get_running_loop().time() + self.config.timeout_seconds
        exposed = False
        for attempt in range(self.config.max_attempts):
            cancel.checkpoint()
            attempt_id = new_id()
            yield ModelAttemptStarted(
                attempt_id=attempt_id,
                step=request.step,
                index=attempt + 1,
                provider="anthropic",
                requested_model=self.config.model,
            )
            stream: AsyncStream[RawMessageStreamEvent] | None = None
            failure: ResponseFailed | None = None
            unbilled = False
            retry_after = 0.0
            try:
                cancel.checkpoint()
                state = AnthropicStream(
                    request,
                    names,
                    parallel=self.config.capabilities.parallel_tool_calls,
                    attempt_id=attempt_id,
                )
                silence = _silence(self.config, deadline, state)
                stream = await silence.wait(
                    self._client.messages.create(**cast(MessageCreateParamsStreaming, body)),
                    cancel,
                )
                content_type = stream.response.headers.get("content-type", "").split(";")[0]
                if content_type.strip().lower() != "text/event-stream":
                    raise InvalidWireData("响应不是 SSE")
                async for chunk in silence.chunks(stream, cancel):
                    for event in state.feed(chunk):
                        cancel.checkpoint()
                        exposed = exposed or persistent_output(event)
                        yield event
                completed = state.finish()
                terminal = completed[-1]
                yield finish_attempt(
                    attempt_id, terminal if isinstance(terminal, ResponseFailed) else None
                )
                for event in completed:
                    cancel.checkpoint()
                    exposed = True
                    yield event
                return
            except TurnCancelled:
                raise
            except Exception as error:
                failure = _failure(error)
                unbilled = stream is None and _is_unbilled(error)
                retry_after = retry_after_seconds(error)
            finally:
                if stream is not None:
                    try:
                        async with asyncio.timeout(min(5, self.config.io_timeout_seconds)):
                            await stream.close()
                    except Exception:
                        pass
            if unbilled:
                yield unbilled_usage(attempt_id)
            yield finish_attempt(attempt_id, failure or ResponseFailed(code="unknown"))
            if (
                failure is None
                or exposed
                or not failure.retryable
                or attempt + 1 == self.config.max_attempts
                or asyncio.get_running_loop().time() >= deadline
            ):
                yield failure or ResponseFailed(code="unknown")
                return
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
