"""Chat Completions流的状态机：逐个校验分片，转换为Provider中立事件。

正文与思考增量实时交出；正文终值、工具调用提案与终态只在流以[DONE]结束后由`finish`交出。响应身份
不能漂移，用量只能在结束原因之后出现一次。工具调用按index累积片段：名称或参数不可用时只拒绝该次
调用，结构畸形的调用组整体按协议错误失败。

不负责：SSE帧与传输上限（`_bounded_http`）、重试与错误分类（`openai_chat`）。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from openai.types.chat import ChatCompletionChunk
from openai.types.completion_usage import CompletionUsage
from pydantic import JsonValue, ValidationError

from harnessix.domain.billing import ResponseBillingMetadata
from harnessix.domain.usage import ModelUsageObserved, UsageObservation
from harnessix.models._billing import merge_billing
from harnessix.models._chat_errors import ChatProtocolError, ChatProtocolReason
from harnessix.models._json import json_object_or_none, strict_json
from harnessix.models._progress import ArgumentProgress
from harnessix.models._tool_names import usable_tool_name
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ReasoningDelta,
    ResponseCompleted,
    ResponseStarted,
    TextCompleted,
    TextDelta,
    TextStarted,
    ToolCallCompleted,
    ToolCallRejected,
)
from harnessix.thread.models import Usage


@dataclass
class CallParts:
    """一个工具调用按index累积的片段：ID、名称、参数文本与类型。"""

    call_id: str | None = None
    name: str | None = None
    arguments: str = ""
    type: str | None = None


def _complete_calls(
    calls: dict[int, CallParts], names: dict[str, str], *, repair_arguments: bool = False
) -> list[ToolCallCompleted | ToolCallRejected]:
    """先校验整组结构，再按本次精确目录分类；畸形组不释放任何提案。

    序号只是流内区分调用的键。自托管服务的流偶尔留下序号空缺（实测，成因未能直接确认）；
    开启修复时，到达的调用按序号先后成组，每个调用仍逐项校验（ADR 0109 v4）。
    """
    if not repair_arguments and sorted(calls) != list(range(len(calls))):
        raise ChatProtocolError(ChatProtocolReason.TOOL_INDEX_GAP)
    validated: list[tuple[str, str | None, dict[str, JsonValue] | None, int]] = []
    ids: set[str] = set()
    for index in sorted(calls):
        call = calls[index]
        if not call.call_id:
            raise ChatProtocolError(ChatProtocolReason.TOOL_ID_MISSING)
        if len(call.call_id) > 256:
            raise ChatProtocolError(ChatProtocolReason.TOOL_ID_LIMIT_EXCEEDED)
        if call.call_id in ids:
            raise ChatProtocolError(ChatProtocolReason.TOOL_ID_DUPLICATE)
        if call.type != "function":
            raise ChatProtocolError(ChatProtocolReason.TOOL_TYPE_INVALID)
        ids.add(call.call_id)
        # 名称缺失、为空或超长，或参数不是JSON对象：只拒绝这一次调用（无效果），不使整Turn失败；
        # 所有端点相同（ADR 0157）。
        arguments = json_object_or_none(call.arguments, repair=repair_arguments)
        validated.append((call.call_id, call.name, arguments, len(call.arguments)))
    return [
        _proposal(call_id, name, arguments, chars, names)
        for call_id, name, arguments, chars in validated
    ]


def _proposal(
    call_id: str,
    name: str | None,
    arguments: dict[str, JsonValue] | None,
    argument_chars: int,
    names: dict[str, str],
) -> ToolCallCompleted | ToolCallRejected:
    if name is None or name not in names:
        return ToolCallRejected(call_id=call_id, argument_chars=argument_chars)
    if arguments is None:
        return ToolCallRejected(
            call_id=call_id, reason="invalid_arguments_json", argument_chars=argument_chars
        )
    return ToolCallCompleted(call_id=call_id, tool=names[name], arguments=arguments)


def _reasoning(delta: object) -> list[ProviderEvent]:
    """百炼、DeepSeek等兼容服务在扩展字段推送思考内容；只转发供界面展示，不计入正文。"""

    reasoning = getattr(delta, "reasoning_content", None)
    return [ReasoningDelta(delta=reasoning)] if isinstance(reasoning, str) and reasoning else []


def validate_frame(name: bytes, data: bytes) -> None:
    """传输层的逐帧校验，在SDK解析之前执行。

    [DONE]放行；其余帧的事件名必须为空、message或error，带error字段的JSON交给SDK分类，其余按
    ChatCompletionChunk严格校验。

    Raises:
        ChatProtocolError: 事件名不支持或帧不符合分片Schema。
    """
    if data == b"[DONE]":
        return
    if name not in {b"", b"message", b"error"}:
        raise ChatProtocolError(ChatProtocolReason.FRAME_EVENT_UNSUPPORTED)
    value = strict_json(data)
    if isinstance(value, dict) and value.get("error"):
        return  # 错误类型交给 SDK 分类，不保存原始错误内容。
    try:
        ChatCompletionChunk.model_validate(value, strict=True)
    except ValidationError:
        raise ChatProtocolError(ChatProtocolReason.FRAME_SCHEMA_INVALID) from None


def _complete_hit_miss_split(usage: CompletionUsage, cached: int | None) -> bool:
    """仅当命中与未命中均为非负整数、合计等于输入且命中与cached_tokens一致时成立。"""
    extra = usage.model_extra or {}
    hit, miss = extra.get("prompt_cache_hit_tokens"), extra.get("prompt_cache_miss_tokens")
    return (
        type(hit) is int
        and type(miss) is int
        and hit >= 0
        and miss >= 0
        and hit + miss == usage.prompt_tokens
        and hit == cached
    )


def _complete_usage_observation(
    usage: CompletionUsage, *, implicit_cache: bool = False
) -> UsageObservation:
    """使用原领域合同验证明细；原始计数和验证异常不进入诊断消息。"""
    inputs, outputs = usage.prompt_tokens_details, usage.completion_tokens_details
    cached = inputs.cached_tokens if inputs else None
    written = inputs.cache_write_tokens if inputs else None
    if inputs is not None and written is None:
        # DashScope兼容端点以cache_creation_input_tokens报告显式缓存创建；只接受非负整数。
        extra = (inputs.model_extra or {}).get("cache_creation_input_tokens")
        written = extra if type(extra) is int and extra >= 0 else None
    if written is None and _complete_hit_miss_split(usage, cached):
        # DeepSeek自动前缀缓存按命中/未命中完整拆分输入，无缓存创建计费项。
        written = 0
    if written is None and implicit_cache and type(cached) is int and cached >= 0:
        # 隐式缓存只报告命中数；创建按未缓存单价计，不存在单独的创建计费项。
        written = 0
    try:
        return UsageObservation(
            completeness="complete",
            input_tokens=usage.prompt_tokens,
            output_tokens=usage.completion_tokens,
            cache_read_input_tokens=cached,
            cache_creation_input_tokens=written,
            uncached_input_tokens=usage.prompt_tokens - cached - written
            if cached is not None and written is not None
            else None,
            reasoning_output_tokens=outputs.reasoning_tokens if outputs else None,
        )
    except ValidationError:
        raise ChatProtocolError(ChatProtocolReason.USAGE_DETAILS_INVALID) from None


def _at_output_limit(
    finish: str, calls: dict[int, CallParts], names: dict[str, str], repair_arguments: bool
) -> tuple[str, list[ToolCallCompleted | ToolCallRejected]]:
    """输出在工具调用中途用满上限时，返回改记的终态与已形成的调用组；其余情况返回原终态与空组。

    截断的调用按非法参数拒绝（不执行），完整调用照常形成，终态改记tool_calls：运行时以目录拒绝
    反馈并在原预算内重入。截断处连调用的结构都不完整时，没有可逐个拒绝的调用，仍按输出上限结束。
    没有工具调用的纯文本截断不在这里处理，交给运行时（truncation_recovery）。
    """
    if finish != "length" or not calls:
        return finish, []
    try:
        return "tool_calls", _complete_calls(calls, names, repair_arguments=repair_arguments)
    except ChatProtocolError:
        return "length", []


def _append_arguments(stream: ChatStream, call: CallParts, fragment: str) -> list[ProviderEvent]:
    """累计一段工具参数，并按节流上报已收到的字节数。

    只有名称、参数为空的首个分片也经过这里：先通告一次0字节与工具名，有的服务写完参数才整段发出
    （ADR 0166）。
    """
    stream._characters += len(fragment)
    call.arguments += fragment
    return stream._progress.add(fragment, stream._names.get(call.name or ""))


class ChatStream:
    """一次Chat Completions流式尝试的解析状态；每个尝试新建一个，不跨尝试复用。"""

    def __init__(
        self,
        request: ModelRequest,
        names: dict[str, str],
        *,
        parallel: bool,
        attempt_id: UUID,
        repair_arguments: bool = False,
        implicit_cache: bool = False,
    ) -> None:
        """为一次尝试建立空的解析状态。

        Args:
            request: 本次模型请求，提供工具调用数与输出字符预算及工具选择。
            names: 线上别名到原工具名的映射。
            parallel: 是否允许一次响应包含多个工具调用。
            attempt_id: 用量观测所属的尝试。
            repair_arguments: 是否对不合法的工具参数做保意图的修复，并容忍调用序号空缺。
            implicit_cache: 端点只报告缓存命中数时按无缓存创建项计量用量。
        """
        self._request = request
        self._repair_arguments = repair_arguments
        self._implicit_cache = implicit_cache
        self._names = names
        self._parallel = parallel
        self._response_id: str | None = None
        self._model: str | None = None
        self._attempt_id = attempt_id
        self._text = ""
        self._text_started = False
        self._characters = 0
        self._finish: str | None = None
        self._usage: Usage | None = None
        self._calls: dict[int, CallParts] = {}
        self._progress = ArgumentProgress()
        self._billing = ResponseBillingMetadata()
        self._observation = UsageObservation()
        self._last_observed: tuple[UsageObservation, ResponseBillingMetadata] | None = None

    @property
    def tool_call_started(self) -> bool:
        """已收到任何工具调用分片；参数可能在服务端攒到写完才发出（ADR 0166）。"""
        return bool(self._calls)

    def feed(self, value: ChatCompletionChunk) -> list[ProviderEvent]:
        """校验并处理一个分片，返回由它产生的Provider事件（可以为空）。

        Raises:
            ChatProtocolError: 分片的顺序、身份、形状或大小不符合协议。
            ContentRefused: 服务端在分片里给出拒绝说明。
        """
        chunk = ChatCompletionChunk.model_validate(value.model_dump(warnings="error"), strict=True)
        events: list[ProviderEvent] = []
        if self._response_id is None:
            self._response_id = chunk.id
            self._model = chunk.model
            events.append(ResponseStarted(response_id=chunk.id))
        elif chunk.id != self._response_id or chunk.model != self._model:
            raise ChatProtocolError(ChatProtocolReason.RESPONSE_IDENTITY_CHANGED)
        if self._usage is not None:
            raise ChatProtocolError(ChatProtocolReason.CHUNK_AFTER_USAGE)
        try:
            self._billing = merge_billing(
                self._billing,
                service_tier=None if chunk.service_tier == "auto" else chunk.service_tier,
            )
        except ValueError:
            raise ChatProtocolError(ChatProtocolReason.BILLING_METADATA_INVALID) from None
        if chunk.usage is not None and not chunk.choices:
            return [*events, *self._accept_usage(chunk.usage)]
        if chunk.usage is not None and self._finish is not None:
            raise ChatProtocolError(ChatProtocolReason.USAGE_SHAPE_OR_ORDER_INVALID)
        events.extend(self._observe())
        if self._finish is not None or len(chunk.choices) != 1 or chunk.choices[0].index != 0:
            raise ChatProtocolError(ChatProtocolReason.CHOICE_SHAPE_OR_ORDER_INVALID)
        choice = chunk.choices[0]
        delta = choice.delta
        if delta.role not in (None, "assistant") or delta.function_call is not None:
            raise ChatProtocolError(ChatProtocolReason.MESSAGE_TYPE_UNSUPPORTED)
        if delta.refusal:
            raise ContentRefused
        events.extend(_reasoning(delta))
        if delta.content:
            self._characters += len(delta.content)
            self._text += delta.content
            if not self._text_started:
                self._text_started = True
                events.append(TextStarted(content_id="text"))
            events.append(TextDelta(content_id="text", delta=delta.content))
        for part in delta.tool_calls or []:
            if not 0 <= part.index < self._request.budget.max_tool_calls_per_step:
                raise ChatProtocolError(ChatProtocolReason.TOOL_INDEX_LIMIT_EXCEEDED)
            call = self._calls.setdefault(part.index, CallParts())
            if len(self._calls) > 1 and not self._parallel:
                raise ChatProtocolError(ChatProtocolReason.PARALLEL_TOOL_CALLS_DISABLED)
            # 兼容服务可用空字符串表示本分片不再提供 ID；非空身份仍不可漂移。
            if part.id not in (None, ""):
                if call.call_id is not None and call.call_id != part.id:
                    raise ChatProtocolError(ChatProtocolReason.TOOL_ID_CHANGED)
                call.call_id = part.id
            if part.type is not None:
                if part.type != "function":
                    raise ChatProtocolError(ChatProtocolReason.TOOL_TYPE_INVALID)
                call.type = part.type
            if part.function is not None:
                # 空增量不覆盖名称；最终仍须有完整名称，非空名称仍不得漂移。
                if part.function.name:
                    name = usable_tool_name(part.function.name)
                    if call.name is not None and call.name != name:
                        raise ChatProtocolError(ChatProtocolReason.TOOL_NAME_CHANGED)
                    call.name = name
                events.extend(_append_arguments(self, call, part.function.arguments or ""))
        if self._characters > self._request.budget.max_output_chars:
            raise ChatProtocolError(ChatProtocolReason.OUTPUT_CHAR_LIMIT_EXCEEDED)
        if choice.finish_reason is not None:
            self._finish = choice.finish_reason
        if chunk.usage is not None:
            # 部分兼容端点（如DeepSeek）把用量放在携带finish_reason的末个分片中。
            if choice.finish_reason is None:
                raise ChatProtocolError(ChatProtocolReason.USAGE_SHAPE_OR_ORDER_INVALID)
            events.extend(self._accept_usage(chunk.usage))
        return events

    def _accept_usage(self, usage: CompletionUsage) -> list[ProviderEvent]:
        """接受结束原因之后的唯一一次用量，并交出完整的用量观测。"""
        if (
            self._finish is None
            or usage.prompt_tokens < 0
            or usage.completion_tokens < 0
            or usage.total_tokens != usage.prompt_tokens + usage.completion_tokens
        ):
            raise ChatProtocolError(ChatProtocolReason.USAGE_SHAPE_OR_ORDER_INVALID)
        self._observation = _complete_usage_observation(usage, implicit_cache=self._implicit_cache)
        self._usage = Usage(input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens)
        return self._observe()

    def _observe(self) -> list[ProviderEvent]:
        snapshot = (self._observation, self._billing)
        if snapshot == self._last_observed:
            return []
        event = ModelUsageObserved(
            attempt_id=self._attempt_id,
            response_id=self._response_id,
            actual_model=self._model,
            usage=self._observation,
            billing=self._billing if self._billing.observed else None,
        )
        self._last_observed = snapshot
        return [event]

    def finish(self, *, seen_done: bool) -> list[ProviderEvent]:
        """在流结束后交出正文终值、工具调用提案与终态事件。

        required选择下以stop结束但带工具调用时改记tool_calls；输出在工具调用中途用满上限时，截断的调用
        按非法参数拒绝并改记tool_calls（tool_call_truncated为真）。

        Args:
            seen_done: 传输层是否见到[DONE]终结符。

        Raises:
            ChatProtocolError: 流没有完整结束、结束原因不支持或与工具调用不一致，或工具调用组畸形。
        """
        if not seen_done or self._finish is None or self._usage is None:
            raise ChatProtocolError(ChatProtocolReason.COMPLETION_INCOMPLETE)
        events: list[ProviderEvent] = []
        if self._text_started:
            events.append(TextCompleted(content_id="text", text=self._text))
        finish = self._finish
        if finish == "stop" and self._calls and self._request.tool_choice == "required":
            # 部分OpenAI兼容端点在遵守required并返回原生调用后仍发送stop。
            finish = "tool_calls"
        finish, cut = _at_output_limit(finish, self._calls, self._names, self._repair_arguments)
        events.extend(cut)
        reasons: dict[str, ResponseCompleted] = {
            "stop": ResponseCompleted(usage=self._usage),
            "tool_calls": ResponseCompleted(finish_reason="tool_calls", usage=self._usage),
            "length": ResponseCompleted(finish_reason="max_output_tokens", usage=self._usage),
            "content_filter": ResponseCompleted(finish_reason="content_filter", usage=self._usage),
        }
        if finish not in reasons:
            raise ChatProtocolError(ChatProtocolReason.FINISH_REASON_UNSUPPORTED)
        if finish in {"stop", "tool_calls"} and not cut:
            if bool(self._calls) != (finish == "tool_calls"):
                raise ChatProtocolError(ChatProtocolReason.FINISH_TOOL_MISMATCH)
            events.extend(
                _complete_calls(self._calls, self._names, repair_arguments=self._repair_arguments)
            )
        truncated = any(isinstance(event, ToolCallRejected) for event in cut)
        events.append(reasons[finish].model_copy(update={"tool_call_truncated": truncated}))
        return events


class ContentRefused(Exception):
    """服务端以refusal拒绝生成；适配器映射为content_policy失败。"""

    pass
