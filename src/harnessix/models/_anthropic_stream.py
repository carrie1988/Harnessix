"""Anthropic Messages流的状态机：逐个校验事件的顺序与形状，转换为Provider中立事件。

正文增量实时交出；正文终值、工具调用提案与终态只在message_stop之后由`finish`一次交出。用量是累计值，
只增不减，四项计数齐全才算完整。引用、服务器工具、推理块等未开启的能力一律按协议错误处理。

不负责：HTTP与SSE帧的校验（`_anthropic_http`）、重试与错误分类（`anthropic`）。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from anthropic.types import (
    InputJSONDelta,
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    RawContentBlockStopEvent,
    RawMessageDeltaEvent,
    RawMessageStartEvent,
    RawMessageStopEvent,
    RawMessageStreamEvent,
    TextBlock,
    ToolUseBlock,
)
from anthropic.types import (
    TextDelta as AnthropicTextDelta,
)
from pydantic import TypeAdapter

from harnessix.domain.billing import ResponseBillingMetadata
from harnessix.domain.usage import ModelUsageObserved, UsageObservation
from harnessix.models._billing import merge_billing
from harnessix.models._bounded_http import InvalidWireData
from harnessix.models._json import json_object_or_none
from harnessix.models._progress import ArgumentProgress
from harnessix.models._tool_names import usable_tool_name
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ResponseCompleted,
    ResponseFailed,
    ResponseStarted,
    TextCompleted,
    TextDelta,
    TextStarted,
    ToolCallCompleted,
    ToolCallRejected,
)
from harnessix.thread.models import Usage

# SDK流事件联合类型的校验器；构造一次，供`validate_event`复用。
_STREAM_EVENT_ADAPTER: TypeAdapter[RawMessageStreamEvent] = TypeAdapter(RawMessageStreamEvent)
# 服务端用量的四项计数。输入Token是除`output_tokens`外三项之和；只有四项都出现过，用量才算完整。
_USAGE_COUNT_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
# 一次响应最多接受 128 个内容块，第 129 个块以`InvalidWireData`拒绝；
# 每个块的正文与参数都留在内存里，直到`finish`交出。
_MAX_CONTENT_BLOCK_COUNT = 128
# 工具调用ID最多 256 个字符；为空或更长时以`InvalidWireData`拒绝。
_MAX_CALL_ID_CHARS = 256
# 必须与“响应里是否有工具调用”一致的`stop_reason`：`tool_use`要求至少一个调用，`end_turn`与
# `stop_sequence`要求没有调用。
_TOOL_CONSISTENT_STOP_REASONS = frozenset({"end_turn", "stop_sequence", "tool_use"})


def validate_event(value: object) -> RawMessageStreamEvent:
    """按SDK的流事件类型严格校验一个原始事件，不做类型转换（例如`bool`不能当作`int`）。

    Args:
        value: SDK事件转成的普通对象。

    Returns:
        校验后的流事件。

    Raises:
        pydantic.ValidationError: 值不符合任何一种流事件类型。
    """
    return _STREAM_EVENT_ADAPTER.validate_python(value, strict=True)


@dataclass
class Block:
    """一个内容块的累积状态：正文，或工具调用的ID、名称与参数片段。

    `AnthropicStream`在`content_block_start`时创建，随`content_block_delta`追加内容，在
    `content_block_stop`时关闭。

    Attributes:
        type: 块类型，`text`（正文）或`tool_use`（工具调用）。
        text: 正文块累积的正文；工具块为空串。
        call_id: 工具块的调用ID；正文块为空串。
        name: 工具块的线上工具名，超长名称已换成空串占位（`usable_tool_name`）；正文块为空串。
        arguments: 工具块累积的参数JSON文本片段；没有任何片段时为空串（按空对象处理）。
        closed: 是否已收到`content_block_stop`。
    """

    type: str
    text: str = ""
    call_id: str = ""
    name: str = ""
    arguments: str = ""
    closed: bool = False


class AnthropicStream:
    """一次Anthropic流式尝试的解析状态；每个尝试新建一个，不跨尝试复用。

    接受的事件协议（任何偏离都以`InvalidWireData`拒绝，整个尝试作废）：

    1. `message_start`恰好出现一次，且是第一个事件：消息是空的、尚未结束的`assistant`消息，
       带初始用量。
    2. 内容块的`index`从 0 起连续编号，最多`_MAX_CONTENT_BLOCK_COUNT`个，只接受正文块与工具调用块。
       每个块先收到零个或多个与块类型匹配的`content_block_delta`，再以`content_block_stop`关闭。
    3. `message_delta`只能在所有块关闭之后到达，可以出现多次（每次累计更新用量），但`stop_reason`
       只能给出一次；第一个`message_delta`到达之后，不能再开始新块，也不能再追加块内容。
    4. `message_stop`要求之前已有带`stop_reason`的`message_delta`；`message_stop`之后
       不能再有任何事件。

    `feed`实时交出正文增量、参数进度与用量变化；`finish`在`message_stop`之后交出正文终值、工具调用
    与终态。正文与工具参数的字符数合计超过请求的`budget.max_output_chars`时，
    以`InvalidWireData`拒绝。
    """

    def __init__(
        self, request: ModelRequest, names: dict[str, str], *, parallel: bool, attempt_id: UUID
    ) -> None:
        """为一次尝试建立空的解析状态。

        Args:
            request: 本次模型请求，提供每步工具调用数上限与输出字符预算。
            names: 线上工具名（发给Provider的别名）到原工具名的映射；不在映射里的调用
                在`finish`时被拒绝。
            parallel: 为真时一次响应可以包含多个工具调用，为假时第二个调用以`InvalidWireData`拒绝。
            attempt_id: 用量观测事件所属的模型尝试。
        """
        self._request = request
        self._tool_names_by_wire_name = names
        self._is_parallel_allowed = parallel
        # 是否已收到`message_start`。
        self._has_started = False
        # 是否已收到`message_stop`；为真之后任何事件都被拒绝。
        self._has_stopped = False
        # 是否已收到过`message_delta`；为真之后不能再开始或追加内容块。
        self._has_message_delta = False
        # `message_delta`给出的唯一结束原因；None表示还没有给出。
        self._stop_reason: str | None = None
        # 内容块序号到累积状态，按序号从 0 起连续。
        self._blocks: dict[int, Block] = {}
        # 用量快照里已出现过的累计计数（Provider报告的Token数），键见`_USAGE_COUNT_KEYS`，另可有
        # `reasoning_output_tokens`。
        self._usage_counts: dict[str, int] = {}
        # 正文与工具参数已累计的Unicode字符数，上限是`budget.max_output_chars`。
        self._characters = 0
        # 已出现的工具调用ID，用于拒绝重复ID并计数。
        self._call_ids: set[str] = set()
        self._progress = ArgumentProgress()
        self._attempt_id = attempt_id
        # `message_start`给出的响应ID与实际模型名；之前为None。
        self._response_id: str | None = None
        self._model: str | None = None
        # 当前的用量观测；`message_stop`时四项计数齐全才标为`complete`。
        self._usage = UsageObservation()
        # 当前的计费元数据。
        self._billing = ResponseBillingMetadata()
        # 上一次交出的(用量观测, 计费元数据)；相同则不重复交出`ModelUsageObserved`。
        self._last_observed: tuple[UsageObservation, ResponseBillingMetadata] | None = None

    @property
    def tool_call_started(self) -> bool:
        """是否已经开始过工具调用块；服务端可能把参数攒到写完才发出（ADR 0166），所以不看参数。"""
        return bool(self._call_ids) or any(b.type == "tool_use" for b in self._blocks.values())

    def feed(self, value: RawMessageStreamEvent) -> list[ProviderEvent]:
        """校验并处理一个流事件，返回由这个事件产生的Provider事件；没有新事件时返回空列表。

        事件顺序见类文档：`message_start` → 各内容块的start/delta/stop → `message_delta` →
        `message_stop`。

        Args:
            value: SDK交出的流事件。

        Returns:
            这个事件产生的Provider事件；没有时为空列表。

        Raises:
            InvalidWireData: 事件的顺序、形状、用量或大小不符合协议。
            pydantic.ValidationError: 事件不符合SDK的流事件类型（`validate_event`）。
            ValueError: 用量或计费元数据违反后继规则（`merge_billing`、`validate_successor`）。
        """
        # 先按SDK类型严格校验，再按事件类型分派；`message_start`之前只接受`message_start`。
        event = validate_event(value.model_dump(warnings="error"))
        if self._has_stopped:
            raise InvalidWireData("消息终态之后出现额外事件")
        if isinstance(event, RawMessageStartEvent):
            return self._start_message(event)
        if not self._has_started:
            raise InvalidWireData("消息尚未开始")
        if isinstance(event, RawContentBlockStartEvent):
            return self._start_block(event)
        if isinstance(event, RawContentBlockStopEvent):
            self._require_open_block(event.index).closed = True
            return []
        if isinstance(event, RawContentBlockDeltaEvent):
            return self._append_block_delta(event)
        if isinstance(event, RawMessageDeltaEvent):
            return self._apply_message_delta(event)
        if isinstance(event, RawMessageStopEvent):
            return self._stop_message()
        raise InvalidWireData("不支持的流事件")

    def _start_message(self, event: RawMessageStartEvent) -> list[ProviderEvent]:
        """处理`message_start`：只能出现一次，消息必须是空的、尚未结束的`assistant`消息。

        Args:
            event: `message_start`事件。

        Returns:
            `ResponseStarted`与可能的用量观测。

        Raises:
            InvalidWireData: 重复的`message_start`，消息不是空的、尚未结束的`assistant`消息，或初始
                用量无效（见`_update_counts`）。
            ValueError: 初始用量或计费元数据违反后继规则（见`_update_counts`）。
        """
        message = event.message
        if (
            self._has_started
            or message.role != "assistant"
            or message.content
            or message.stop_reason is not None
        ):
            raise InvalidWireData("消息起始状态无效")
        self._has_started = True
        self._response_id, self._model = message.id, message.model
        self._update_counts(message.usage.model_dump())
        return [ResponseStarted(response_id=message.id), *self._observe_usage_change()]

    def _start_block(self, event: RawContentBlockStartEvent) -> list[ProviderEvent]:
        """处理`content_block_start`：块按`index`连续编号且在`message_delta`之前开始，
        只接受正文与工具调用。

        Args:
            event: `content_block_start`事件。

        Returns:
            块开始产生的事件。

        Raises:
            InvalidWireData: `message_delta`已到达、序号不连续、块数已达`_MAX_CONTENT_BLOCK_COUNT`、
                块类型不是正文或工具调用，以及两种块各自的拒绝条件。
        """
        if (
            self._has_message_delta
            or event.index != len(self._blocks)
            or len(self._blocks) >= _MAX_CONTENT_BLOCK_COUNT
        ):
            raise InvalidWireData("Block 起始 index 或顺序无效")
        content = event.content_block
        if isinstance(content, TextBlock):
            return self._start_text_block(event.index, content)
        if isinstance(content, ToolUseBlock):
            return self._start_tool_block(event.index, content)
        raise InvalidWireData("不支持的内容 Block；不丢弃私有签名或推理后继续")

    def _start_text_block(self, index: int, content: TextBlock) -> list[ProviderEvent]:
        """开始正文块：带Citations时以`InvalidWireData`拒绝（本适配器不开启Citations）；
        起始块自带的文字立即作为增量交出。

        Args:
            index: 块序号。
            content: 正文块。

        Returns:
            `TextStarted`与可能的首段增量。

        Raises:
            InvalidWireData: 块带Citations，或起始正文使累计字符数超过预算。
        """
        if content.citations:
            raise InvalidWireData("未开启 Citations")
        self._blocks[index] = Block(type="text", text=content.text)
        self._add_characters(len(content.text))
        events: list[ProviderEvent] = [TextStarted(content_id=str(index))]
        if content.text:
            events.append(TextDelta(content_id=str(index), delta=content.text))
        return events

    def _start_tool_block(self, index: int, content: ToolUseBlock) -> list[ProviderEvent]:
        """开始工具调用块。

        以`InvalidWireData`拒绝的情况：调用ID为空、超过`_MAX_CALL_ID_CHARS`或与已有调用重复；起始块
        预置了输入、属于服务器工具集或不是直接调用；调用数超过`budget.max_tool_calls_per_step`，或
        `parallel`为假时出现第二个调用。

        Args:
            index: 块序号。
            content: 工具调用块。

        Returns:
            参数进度事件（工具调用开始时先报 0 字节与工具名）。

        Raises:
            InvalidWireData: 见上文列出的情况。
        """
        if (
            not content.id
            or len(content.id) > _MAX_CALL_ID_CHARS
            or content.id in self._call_ids
            or content.input
            or content.toolset_name is not None
            or (content.caller is not None and content.caller.type != "direct")
        ):
            raise InvalidWireData("工具 Block 身份或能力无效")
        self._call_ids.add(content.id)
        exceeds_step_budget = len(self._call_ids) > self._request.budget.max_tool_calls_per_step
        exceeds_parallel_capability = not self._is_parallel_allowed and len(self._call_ids) > 1
        if exceeds_step_budget or exceeds_parallel_capability:
            raise InvalidWireData("工具数量超过能力或预算")
        # 名称为空或超长的调用不在这里失败：结束时只拒绝这一次调用（ADR 0157）。
        name = usable_tool_name(content.name)
        self._blocks[index] = Block(type="tool_use", call_id=content.id, name=name)
        return self._progress.add("", self._tool_names_by_wire_name.get(name))

    def _require_open_block(self, index: int) -> Block:
        """返回`index`对应的开放块。

        块未开始、已关闭或`message_delta`已到达时以`InvalidWireData`拒绝。

        Args:
            index: 块序号。

        Returns:
            开放的块。

        Raises:
            InvalidWireData: 块未开始、已关闭，或`message_delta`已到达。
        """
        block = self._blocks.get(index)
        if self._has_message_delta or block is None or block.closed:
            raise InvalidWireData("Block 未开始、已关闭或顺序无效")
        return block

    def _append_block_delta(self, event: RawContentBlockDeltaEvent) -> list[ProviderEvent]:
        """把`content_block_delta`追加到开放块：正文增量实时交出，参数片段只交出进度事件。

        增量类型必须与块类型匹配（正文块只收`text_delta`，工具块只收`input_json_delta`），否则以
        `InvalidWireData`拒绝。

        Args:
            event: `content_block_delta`事件。

        Returns:
            正文增量或参数进度事件。

        Raises:
            InvalidWireData: 块不是开放状态、增量类型与块类型不匹配，或累计字符数超过预算。
        """
        block = self._require_open_block(event.index)
        delta = event.delta
        if isinstance(delta, AnthropicTextDelta) and block.type == "text":
            self._add_characters(len(delta.text))
            block.text += delta.text
            return [TextDelta(content_id=str(event.index), delta=delta.text)]
        if isinstance(delta, InputJSONDelta) and block.type == "tool_use":
            self._add_characters(len(delta.partial_json))
            block.arguments += delta.partial_json
            return self._progress.add(
                delta.partial_json, self._tool_names_by_wire_name.get(block.name)
            )
        raise InvalidWireData("Delta 与内容 Block 不匹配")

    def _apply_message_delta(self, event: RawMessageDeltaEvent) -> list[ProviderEvent]:
        """处理`message_delta`：要求所有块已关闭且没有服务器工具容器，
        记下唯一的`stop_reason`并合并用量。

        Args:
            event: `message_delta`事件。

        Returns:
            可能的用量观测。

        Raises:
            InvalidWireData: 还有块未关闭、带服务器工具容器、重复给出`stop_reason`，或用量无效。
            ValueError: 用量或计费元数据违反后继规则（见`_update_counts`）。
        """
        if any(not block.closed for block in self._blocks.values()):
            raise InvalidWireData("消息 Delta 到达时 Block 尚未关闭")
        if event.delta.container is not None:
            raise InvalidWireData("未开启服务器工具容器")
        if event.delta.stop_reason is not None:
            if self._stop_reason is not None:
                raise InvalidWireData("重复结束原因")
            self._stop_reason = event.delta.stop_reason
        self._has_message_delta = True
        self._update_counts(event.usage.model_dump())
        return self._observe_usage_change()

    def _stop_message(self) -> list[ProviderEvent]:
        """处理`message_stop`：之前必须有带`stop_reason`的`message_delta`；
        四项计数齐全时用量标为`complete`。

        Returns:
            可能的用量观测。

        Raises:
            InvalidWireData: 之前没有`message_delta`，或没有给出`stop_reason`。
        """
        if not self._has_message_delta or self._stop_reason is None:
            raise InvalidWireData("消息结束缺少终态原因或最终 Usage")
        self._has_stopped = True
        if all(key in self._usage_counts for key in _USAGE_COUNT_KEYS):
            self._usage = self._usage.model_copy(update={"completeness": "complete"})
        return self._observe_usage_change()

    def _update_counts(self, values: dict[str, object]) -> None:
        """合并一次用量快照与计费元数据：计数只增不减，四项计数齐全时才给出输入Token。

        以`InvalidWireData`拒绝：计数不是整数或比已知值小、服务器工具有计费；用量或计费元数据违反
        各自的后继规则时，`validate_successor`与`validate_usage`抛出的错误原样传出。全部校验通过后才
        一起写回计数、用量与计费元数据，任何一项失败时三者都保持原值。

        Args:
            values: SDK用量对象转成的字典。

        Raises:
            InvalidWireData: 计数不是整数或比已知值小，或服务器工具有计费。
            ValueError: 计费元数据冲突（`merge_billing`），或用量、计费元数据违反后继规则。
        """
        counts = _merge_usage_counts(self._usage_counts, values)
        server_tool_use = values.get("server_tool_use")
        if isinstance(server_tool_use, dict) and any(server_tool_use.values()):
            raise InvalidWireData("未开启服务器工具计费")
        usage = _build_partial_usage(counts)
        usage.validate_successor(self._usage)
        billing = merge_billing(
            self._billing,
            service_tier=values.get("service_tier"),
            inference_geo=values.get("inference_geo"),
            cache_creation=values.get("cache_creation"),
        )
        billing.validate_usage(usage)
        self._usage_counts, self._usage, self._billing = counts, usage, billing

    def _observe_usage_change(self) -> list[ProviderEvent]:
        """用量或计费元数据与上次交出的不同时交出一条`ModelUsageObserved`，相同时返回空列表。

        Returns:
            零或一条用量观测事件。
        """
        snapshot = (self._usage, self._billing)
        if snapshot == self._last_observed:
            return []
        event = ModelUsageObserved(
            attempt_id=self._attempt_id,
            response_id=self._response_id,
            actual_model=self._model,
            usage=self._usage,
            billing=self._billing if self._billing.observed else None,
        )
        self._last_observed = snapshot
        return [event]

    def _add_characters(self, count: int) -> None:
        """累计正文与工具参数的字符数；
        累计值超过请求的`budget.max_output_chars`时以`InvalidWireData`拒绝。

        Args:
            count: 新增的Unicode字符数。

        Raises:
            InvalidWireData: 累计值超过`budget.max_output_chars`。
        """
        self._characters += count
        if self._characters > self._request.budget.max_output_chars:
            raise InvalidWireData("文本或工具参数超过大小预算")

    def finish(self) -> list[ProviderEvent]:
        """在`message_stop`之后交出正文终值、工具调用提案与终态事件。

        `stop_reason`为`model_context_window_exceeded`时只交出`context_overflow`失败；`end_turn`、
        `stop_sequence`与`tool_use`必须与是否有工具调用一致。只有以`tool_use`结束时才交出工具调用，
        其他结束原因下的工具块被丢弃。

        Returns:
            正文终值、工具调用与终态事件；溢出时只有失败事件。

        Raises:
            InvalidWireData: 流没有正常结束、用量不完整、结束原因未知或与工具调用不一致。
        """
        if not self._has_stopped or any(key not in self._usage_counts for key in _USAGE_COUNT_KEYS):
            raise InvalidWireData("缺少 message_stop 或无法确定完整 Usage")
        usage = Usage(
            input_tokens=_total_input_tokens(self._usage_counts),
            output_tokens=self._usage_counts["output_tokens"],
        )
        if self._stop_reason == "model_context_window_exceeded":
            return [ResponseFailed(code="context_overflow")]
        completions = _build_completions_by_stop_reason(usage)
        if self._stop_reason not in completions:
            raise InvalidWireData("未知 Stop Reason")
        if self._stop_reason in _TOOL_CONSISTENT_STOP_REASONS:
            has_tool_calls = bool(self._call_ids)
            if has_tool_calls != (self._stop_reason == "tool_use"):
                raise InvalidWireData("结束原因与工具调用不匹配")
        return [*self._build_final_content_events(), completions[self._stop_reason]]

    def _build_final_content_events(self) -> list[ProviderEvent]:
        """按块顺序交出正文终值；以`tool_use`结束时同时交出每个工具调用的提案或拒绝。

        Returns:
            正文终值与工具调用事件，按块顺序。
        """
        events: list[ProviderEvent] = []
        for index, block in self._blocks.items():
            if block.type == "text":
                events.append(TextCompleted(content_id=str(index), text=block.text))
            elif self._stop_reason == "tool_use":
                events.append(_build_tool_call_outcome(block, self._tool_names_by_wire_name))
        return events


def _build_completions_by_stop_reason(usage: Usage) -> dict[str, ResponseCompleted]:
    """各已知`stop_reason`对应的终态事件；`end_turn`与`stop_sequence`是正常完成，
    `pause_turn`记为`unknown`。

    Args:
        usage: 响应的完整用量。

    Returns:
        `stop_reason`到终态事件的映射。
    """
    return {
        "end_turn": ResponseCompleted(usage=usage),
        "stop_sequence": ResponseCompleted(usage=usage),
        "tool_use": ResponseCompleted(finish_reason="tool_calls", usage=usage),
        "max_tokens": ResponseCompleted(finish_reason="max_output_tokens", usage=usage),
        "refusal": ResponseCompleted(finish_reason="content_filter", usage=usage),
        "pause_turn": ResponseCompleted(finish_reason="unknown", usage=usage),
    }


def _build_partial_usage(counts: dict[str, int]) -> UsageObservation:
    """由累计计数构造`partial`用量观测；四项计数齐全时才算出输入Token，否则输入Token为None。

    Args:
        counts: 累计计数。

    Returns:
        `partial`用量观测。
    """
    has_all_counts = all(key in counts for key in _USAGE_COUNT_KEYS)
    input_tokens = _total_input_tokens(counts) if has_all_counts else None
    return UsageObservation(
        completeness="partial",
        input_tokens=input_tokens,
        output_tokens=counts.get("output_tokens"),
        uncached_input_tokens=counts.get("input_tokens"),
        cache_read_input_tokens=counts.get("cache_read_input_tokens"),
        cache_creation_input_tokens=counts.get("cache_creation_input_tokens"),
        reasoning_output_tokens=counts.get("reasoning_output_tokens"),
    )


def _merge_usage_counts(known: dict[str, int], values: dict[str, object]) -> dict[str, int]:
    """把用量快照`values`里出现的计数合并到已知的累计计数`known`上，返回合并结果，不修改`known`。

    快照可以省略某项计数；出现的计数必须是不小于已知值的整数（累计值只增不减），否则以
    `InvalidWireData`拒绝。推理Token取自`output_tokens_details.thinking_tokens`。

    Args:
        known: 已知的累计计数。
        values: 新的用量快照。

    Returns:
        合并后的计数。

    Raises:
        InvalidWireData: 出现的计数不是整数，或小于已知值。
    """
    merged = dict(known)
    details = values.get("output_tokens_details")
    reported = {key: values.get(key) for key in _USAGE_COUNT_KEYS}
    if isinstance(details, dict):
        reported["reasoning_output_tokens"] = details.get("thinking_tokens")
    for key, value in reported.items():
        if value is None:
            continue
        if type(value) is not int or value < known.get(key, 0):
            raise InvalidWireData("Usage 非整数、负数或累计回退")
        merged[key] = value
    return merged


def _total_input_tokens(counts: dict[str, int]) -> int:
    """输入Token总数 = 未缓存输入 + 缓存写入 + 缓存读取。

    即四项计数里除`output_tokens`外三项之和。

    Args:
        counts: 四项计数齐全的累计计数。

    Returns:
        输入Token总数，Provider报告的Token数。
    """
    return sum(counts[key] for key in _USAGE_COUNT_KEYS if key != "output_tokens")


def _build_tool_call_outcome(
    block: Block, tool_names_by_wire_name: dict[str, str]
) -> ToolCallCompleted | ToolCallRejected:
    """按当前工具目录与严格JSON把一次调用分为提案或拒绝。

    工具名不在目录里、或参数不是JSON对象时，只拒绝这一次调用（拒绝没有效果），整个响应仍然有效。

    Args:
        block: 已关闭的工具调用块。
        tool_names_by_wire_name: 线上别名到原工具名的映射。

    Returns:
        调用提案或拒绝。
    """
    if block.name not in tool_names_by_wire_name:
        return ToolCallRejected(call_id=block.call_id, argument_chars=len(block.arguments))
    # 无 Delta 的空输入使用起始块明确提供的 {}，不是修复截断 JSON。
    arguments = json_object_or_none(block.arguments) if block.arguments else {}
    if arguments is None:
        return ToolCallRejected(
            call_id=block.call_id,
            reason="invalid_arguments_json",
            argument_chars=len(block.arguments),
        )
    return ToolCallCompleted(
        call_id=block.call_id,
        tool=tool_names_by_wire_name[block.name],
        arguments=arguments,
    )
