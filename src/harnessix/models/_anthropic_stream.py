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

_EVENT: TypeAdapter[RawMessageStreamEvent] = TypeAdapter(RawMessageStreamEvent)
# 服务端用量的四项计数：输入Token是除output_tokens外三项之和，四项都出现才算用量完整。
_COUNTS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def validate_event(value: object) -> RawMessageStreamEvent:
    """按SDK的流事件类型严格校验一个原始事件，不做类型转换（例如bool不能当作int）。"""
    return _EVENT.validate_python(value, strict=True)


@dataclass
class Block:
    """一个内容块的累积状态：正文，或工具调用的ID、名称与参数片段。"""

    type: str
    text: str = ""
    call_id: str = ""
    name: str = ""
    arguments: str = ""
    closed: bool = False


class AnthropicStream:
    """一次Anthropic流式尝试的解析状态；每个尝试新建一个，不跨尝试复用。"""

    def __init__(
        self, request: ModelRequest, names: dict[str, str], *, parallel: bool, attempt_id: UUID
    ) -> None:
        """Args:
        request: 本次模型请求，提供工具调用数与输出字符预算。
        names: 线上别名到原工具名的映射。
        parallel: 是否允许一次响应包含多个工具调用。
        attempt_id: 用量观测所属的尝试。
        """
        self._request = request
        self._names = names
        self._parallel = parallel
        self._started = False
        self._stopped = False
        self._delta_seen = False
        self._finish: str | None = None
        self._blocks: dict[int, Block] = {}
        self._counts: dict[str, int] = {}
        self._characters = 0
        self._call_ids: set[str] = set()
        self._progress = ArgumentProgress()
        self._attempt_id = attempt_id
        self._response_id: str | None = None
        self._model: str | None = None
        self._usage = UsageObservation()
        self._billing = ResponseBillingMetadata()
        self._last_observed: tuple[UsageObservation, ResponseBillingMetadata] | None = None

    @property
    def tool_call_started(self) -> bool:
        """已开始工具调用块；参数可能在服务端攒到写完才发出（ADR 0166）。"""
        return bool(self._call_ids) or any(b.type == "tool_use" for b in self._blocks.values())

    def feed(self, value: RawMessageStreamEvent) -> list[ProviderEvent]:
        """校验并处理一个流事件，返回由它产生的Provider事件（可以为空）。

        Raises:
            InvalidWireData: 事件的顺序、形状、用量或大小不符合协议。
        """
        event = validate_event(value.model_dump(warnings="error"))
        if self._stopped:
            raise InvalidWireData("消息终态之后出现额外事件")
        if isinstance(event, RawMessageStartEvent):
            message = event.message
            if (
                self._started
                or message.role != "assistant"
                or message.content
                or message.stop_reason is not None
            ):
                raise InvalidWireData("消息起始状态无效")
            self._started = True
            self._response_id, self._model = message.id, message.model
            self._update_counts(message.usage.model_dump())
            return [ResponseStarted(response_id=message.id), *self._observe()]
        if not self._started:
            raise InvalidWireData("消息尚未开始")
        if isinstance(event, RawContentBlockStartEvent):
            if self._delta_seen or event.index != len(self._blocks) or len(self._blocks) >= 128:
                raise InvalidWireData("Block 起始 index 或顺序无效")
            content = event.content_block
            if isinstance(content, TextBlock):
                if content.citations:
                    raise InvalidWireData("未开启 Citations")
                self._blocks[event.index] = Block(type="text", text=content.text)
                self._add_characters(len(content.text))
                events: list[ProviderEvent] = [TextStarted(content_id=str(event.index))]
                if content.text:
                    events.append(TextDelta(content_id=str(event.index), delta=content.text))
                return events
            if isinstance(content, ToolUseBlock):
                if (
                    not content.id
                    or len(content.id) > 256
                    or content.id in self._call_ids
                    or content.input
                    or content.toolset_name is not None
                    or (content.caller is not None and content.caller.type != "direct")
                ):
                    raise InvalidWireData("工具 Block 身份或能力无效")
                self._call_ids.add(content.id)
                if len(self._call_ids) > self._request.budget.max_tool_calls_per_step or (
                    not self._parallel and len(self._call_ids) > 1
                ):
                    raise InvalidWireData("工具数量超过能力或预算")
                # 名称为空或超长的调用不在这里失败：结束时只拒绝这一次调用（ADR 0157）。
                name = usable_tool_name(content.name)
                self._blocks[event.index] = Block(type="tool_use", call_id=content.id, name=name)
                return self._progress.add("", self._names.get(name))
            raise InvalidWireData("不支持的内容 Block；不丢弃私有签名或推理后继续")
        if isinstance(event, RawContentBlockDeltaEvent | RawContentBlockStopEvent):
            block = self._blocks.get(event.index)
            if self._delta_seen or block is None or block.closed:
                raise InvalidWireData("Block 未开始、已关闭或顺序无效")
            if isinstance(event, RawContentBlockStopEvent):
                block.closed = True
                return []
            if isinstance(event.delta, AnthropicTextDelta) and block.type == "text":
                self._add_characters(len(event.delta.text))
                block.text += event.delta.text
                return [TextDelta(content_id=str(event.index), delta=event.delta.text)]
            if isinstance(event.delta, InputJSONDelta) and block.type == "tool_use":
                self._add_characters(len(event.delta.partial_json))
                block.arguments += event.delta.partial_json
                return self._progress.add(event.delta.partial_json, self._names.get(block.name))
            raise InvalidWireData("Delta 与内容 Block 不匹配")
        if isinstance(event, RawMessageDeltaEvent):
            if any(not block.closed for block in self._blocks.values()):
                raise InvalidWireData("消息 Delta 到达时 Block 尚未关闭")
            if event.delta.container is not None:
                raise InvalidWireData("未开启服务器工具容器")
            if event.delta.stop_reason is not None:
                if self._finish is not None:
                    raise InvalidWireData("重复结束原因")
                self._finish = event.delta.stop_reason
            self._delta_seen = True
            self._update_counts(event.usage.model_dump())
            return self._observe()
        if isinstance(event, RawMessageStopEvent):
            if not self._delta_seen or self._finish is None:
                raise InvalidWireData("消息结束缺少终态原因或最终 Usage")
            self._stopped = True
            if all(key in self._counts for key in _COUNTS):
                self._usage = self._usage.model_copy(update={"completeness": "complete"})
            return self._observe()
        raise InvalidWireData("不支持的流事件")

    def _update_counts(self, values: dict[str, object]) -> None:
        """合并一次用量快照与计费元数据：计数只增不减，输入Token要四项齐全才给出。"""
        candidate = dict(self._counts)
        details = values.get("output_tokens_details")
        fields = {key: values.get(key) for key in _COUNTS}
        if isinstance(details, dict):
            fields["reasoning_output_tokens"] = details.get("thinking_tokens")
        for key, value in fields.items():
            if value is None:
                continue
            if type(value) is not int or value < self._counts.get(key, 0):
                raise InvalidWireData("Usage 非整数、负数或累计回退")
            candidate[key] = value
        server = values.get("server_tool_use")
        if isinstance(server, dict) and any(server.values()):
            raise InvalidWireData("未开启服务器工具计费")
        usage = UsageObservation(
            completeness="partial",
            input_tokens=sum(candidate[key] for key in _COUNTS if key != "output_tokens")
            if all(key in candidate for key in _COUNTS)
            else None,
            output_tokens=candidate.get("output_tokens"),
            uncached_input_tokens=candidate.get("input_tokens"),
            cache_read_input_tokens=candidate.get("cache_read_input_tokens"),
            cache_creation_input_tokens=candidate.get("cache_creation_input_tokens"),
            reasoning_output_tokens=candidate.get("reasoning_output_tokens"),
        )
        usage.validate_successor(self._usage)
        billing = merge_billing(
            self._billing,
            service_tier=values.get("service_tier"),
            inference_geo=values.get("inference_geo"),
            cache_creation=values.get("cache_creation"),
        )
        billing.validate_usage(usage)
        self._counts, self._usage, self._billing = candidate, usage, billing

    def _observe(self) -> list[ProviderEvent]:
        """用量或计费元数据有变化时交出一条ModelUsageObserved。"""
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
        self._characters += count
        if self._characters > self._request.budget.max_output_chars:
            raise InvalidWireData("文本或工具参数超过大小预算")

    def finish(self) -> list[ProviderEvent]:
        """在message_stop之后交出正文终值、工具调用提案与终态事件。

        model_context_window_exceeded映射为context_overflow失败；end_turn、stop_sequence与tool_use必须与
        是否有工具调用一致。只有tool_use结束时才交出工具调用。

        Raises:
            InvalidWireData: 流没有正常结束、用量不完整、结束原因未知或与工具调用不一致。
        """
        if not self._stopped or any(key not in self._counts for key in _COUNTS):
            raise InvalidWireData("缺少 message_stop 或无法确定完整 Usage")
        usage = Usage(
            input_tokens=sum(self._counts[key] for key in _COUNTS if key != "output_tokens"),
            output_tokens=self._counts["output_tokens"],
        )
        if self._finish == "model_context_window_exceeded":
            return [ResponseFailed(code="context_overflow")]
        reasons = {
            "end_turn": ResponseCompleted(usage=usage),
            "stop_sequence": ResponseCompleted(usage=usage),
            "tool_use": ResponseCompleted(finish_reason="tool_calls", usage=usage),
            "max_tokens": ResponseCompleted(finish_reason="max_output_tokens", usage=usage),
            "refusal": ResponseCompleted(finish_reason="content_filter", usage=usage),
            "pause_turn": ResponseCompleted(finish_reason="unknown", usage=usage),
        }
        if self._finish not in reasons:
            raise InvalidWireData("未知 Stop Reason")
        if self._finish in {"end_turn", "stop_sequence", "tool_use"}:
            if bool(self._call_ids) != (self._finish == "tool_use"):
                raise InvalidWireData("结束原因与工具调用不匹配")
        events: list[ProviderEvent] = []
        for index, block in self._blocks.items():
            if block.type == "text":
                events.append(TextCompleted(content_id=str(index), text=block.text))
            elif self._finish == "tool_use":
                events.append(self._proposal(block))
        return [*events, reasons[self._finish]]

    def _proposal(self, block: Block) -> ToolCallCompleted | ToolCallRejected:
        """按当前目录与严格JSON分类一次调用；参数不是JSON对象时只拒绝这一次调用（无效果）。"""
        if block.name not in self._names:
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
            call_id=block.call_id, tool=self._names[block.name], arguments=arguments
        )
