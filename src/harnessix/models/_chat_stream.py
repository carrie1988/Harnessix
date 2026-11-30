"""Chat Completions流的状态机：逐个校验分片，转换为Provider中立事件。

正文与思考增量实时交出；正文终值、工具调用提案与终态只在流以`[DONE]`结束后由`finish`交出。响应
身份不能漂移，用量只能在结束原因之后出现一次。工具调用按`index`累积片段：名称或参数不可用时只拒绝
这一次调用，结构畸形的调用组整体按协议错误失败。分片协议的细节见`ChatStream`。

不负责：SSE帧与传输上限（`_bounded_http`）、重试与错误分类（`openai_chat`）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from openai.types.chat import ChatCompletionChunk
from openai.types.chat.chat_completion_chunk import Choice, ChoiceDelta, ChoiceDeltaToolCall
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

# 工具调用ID最多 256 个字符；更长时整组调用以`TOOL_ID_LIMIT_EXCEEDED`失败。
_MAX_CALL_ID_CHARS = 256


@dataclass
class CallParts:
    """一个工具调用按`index`累积的片段：调用ID、名称、参数文本与类型。

    `ChatStream`在某个`index`的第一个分片到达时创建，之后的分片由`_merge_call_part`合并；响应结束时
    由`_complete_calls`校验并形成提案或拒绝。

    Attributes:
        call_id: 调用ID；None表示还没有分片给出非空ID。
        name: 线上工具名，超长名称已换成空串占位（`usable_tool_name`）；None表示还没有给出。
        arguments: 按到达顺序拼接的参数JSON文本；没有参数片段时为空串。
        type: 调用类型，只接受`function`；None表示还没有给出。
    """

    call_id: str | None = None
    name: str | None = None
    arguments: str = ""
    type: str | None = None


def _complete_calls(
    calls: dict[int, CallParts],
    tool_names_by_wire_name: dict[str, str],
    *,
    repair_arguments: bool = False,
) -> list[ToolCallCompleted | ToolCallRejected]:
    """先校验整组调用的结构，再按本次的精确工具目录把每个调用分为提案或拒绝。

    结构检查（任一项不满足时整组以`ChatProtocolError`失败，不释放任何提案）：序号从 0 起连续（开启
    修复时不要求）；每个调用有不超过`_MAX_CALL_ID_CHARS`的唯一ID；类型为`function`。

    序号只是流内区分调用的键。自托管服务的流偶尔留下序号空缺（实测，成因未能直接确认）；
    开启修复时，到达的调用按序号先后成组，每个调用仍逐项校验（ADR 0109 v4）。

    Args:
        calls: 按`index`累积的调用片段。
        tool_names_by_wire_name: 线上别名到原工具名的映射。
        repair_arguments: 是否修复参数并容忍序号空缺。

    Returns:
        按序号排列的提案或拒绝。

    Raises:
        ChatProtocolError: `TOOL_INDEX_GAP`、`TOOL_ID_MISSING`、`TOOL_ID_LIMIT_EXCEEDED`、
            `TOOL_ID_DUPLICATE`或`TOOL_TYPE_INVALID`。
    """
    if not repair_arguments and sorted(calls) != list(range(len(calls))):
        raise ChatProtocolError(ChatProtocolReason.TOOL_INDEX_GAP)
    validated: list[tuple[str, str | None, dict[str, JsonValue] | None, int]] = []
    ids: set[str] = set()
    for index in sorted(calls):
        call = calls[index]
        if not call.call_id:
            raise ChatProtocolError(ChatProtocolReason.TOOL_ID_MISSING)
        if len(call.call_id) > _MAX_CALL_ID_CHARS:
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
        _build_tool_call_outcome(call_id, name, arguments, chars, tool_names_by_wire_name)
        for call_id, name, arguments, chars in validated
    ]


def _build_tool_call_outcome(
    call_id: str,
    name: str | None,
    arguments: dict[str, JsonValue] | None,
    argument_chars: int,
    tool_names_by_wire_name: dict[str, str],
) -> ToolCallCompleted | ToolCallRejected:
    """把一个结构合格的调用分为提案或拒绝：工具名不在目录里或参数不是JSON对象时只拒绝这一次调用。

    Args:
        call_id: 调用ID。
        name: 线上工具名；None表示缺少名称。
        arguments: 解析出的参数对象；None表示不是JSON对象。
        argument_chars: 参数文本的Unicode字符数。
        tool_names_by_wire_name: 线上别名到原工具名的映射。

    Returns:
        调用提案或拒绝。
    """
    if name is None or name not in tool_names_by_wire_name:
        return ToolCallRejected(call_id=call_id, argument_chars=argument_chars)
    if arguments is None:
        return ToolCallRejected(
            call_id=call_id, reason="invalid_arguments_json", argument_chars=argument_chars
        )
    return ToolCallCompleted(
        call_id=call_id, tool=tool_names_by_wire_name[name], arguments=arguments
    )


def validate_frame(name: bytes, data: bytes) -> None:
    """传输层的逐帧校验，在SDK解析之前执行。

    `[DONE]`直接放行；其余帧的事件名必须为空、`message`或`error`；带`error`字段的JSON交给SDK分类，
    其余帧按`ChatCompletionChunk`严格校验。

    Args:
        name: SSE事件名。
        data: 帧的数据部分。

    Raises:
        ChatProtocolError: 事件名不支持或帧不符合分片Schema。
        ValueError: 数据不是合法JSON，或有重复键、非有限数值（`strict_json`）。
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


