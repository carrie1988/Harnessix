"""Provider中立的模型端口合同：模型请求、流式Provider事件与Provider协议。

Runtime把一个模型步骤交给Provider时构造`ModelRequest`；Provider以`ProviderEvent`流回报：响应开始、
正文增量与终值、工具调用提案或拒绝、终态，以及尝试账本事件（`domain.usage`）。事件流的合同冻结在
`spec/provider-event-v4.schema.json`。

不负责：具体服务的线协议映射（`openai_chat`、`anthropic`及其私有模块）、事件的持久化（`agent.runtime`）。
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated, Literal, Protocol, Self, runtime_checkable
from uuid import UUID

from pydantic import Field, JsonValue, model_validator

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.models import ContractModel, ToolDescriptor
from harnessix.domain.usage import ModelAttemptFinished, ModelAttemptStarted, ModelUsageObserved
from harnessix.thread.models import Budget, Item, Usage


# 一个模型步骤交给Provider的请求：模型历史、本步可执行的工具、指令与Turn预算，以及只影响说明文字
# 与调度的提示字段。consumed_usage、input_tokens_upper_bound、remaining_calls与affordable_requests
# 只用于给模型的预算说明，不是准入；remaining_tokens是本次请求的输出上限，缺省时取
# Budget.max_tokens。
class ModelRequest(ContractModel):
    thread_id: UUID
    turn_id: UUID
    step: int = Field(ge=1)
    history: tuple[Item, ...]
    tools: tuple[ToolDescriptor, ...]
    # 可选的稳定线上目录：整轮不变以保持前缀缓存；只有 tools 内的工具本步可执行。
    catalog_tools: tuple[ToolDescriptor, ...] | None = None
    instructions: str | None = Field(default=None, min_length=1, max_length=1_000_000)
    budget: Budget
    consumed_usage: Usage | None = None
    input_tokens_upper_bound: int | None = Field(default=None, ge=1, strict=True)
    remaining_calls: int | None = Field(default=None, ge=1, le=1000, strict=True)
    # 按上一请求实际用量推算的可负担请求数，只是调度提示，不是准入或预付证明。
    affordable_requests: int | None = Field(default=None, ge=0, le=1000, strict=True)
    remaining_tokens: int | None = Field(default=None, ge=1)
    tool_choice: Literal["auto", "required"] = "auto"
    forced_tool: str | None = Field(default=None, min_length=1, max_length=256)
    # 工具视图给出的受限原因与解锁条件；只追加到本次目录说明，不改变可执行集合。
    tool_notice: str | None = Field(default=None, min_length=1, max_length=1024)
    # 预算与目录说明已作为历史Item持久化（agent/request_notes）：Provider映射不再逐请求附加，
    # 请求保持“上一请求＋新内容”，前缀缓存可以一直复用到上一请求末尾。
    notes_in_history: bool = False

    @property
    def wire_tools(self) -> tuple[ToolDescriptor, ...]:
        """线上广告的工具目录：设置了catalog_tools时用它，否则就是tools。"""
        return self.tools if self.catalog_tools is None else self.catalog_tools

    @model_validator(mode="after")
    def validate_tool_choice(self) -> Self:
        """校验工具选择，任一不满足即校验失败。

        可执行工具必须逐字属于线上目录；required至少要有一个可执行工具；强制工具只能配合required，
        且必须可执行。
        """
        if self.catalog_tools is not None:
            catalog = {tool.name: tool for tool in self.catalog_tools}
            if len(catalog) != len(self.catalog_tools) or any(
                catalog.get(tool.name) != tool for tool in self.tools
            ):
                raise ValueError("可执行工具必须逐字属于稳定线上目录")
        names = {tool.name for tool in self.tools}
        if self.tool_choice == "required" and not names:
            raise ValueError("required工具选择至少需要一个可见工具")
        if self.forced_tool is not None and (
            self.tool_choice != "required" or self.forced_tool not in names
        ):
            raise ValueError("强制工具必须来自required可见目录")
        return self


# 响应开始，携带服务端的响应ID。
class ResponseStarted(ContractModel):
    type: Literal["response_started"] = "response_started"
    response_id: str = Field(min_length=1, max_length=256)


# 一段正文开始；content_id在本次响应内标识这段正文，后续增量与终值都引用它。
class TextStarted(ContractModel):
    type: Literal["text_started"] = "text_started"
    content_id: str = Field(min_length=1, max_length=256)


# 正文增量，只用于实时展示；请求断开重试时可以作废，持久正文以TextCompleted为准。
class TextDelta(ContractModel):
    type: Literal["text_delta"] = "text_delta"
    content_id: str = Field(min_length=1, max_length=256)
    delta: str = Field(max_length=1_000_000)


class ReasoningDelta(ContractModel):
    """模型思考内容的增量：只供界面实时展示，不进入Item、模型历史或输出计量。"""

    type: Literal["reasoning_delta"] = "reasoning_delta"
    delta: str = Field(min_length=1, max_length=1_000_000)


class ToolArgumentsProgress(ContractModel):
    """工具调用参数的生成进度：只有累计UTF-8字节数与工具名，供界面显示；不进入Item、模型历史或输出计量。

    工具调用刚开始、还没有参数字节时上报0：有的服务把参数写完才整段发出（ADR 0166）。
    """

    type: Literal["tool_arguments_progress"] = "tool_arguments_progress"
    utf8_bytes: int = Field(ge=0, le=1_000_000_000, strict=True)
    tool: str | None = Field(default=None, min_length=1, max_length=256)


# 一段正文的终值；适配器只在完整回复后与工具调用、终态一起交出。
class TextCompleted(ContractModel):
    type: Literal["text_completed"] = "text_completed"
    content_id: str = Field(min_length=1, max_length=256)
    text: str = Field(max_length=1_000_000)


# 一个结构完整、名称在本次目录内、参数是JSON对象的工具调用提案。call_id是服务端给出的调用ID；
# tool是还原后的原工具名，不是线上别名。
class ToolCallCompleted(ContractModel):
    type: Literal["tool_call_completed"] = "tool_call_completed"
    call_id: str = Field(min_length=1, max_length=256)
    tool: str = Field(min_length=1, max_length=256)
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class ToolCallRejected(ContractModel):
    """结构完整但不在本次目录的提案；无名称、参数或执行能力。"""

    type: Literal["tool_call_rejected"] = "tool_call_rejected"
    call_id: str = Field(min_length=1, max_length=256, strict=True)
    # invalid_arguments_json：开启参数修复后仍不是JSON对象的调用，同样无名称、参数或执行能力。
    reason: Literal["unregistered_tool", "invalid_arguments_json"] = "unregistered_tool"
    argument_chars: int = Field(ge=0, le=1_000_000, strict=True)


# 响应正常结束：结束原因与本次响应的用量；tool_calls表示响应以工具调用结束。
class ResponseCompleted(ContractModel):
    type: Literal["response_completed"] = "response_completed"
    finish_reason: Literal[
        "completed", "tool_calls", "max_output_tokens", "content_filter", "cancelled", "unknown"
    ] = "completed"
    usage: Usage = Field(default_factory=Usage)
    # 输出在工具调用中途用满上限、被截断的调用已按拒绝形成时为真
    # （终态改记tool_calls，ADR 0109第5版）。运行时据此告诉模型原因与做法
    # （ADR 0171）；其余情况恒为假。
    tool_call_truncated: bool = Field(default=False, strict=True)


# 响应以失败结束：Provider中立的失败分类；retryable表示同一请求再试可能成功。适配器内部只在尚未交出
# 不可作废的输出时重试，交出这个事件即本次请求结束。
class ResponseFailed(ContractModel):
    type: Literal["response_failed"] = "response_failed"
    code: Literal[
        "invalid_request",
        "authentication",
        "rate_limit",
        "quota",
        "content_policy",
        "provider_internal",
        "transport",
        "invalid_provider_output",
        "context_overflow",
        "cancelled",
        "unknown",
    ]
    retryable: bool = False


# Provider事件流的判别联合，按type区分。
ProviderEvent = Annotated[
    ResponseStarted
    | TextStarted
    | TextDelta
    | TextCompleted
    | ReasoningDelta
    | ToolArgumentsProgress
    | ToolCallCompleted
    | ToolCallRejected
    | ResponseCompleted
    | ResponseFailed
    | ModelAttemptStarted
    | ModelUsageObserved
    | ModelAttemptFinished,
    Field(discriminator="type"),
]


class ModelProvider(Protocol):
    """模型Provider端口：把一个模型请求变成Provider事件流。"""

    def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncGenerator[ProviderEvent, None]:
        """为一个模型步骤发起请求并流式交出事件，以ResponseCompleted或ResponseFailed结束。

        可重试的失败可能产生多个尝试，每个尝试由ModelAttemptStarted开始、ModelAttemptFinished结束。

        Raises:
            TurnCancelled: 请求被取消。
        """
        ...


@runtime_checkable
class ModelInputTokenEstimator(Protocol):
    """可选纯能力：完整输入或已证明不变的前缀之外的输入上界，零 I/O。"""

    @property
    def input_token_identity(self) -> tuple[str, str]:
        """估算口径的身份（Provider种类, 模型）；Runtime只在身份相同时复用已观测的输入用量。"""
        ...

    def estimate_input_tokens(self, request: ModelRequest, *, prefix_items: int = 0) -> int:
        """估算请求输入Token的上界，不做I/O。

        prefix_items大于0时只计前prefix_items个历史Item之外的部分，以及能证明重复发送的封装之外的部分。
        """
        ...