def _is_complete_hit_miss_split(usage: CompletionUsage, cached: int | None) -> bool:
    """判断扩展字段是否完整拆分了输入：命中与未命中都是非负整数，合计等于输入Token，
    且命中等于`cached_tokens`。

    Args:
        usage: 服务端用量。
        cached: `cached_tokens`；None表示没有报告。

    Returns:
        完整拆分时为True。
    """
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
    """把服务端的完整用量转成`complete`用量观测，明细按领域用量合同校验。

    未缓存输入Token = 输入Token − 缓存读取 − 缓存写入；缓存读取或缓存写入未知时，未缓存输入也未知。
    原始计数和校验异常的原文不进入诊断消息。

    Args:
        usage: 服务端用量。
        implicit_cache: 端点是否只报告缓存命中数。

    Returns:
        `complete`用量观测。

    Raises:
        ChatProtocolError: `USAGE_DETAILS_INVALID`，明细不满足`UsageObservation`的约束。
    """
    inputs, outputs = usage.prompt_tokens_details, usage.completion_tokens_details
    cached = inputs.cached_tokens if inputs else None
    written = _cache_creation_tokens(usage, cached, implicit_cache=implicit_cache)
    uncached = (
        usage.prompt_tokens - cached - written
        if cached is not None and written is not None
        else None
    )
    try:
        return UsageObservation(
            completeness="complete",
            input_tokens=usage.prompt_tokens,
            output_tokens=usage.completion_tokens,
            cache_read_input_tokens=cached,
            cache_creation_input_tokens=written,
            uncached_input_tokens=uncached,
            reasoning_output_tokens=outputs.reasoning_tokens if outputs else None,
        )
    except ValidationError:
        raise ChatProtocolError(ChatProtocolReason.USAGE_DETAILS_INVALID) from None


def _cache_creation_tokens(
    usage: CompletionUsage, cached: int | None, *, implicit_cache: bool
) -> int | None:
    """按端点的报告方式确定缓存写入Token数；无法确定时返回None。

    依次尝试：
    1. 标准字段`prompt_tokens_details.cache_write_tokens`。
    2. DashScope兼容端点的扩展字段`prompt_tokens_details.cache_creation_input_tokens`，
    只接受非负整数。
    3. DeepSeek自动前缀缓存按命中与未命中完整拆分输入时，没有缓存创建计费项，记为 0。
    4. `implicit_cache`为真且缓存命中数是非负整数时，记为 0：隐式缓存的创建按未缓存单价计，
       不存在单独的创建计费项。

    Args:
        usage: 服务端用量。
        cached: `cached_tokens`；None表示没有报告。
        implicit_cache: 端点是否只报告缓存命中数。

    Returns:
        缓存写入Token数（Provider报告的Token数）；无法确定时为None。
    """
    inputs = usage.prompt_tokens_details
    reported = inputs.cache_write_tokens if inputs else None
    if reported is not None:
        return reported
    if inputs is not None:
        dashscope_written = (inputs.model_extra or {}).get("cache_creation_input_tokens")
        if type(dashscope_written) is int and dashscope_written >= 0:
            return dashscope_written
    if _is_complete_hit_miss_split(usage, cached):
        return 0
    if implicit_cache and type(cached) is int and cached >= 0:
        return 0
    return None


def _resolve_output_limit(
    finish: str,
    calls: dict[int, CallParts],
    tool_names_by_wire_name: dict[str, str],
    repair_arguments: bool,
) -> tuple[str, list[ToolCallCompleted | ToolCallRejected]]:
    """处理输出在工具调用中途用满上限的情况，返回终态原因与已形成的调用组。

    只有`finish`为`length`且有工具调用时才处理：截断的调用按非法参数拒绝（不执行），完整调用照常
    形成，终态改记为`tool_calls`，运行时以目录拒绝反馈并在原预算内重入。截断处连调用的结构都不完整
    时，没有可逐个拒绝的调用，返回`length`与空组。其余情况原样返回`finish`与空组；没有工具调用的
    纯文本截断交给运行时的`truncation_recovery`处理。

    Args:
        finish: 收到的`finish_reason`。
        calls: 按`index`累积的调用片段。
        tool_names_by_wire_name: 线上别名到原工具名的映射。
        repair_arguments: 是否修复参数。

    Returns:
        (终态原因, 已形成的调用组)。
    """
    if finish != "length" or not calls:
        return finish, []
    try:
        return "tool_calls", _complete_calls(
            calls, tool_names_by_wire_name, repair_arguments=repair_arguments
        )
    except ChatProtocolError:
        return "length", []


def _build_reasoning_events(delta: ChoiceDelta) -> list[ProviderEvent]:
    """把兼容服务在扩展字段`reasoning_content`里推送的思考内容转成思考增量；没有内容时返回空列表。

    百炼与DeepSeek的兼容服务用这个扩展字段推送思考内容；思考增量只供界面展示，不计入正文，
    也不计入输出字符预算。

    Args:
        delta: choice的增量。

    Returns:
        零或一条思考增量。
    """
    reasoning = getattr(delta, "reasoning_content", None)
    return [ReasoningDelta(delta=reasoning)] if isinstance(reasoning, str) and reasoning else []


def _require_supported_delta(delta: ChoiceDelta) -> None:
    """检查增量的消息类型：角色只能为空或`assistant`，不能带旧式`function_call`，也不能是拒绝说明。

    Args:
        delta: choice的增量。

    Raises:
        ChatProtocolError: `MESSAGE_TYPE_UNSUPPORTED`，角色或消息类型不受支持。
        ContentRefused: 增量带有非空的`refusal`。
    """
    if delta.role not in (None, "assistant") or delta.function_call is not None:
        raise ChatProtocolError(ChatProtocolReason.MESSAGE_TYPE_UNSUPPORTED)
    if delta.refusal:
        raise ContentRefused


def _merge_call_part(call: CallParts, part: ChoiceDeltaToolCall) -> None:
    """把一个工具调用分片里的ID、类型与名称合并到累积状态`call`上；参数片段由调用方追加。

    非空的ID与名称一旦出现就不能改变；类型只能是`function`。

    Args:
        call: 对应`index`的累积状态，原地修改。
        part: 工具调用分片。

    Raises:
        ChatProtocolError: `TOOL_ID_CHANGED`、`TOOL_TYPE_INVALID`或`TOOL_NAME_CHANGED`。
    """
    # 兼容服务可用空字符串表示本分片不再提供 ID；非空身份仍不可漂移。
    if part.id not in (None, ""):
        if call.call_id is not None and call.call_id != part.id:
            raise ChatProtocolError(ChatProtocolReason.TOOL_ID_CHANGED)
        call.call_id = part.id
    if part.type is not None:
        if part.type != "function":
            raise ChatProtocolError(ChatProtocolReason.TOOL_TYPE_INVALID)
        call.type = part.type
    # 空增量不覆盖名称；最终仍须有完整名称，非空名称仍不得漂移。
    if part.function is not None and part.function.name:
        name = usable_tool_name(part.function.name)
        if call.name is not None and call.name != name:
            raise ChatProtocolError(ChatProtocolReason.TOOL_NAME_CHANGED)
        call.name = name


def _build_completions_by_finish_reason(usage: Usage) -> dict[str, ResponseCompleted]:
    """各受支持的`finish_reason`对应的终态事件；`stop`是正常完成。

    Args:
        usage: 响应的完整用量。

    Returns:
        `finish_reason`到终态事件的映射。
    """
    return {
        "stop": ResponseCompleted(usage=usage),
        "tool_calls": ResponseCompleted(finish_reason="tool_calls", usage=usage),
        "length": ResponseCompleted(finish_reason="max_output_tokens", usage=usage),
        "content_filter": ResponseCompleted(finish_reason="content_filter", usage=usage),
    }


def _require_single_open_choice(chunk: ChatCompletionChunk, *, has_finished: bool) -> Choice:
    """返回分片里唯一的choice；它的`index`必须为 0，且之前的分片还没有给出`finish_reason`。

    Args:
        chunk: 当前分片。
        has_finished: 之前的分片是否已经给出`finish_reason`。

    Returns:
        唯一的choice。

    Raises:
        ChatProtocolError: `CHOICE_SHAPE_OR_ORDER_INVALID`。
    """
    if has_finished or len(chunk.choices) != 1 or chunk.choices[0].index != 0:
        raise ChatProtocolError(ChatProtocolReason.CHOICE_SHAPE_OR_ORDER_INVALID)
    return chunk.choices[0]


def _merge_service_tier(
    billing: ResponseBillingMetadata, chunk: ChatCompletionChunk
) -> ResponseBillingMetadata:
    """把分片的`service_tier`合并进计费元数据并返回合并结果；`auto`不是实际档位，按未报告处理。

    Args:
        billing: 已知的计费元数据。
        chunk: 当前分片。

    Returns:
        合并后的计费元数据。

    Raises:
        ChatProtocolError: `BILLING_METADATA_INVALID`，档位与已知的计费元数据冲突。
    """
    try:
        return merge_billing(
            billing, service_tier=None if chunk.service_tier == "auto" else chunk.service_tier
        )
    except ValueError:
        raise ChatProtocolError(ChatProtocolReason.BILLING_METADATA_INVALID) from None


def _finish_reason_for_required_tools(
    finish_reason: str, *, has_tool_calls: bool, tool_choice: Literal["auto", "required"]
) -> str:
    """`tool_choice`为`required`且有工具调用时把`stop`改记为`tool_calls`，其余情况原样返回。

    Args:
        finish_reason: 收到的`finish_reason`。
        has_tool_calls: 是否有工具调用。
        tool_choice: 请求的工具选择。

    Returns:
        改记后的`finish_reason`。
    """
    if finish_reason == "stop" and has_tool_calls and tool_choice == "required":
        # 部分OpenAI兼容端点在遵守required并返回原生调用后仍发送stop。
        return "tool_calls"
    return finish_reason


class ChatStream:
    """一次Chat Completions流式尝试的解析状态；每个尝试新建一个，不跨尝试复用。

    接受的分片协议（任何偏离都以`ChatProtocolError`拒绝，整个尝试作废）：

    1. 第一个分片确定响应ID与模型名，之后每个分片的ID与模型名都必须相同。
    2. 带内容的分片恰好有一个`index`为 0 的choice；它的增量可以带正文、思考内容与工具调用片段。
       工具调用片段按`index`累积，`index`必须小于`budget.max_tool_calls_per_step`。
    3. 某个分片给出`finish_reason`之后，不能再有带choice的分片。
    4. 用量只出现一次，且在`finish_reason`之后：或者是没有choice的单独分片，
    或者随带`finish_reason`的
       最后一个分片一起到达。用量之后不能再有任何分片。
    5. 传输层见到`[DONE]`之后调用`finish`。

    `feed`实时交出正文增量、思考增量、参数进度与用量变化；`finish`交出正文终值、工具调用与终态。
    正文与工具参数的字符数合计超过`budget.max_output_chars`时以`OUTPUT_CHAR_LIMIT_EXCEEDED`拒绝。
    """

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
            request: 本次模型请求，提供每步工具调用数上限、输出字符预算与工具选择。
            names: 线上工具名（发给Provider的别名）到原工具名的映射；不在映射里的调用在`finish`时
                被拒绝。
            parallel: 为真时一次响应可以包含多个工具调用，为假时第二个调用以
                `PARALLEL_TOOL_CALLS_DISABLED`拒绝。
            attempt_id: 用量观测事件所属的模型尝试。
            repair_arguments: 为真时对不合法的工具参数做保留意图的修复，并容忍调用序号空缺。
            implicit_cache: 为真表示端点只报告缓存命中数；此时按“没有缓存创建计费项”计量用量。
        """
        self._request = request
        self._should_repair_arguments = repair_arguments
        self._is_implicit_cache = implicit_cache
        self._tool_names_by_wire_name = names
        self._is_parallel_allowed = parallel
        # 第一个分片给出的响应ID与模型名；之后的分片必须相同。之前为None。
        self._response_id: str | None = None
        self._model: str | None = None
        self._attempt_id = attempt_id
        # 累积的正文；只有一段正文，`content_id`固定为`text`。
        self._text = ""
        # 是否已交出`TextStarted`。
        self._has_text_started = False
        # 正文与工具参数已累计的Unicode字符数，上限是`budget.max_output_chars`。
        self._characters = 0
        # 收到的`finish_reason`；None表示还没有收到。
        self._finish_reason: str | None = None
        # 已接受的用量（Provider报告的Token数）；不为None之后不能再有分片。
        self._response_usage: Usage | None = None
        # 工具调用`index`到累积片段。
        self._calls: dict[int, CallParts] = {}
        self._progress = ArgumentProgress()
        # 已合并的计费元数据（目前只有`service_tier`）。
        self._billing = ResponseBillingMetadata()
        # 当前的用量观测；收到用量之前是空观测。
        self._usage_observation = UsageObservation()
        # 上一次交出的(用量观测, 计费元数据)；相同则不重复交出`ModelUsageObserved`。
        self._last_observed: tuple[UsageObservation, ResponseBillingMetadata] | None = None

    @property
    def tool_call_started(self) -> bool:
        """是否已收到任何工具调用分片；服务端可能把参数攒到写完才发出（ADR 0166），所以不看参数。"""
        return bool(self._calls)

    def feed(self, value: ChatCompletionChunk) -> list[ProviderEvent]:
        """校验并处理一个分片，返回由这个分片产生的Provider事件；没有新事件时返回空列表。

        Args:
            value: SDK交出的分片。

        Returns:
            这个分片产生的Provider事件；没有时为空列表。

        Raises:
            ChatProtocolError: 分片的顺序、身份、形状或大小不符合类文档里的协议。
            ContentRefused: 服务端在分片里给出拒绝说明。
            pydantic.ValidationError: 分片不符合`ChatCompletionChunk`的严格Schema（传输层已按同一
                Schema校验过帧，这里是防御性检查）。
        """
        # 1. 严格重新校验分片，核对响应身份；用量之后不能再有分片。
        chunk = ChatCompletionChunk.model_validate(value.model_dump(warnings="error"), strict=True)
        events = self._check_response_identity(chunk)
        if self._response_usage is not None:
            raise ChatProtocolError(ChatProtocolReason.CHUNK_AFTER_USAGE)
        self._billing = _merge_service_tier(self._billing, chunk)
        # 2. 没有choice的单独用量分片：直接接受用量。
        if chunk.usage is not None and not chunk.choices:
            return [*events, *self._accept_usage(chunk.usage)]
        if chunk.usage is not None and self._finish_reason is not None:
            raise ChatProtocolError(ChatProtocolReason.USAGE_SHAPE_OR_ORDER_INVALID)
        events.extend(self._observe_usage_change())
        # 3. 处理唯一的choice：正文、思考与工具调用片段，并检查输出字符预算。
        choice = _require_single_open_choice(chunk, has_finished=self._finish_reason is not None)
        events.extend(self._append_delta(choice.delta))
        if self._characters > self._request.budget.max_output_chars:
            raise ChatProtocolError(ChatProtocolReason.OUTPUT_CHAR_LIMIT_EXCEEDED)
        if choice.finish_reason is not None:
            self._finish_reason = choice.finish_reason
        # 4. 用量随带`finish_reason`的最后一个分片到达。
        if chunk.usage is not None:
            # 部分兼容端点（如DeepSeek）把用量放在携带finish_reason的末个分片中。
            if choice.finish_reason is None:
                raise ChatProtocolError(ChatProtocolReason.USAGE_SHAPE_OR_ORDER_INVALID)
            events.extend(self._accept_usage(chunk.usage))
        return events

    def _check_response_identity(self, chunk: ChatCompletionChunk) -> list[ProviderEvent]:
        """第一个分片记下响应ID与模型名并交出`ResponseStarted`；之后的分片必须与它们相同。

        Args:
            chunk: 当前分片。

        Returns:
            第一个分片时为`ResponseStarted`，之后为空列表。

        Raises:
            ChatProtocolError: `RESPONSE_IDENTITY_CHANGED`，响应ID或模型名与第一个分片不同。
        """
        if self._response_id is None:
            self._response_id = chunk.id
            self._model = chunk.model
            return [ResponseStarted(response_id=chunk.id)]
        if chunk.id != self._response_id or chunk.model != self._model:
            raise ChatProtocolError(ChatProtocolReason.RESPONSE_IDENTITY_CHANGED)
        return []

    def _append_delta(self, delta: ChoiceDelta) -> list[ProviderEvent]:
        """处理一个增量：依次交出思考增量、正文增量（首段正文前先交出`TextStarted`）
        与工具参数进度。

        Args:
            delta: choice的增量。

        Returns:
            思考增量、正文与参数进度事件。

        Raises:
            ChatProtocolError: 消息类型不受支持（`_require_supported_delta`），或工具调用片段被
                `_append_tool_call_part`拒绝。
            ContentRefused: 增量带有非空的`refusal`。
        """
        _require_supported_delta(delta)
        events = _build_reasoning_events(delta)
        if delta.content:
            self._characters += len(delta.content)
            self._text += delta.content
            if not self._has_text_started:
                self._has_text_started = True
                events.append(TextStarted(content_id="text"))
            events.append(TextDelta(content_id="text", delta=delta.content))
        for part in delta.tool_calls or []:
            events.extend(self._append_tool_call_part(part))
        return events

    def _append_tool_call_part(self, part: ChoiceDeltaToolCall) -> list[ProviderEvent]:
        """把一个工具调用分片合并到对应`index`的累积状态上，并交出参数进度。

        Args:
            part: 工具调用分片。

        Returns:
            参数进度事件。

        Raises:
            ChatProtocolError: `TOOL_INDEX_LIMIT_EXCEEDED`（`index`为负或不小于每步调用数上限）、
                `PARALLEL_TOOL_CALLS_DISABLED`（不允许并行时出现第二个调用），以及`_merge_call_part`
                抛出的身份漂移错误。
        """
        if not 0 <= part.index < self._request.budget.max_tool_calls_per_step:
            raise ChatProtocolError(ChatProtocolReason.TOOL_INDEX_LIMIT_EXCEEDED)
        call = self._calls.setdefault(part.index, CallParts())
        if len(self._calls) > 1 and not self._is_parallel_allowed:
            raise ChatProtocolError(ChatProtocolReason.PARALLEL_TOOL_CALLS_DISABLED)
        _merge_call_part(call, part)
        if part.function is None:
            return []
        # 只有名称、参数为空的首个分片也追加一次：先通告 0 字节与工具名，因为有的服务写完参数才整段
        # 发出（ADR 0166）。
        fragment = part.function.arguments or ""
        self._characters += len(fragment)
        call.arguments += fragment
        return self._progress.add(fragment, self._tool_names_by_wire_name.get(call.name or ""))

    def _accept_usage(self, usage: CompletionUsage) -> list[ProviderEvent]:
        """接受`finish_reason`之后的唯一一次用量，并交出完整的用量观测。

        Args:
            usage: 服务端用量。

        Returns:
            可能的用量观测。

        Raises:
            ChatProtocolError: `USAGE_SHAPE_OR_ORDER_INVALID`（还没有`finish_reason`、计数为负，
                或总数不等于输入加输出）或`USAGE_DETAILS_INVALID`（明细不满足用量合同）。
        """
        if (
            self._finish_reason is None
            or usage.prompt_tokens < 0
            or usage.completion_tokens < 0
            or usage.total_tokens != usage.prompt_tokens + usage.completion_tokens
        ):
            raise ChatProtocolError(ChatProtocolReason.USAGE_SHAPE_OR_ORDER_INVALID)
        self._usage_observation = _complete_usage_observation(
            usage, implicit_cache=self._is_implicit_cache
        )
        self._response_usage = Usage(
            input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens
        )
        return self._observe_usage_change()

    def _observe_usage_change(self) -> list[ProviderEvent]:
        """用量观测或计费元数据与上次交出的不同时交出一条`ModelUsageObserved`，相同时返回空列表。

        Returns:
            零或一条用量观测事件。
        """
        snapshot = (self._usage_observation, self._billing)
        if snapshot == self._last_observed:
            return []
        event = ModelUsageObserved(
            attempt_id=self._attempt_id,
            response_id=self._response_id,
            actual_model=self._model,
            usage=self._usage_observation,
            billing=self._billing if self._billing.observed else None,
        )
        self._last_observed = snapshot
        return [event]

    def finish(self, *, seen_done: bool) -> list[ProviderEvent]:
        """在流结束后交出正文终值、工具调用提案与终态事件。

        步骤：
        1. 要求传输层见到`[DONE]`，且已经收到`finish_reason`与用量。
        2. `tool_choice`为`required`时，以`stop`结束但带工具调用的响应改记为`tool_calls`。
        3. 以`length`结束且有工具调用时，按`_resolve_output_limit`把截断的调用拒绝并改记为
           `tool_calls`（终态的`tool_call_truncated`为真）。
        4. `stop`与`tool_calls`必须与是否有工具调用一致，一致时交出整组调用。

        Args:
            seen_done: 传输层是否见到`[DONE]`终结符。

        Returns:
            正文终值、工具调用与终态事件。

        Raises:
            ChatProtocolError: `COMPLETION_INCOMPLETE`（流没有完整结束）、
                `FINISH_REASON_UNSUPPORTED`、`FINISH_TOOL_MISMATCH`，或工具调用组畸形时
                `_complete_calls`抛出的错误。
        """
        # 第 1 步：流必须完整结束。
        if not seen_done or self._finish_reason is None or self._response_usage is None:
            raise ChatProtocolError(ChatProtocolReason.COMPLETION_INCOMPLETE)
        events: list[ProviderEvent] = []
        if self._has_text_started:
            events.append(TextCompleted(content_id="text", text=self._text))
        # 第 2、3 步：按工具选择与截断情况改记结束原因；`cut_off_calls`是截断时已形成的调用组。
        finish_reason, cut_off_calls = _resolve_output_limit(
            _finish_reason_for_required_tools(
                self._finish_reason,
                has_tool_calls=bool(self._calls),
                tool_choice=self._request.tool_choice,
            ),
            self._calls,
            self._tool_names_by_wire_name,
            self._should_repair_arguments,
        )
        events.extend(cut_off_calls)
        completions = _build_completions_by_finish_reason(self._response_usage)
        if finish_reason not in completions:
            raise ChatProtocolError(ChatProtocolReason.FINISH_REASON_UNSUPPORTED)
        # 第 4 步：正常结束时结束原因必须与是否有工具调用一致。
        if finish_reason in {"stop", "tool_calls"} and not cut_off_calls:
            if bool(self._calls) != (finish_reason == "tool_calls"):
                raise ChatProtocolError(ChatProtocolReason.FINISH_TOOL_MISMATCH)
            events.extend(
                _complete_calls(
                    self._calls,
                    self._tool_names_by_wire_name,
                    repair_arguments=self._should_repair_arguments,
                )
            )
        is_tool_call_truncated = any(isinstance(event, ToolCallRejected) for event in cut_off_calls)
        completed = completions[finish_reason]
        events.append(completed.model_copy(update={"tool_call_truncated": is_tool_call_truncated}))
        return events


class ContentRefused(Exception):
    """服务端以refusal拒绝生成；适配器映射为content_policy失败。

    `ChatStream`在增量带非空`refusal`时抛出，不携带拒绝说明的原文。
    """

    pass
