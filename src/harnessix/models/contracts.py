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
# 与调度的提示字段。`agent.model_request`在提交`calling_model`之后组装正式请求，Compaction的摘要
# 请求由`agent.compaction_summary_request`组装；Provider只读取，不修改，也不持久化。
# `consumed_usage`、`input_tokens_upper_bound`、`remaining_calls`与`affordable_requests`只用于
# 给模型的预算说明（`_history.budget_instruction`），不是准入；`remaining_tokens`是本次请求的
# 输出上限，缺省时取`Budget.max_tokens`。`thread_id`、`turn_id`、`step`、`budget`不会原样发给
# Provider。
class ModelRequest(ContractModel):
    # 请求所属的Thread；Provider只在封装证明（`_chat_input_anchor`）里用它判断是否紧接上一请求。
    thread_id: UUID
    # 请求所属的Turn；用途同`thread_id`。
    turn_id: UUID
    # 本Turn内的模型步骤序号，从 1 开始；写入`ModelAttemptStarted.step`，脚本Provider按它选脚本
    # 步骤，预算说明在没有`remaining_calls`时按`Budget.max_steps − step + 1`给出剩余调用次数。
    step: int = Field(ge=1)
    # 本步冻结的模型历史，按序号排列；每个Item必须是`completed`状态，工具调用与结果必须一一配对
    # （`_history.messages_for`校验，不满足时请求以`invalid_request`失败）。
    history: tuple[Item, ...]
    # 本步可执行的工具；未设置`catalog_tools`时也是线上广告的目录。`tool_choice`为`required`时
    # 不能为空。
    tools: tuple[ToolDescriptor, ...]
    # 可选的稳定线上目录：整轮不变以保持前缀缓存；只有 tools 内的工具本步可执行。
    catalog_tools: tuple[ToolDescriptor, ...] | None = None
    # Context Planner给出的系统指令，1 到 1,000,000 个Unicode字符；None表示没有指令
    # （未配置Planner）。
    instructions: str | None = Field(default=None, min_length=1, max_length=1_000_000)
    # Turn的预算。Provider使用其中四项：`max_tokens`（输出上限缺省值与预算说明）、`max_steps`
    # （预算说明）、`max_output_chars`（流里正文与工具参数的Unicode字符数上限）、
    # `max_tool_calls_per_step`（一次响应的工具调用数上限）。
    budget: Budget
    # Turn到目前为止已记账的用量（Provider报告的Token数，含Compaction摘要请求）；只有Provider实现
    # `ModelInputTokenEstimator`时Runtime才设置。None表示不附加预算说明。
    consumed_usage: Usage | None = None
    # 本次请求输入大小的保守上界，只写进预算说明，不参与准入；None表示说明里不给出这一项。数值
    # 来自`agent.model_input_budget`：按UTF-8字节计数（1 字节按 1 个Token计），能证明历史前缀
    # 不变时以上一请求Provider报告的输入Token为锚点再加新增部分。
    input_tokens_upper_bound: int | None = Field(default=None, ge=1, strict=True)
    # 本Turn还能发起的模型请求数（含本次），1 到 1000；只有Provider实现`ModelInputTokenEstimator`且
    # 配置了Compaction时Runtime才设置。None时预算说明改用`Budget.max_steps − step + 1`。
    remaining_calls: int | None = Field(default=None, ge=1, le=1000, strict=True)
    # 按上一请求实际用量推算的可负担请求数，只是调度提示，不是准入或预付证明。0 到 1000；None表示
    # 预算说明里不给出这一项。产品代码目前不设置这个字段，只有测试设置。
    affordable_requests: int | None = Field(default=None, ge=0, le=1000, strict=True)
    # 本次请求的输出上限，至少为 1；None时Provider改用`Budget.max_tokens`。Provider把
    # min(端点`max_output_tokens`, 本值) 作为线上的`max_tokens`或`max_completion_tokens`发送，即按
    # Provider的Token解释。Runtime的主请求取Token预算剩余量与输出预留中较小的一个：配置了Context
    # Planner时输出预留是它的`reserved_output_tokens`（Provider的Token）；未配置时以
    # `Budget.max_output_chars`的数值代替（见`agent.model_request`）。
    remaining_tokens: int | None = Field(default=None, ge=1)
    # 工具选择：`auto`表示模型可以只回复文本；`required`表示本步至少要调用一个工具（Runtime在响应
    # 既没有调用提案也没有目录拒绝时判为`invalid_provider_output`）。
    tool_choice: Literal["auto", "required"] = "auto"
    # 本步必须调用的工具原名（不是线上别名）；只能配合`required`，且必须在`tools`里。None表示
    # 不强制。Runtime要求每个调用提案都指向这个工具，否则判为`invalid_provider_output`。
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

        规则与拒绝时的错误消息：
        1. 设置了`catalog_tools`时，目录内工具名不能重复，`tools`里的每个工具都必须与目录里
           同名的定义完全相同，否则为“可执行工具必须逐字属于稳定线上目录”；
        2. `tool_choice`为`required`时`tools`不能为空，否则为“required工具选择至少需要一个
           可见工具”；
        3. `forced_tool`只能配合`required`，且必须是`tools`里的工具名，否则为“强制工具必须来自
           required可见目录”。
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


# 响应开始，携带服务端的响应ID。每个尝试最多一条，是该尝试的第一个响应事件（之前只可能有尝试账本
# 事件）；Runtime在它之前收到正文或工具调用时判为`invalid_provider_output`。
class ResponseStarted(ContractModel):
    # 判别字段，固定为`response_started`。
    type: Literal["response_started"] = "response_started"
    # 服务端给出的响应ID（Chat Completions分片的`id`，Anthropic消息的`id`），1 到 256 个字符。
    response_id: str = Field(min_length=1, max_length=256)


# 一段正文开始；content_id在本次响应内标识这段正文，后续增量与终值都引用它。
class TextStarted(ContractModel):
    # 判别字段，固定为`text_started`。
    type: Literal["text_started"] = "text_started"
    # 这段正文在本次响应内的标识，1 到 256 个字符；Chat适配器固定用`text`，Anthropic适配器用内容块
    # 序号的十进制字符串（`0`、`1`……）。
    content_id: str = Field(min_length=1, max_length=256)


# 正文增量，只用于实时展示；请求断开重试时可以作废，持久正文以TextCompleted为准。
class TextDelta(ContractModel):
    # 判别字段，固定为`text_delta`。
    type: Literal["text_delta"] = "text_delta"
    # 所属正文段的标识，与之前的`TextStarted.content_id`相同。
    content_id: str = Field(min_length=1, max_length=256)
    # 新增的正文，最多 1,000,000 个Unicode字符。
    delta: str = Field(max_length=1_000_000)


class ReasoningDelta(ContractModel):
    """模型思考内容的增量：只供界面实时展示，不进入Item、模型历史或输出计量。"""

    # 判别字段，固定为`reasoning_delta`。
    type: Literal["reasoning_delta"] = "reasoning_delta"
    # 新增的思考内容，1 到 1,000,000 个Unicode字符；Chat适配器取自兼容端点的扩展字段
    # `reasoning_content`，Anthropic适配器关闭思考，不产生这个事件。
    delta: str = Field(min_length=1, max_length=1_000_000)


class ToolArgumentsProgress(ContractModel):
    """工具调用参数的生成进度：只有累计UTF-8字节数与工具名，供界面显示；不进入Item、模型历史或输出计量。

    工具调用刚开始、还没有参数字节时上报0：有的服务把参数写完才整段发出（ADR 0166）。
    """

    # 判别字段，固定为`tool_arguments_progress`。
    type: Literal["tool_arguments_progress"] = "tool_arguments_progress"
    # 本次响应里全部工具调用参数到目前为止的累计UTF-8字节数（不是单个调用的），只增不减。
    utf8_bytes: int = Field(ge=0, le=1_000_000_000, strict=True)
    # 当前片段所属调用的原工具名；线上名称还不知道、或不在本次目录里时为None。
    tool: str | None = Field(default=None, min_length=1, max_length=256)


# 一段正文的终值；适配器只在完整回复后与工具调用、终态一起交出。
class TextCompleted(ContractModel):
    # 判别字段，固定为`text_completed`。
    type: Literal["text_completed"] = "text_completed"
    # 这段正文的标识，与`TextStarted.content_id`相同。
    content_id: str = Field(min_length=1, max_length=256)
    # 这段正文的完整内容（全部增量按序拼接），最多 1,000,000 个Unicode字符；持久正文以它为准。
    text: str = Field(max_length=1_000_000)


# 一个结构完整、名称在本次目录内、参数是JSON对象的工具调用提案。call_id是服务端给出的调用ID；
# tool是还原后的原工具名，不是线上别名。
class ToolCallCompleted(ContractModel):
    # 判别字段，固定为`tool_call_completed`。
    type: Literal["tool_call_completed"] = "tool_call_completed"
    # 服务端给出的调用ID，1 到 256 个字符，在一次响应内唯一。
    call_id: str = Field(min_length=1, max_length=256)
    # 原工具名（由线上别名还原），1 到 256 个字符。
    tool: str = Field(min_length=1, max_length=256)
    # 严格解析出的参数对象（不允许重复键与非有限数值）；没有参数时为空对象。
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class ToolCallRejected(ContractModel):
    """结构完整但不在本次目录的提案；无名称、参数或执行能力。"""

    # 判别字段，固定为`tool_call_rejected`。
    type: Literal["tool_call_rejected"] = "tool_call_rejected"
    # 服务端给出的调用ID，1 到 256 个字符；拒绝结果按它与这次调用配对。
    call_id: str = Field(min_length=1, max_length=256, strict=True)
    # 拒绝原因。unregistered_tool：名称缺失、为空、超长或不在本次线上目录里。
    # invalid_arguments_json：名称在目录里，但参数不是JSON对象（Chat端点开启参数修复时指修复后
    # 仍不是），同样无名称、参数或执行能力。
    reason: Literal["unregistered_tool", "invalid_arguments_json"] = "unregistered_tool"
    # 模型给出的原始参数文本的Unicode字符数（参数本身不保留），0 到 1,000,000。
    argument_chars: int = Field(ge=0, le=1_000_000, strict=True)


# 响应正常结束：结束原因与本次响应的用量；tool_calls表示响应以工具调用结束。是一次`stream`调用的
# 最后一个事件之一（另一个是`ResponseFailed`）；Runtime只把`completed`与`tool_calls`当作成功，
# `max_output_tokens`交给截断恢复（`agent.truncation_recovery`），其余结束原因按
# `KernelError("provider_<结束原因>")`失败。
class ResponseCompleted(ContractModel):
    # 判别字段，固定为`response_completed`。
    type: Literal["response_completed"] = "response_completed"
    # 结束原因与两个适配器的来源：
    # - completed：正常完成（Chat的`stop`；Anthropic的`end_turn`或`stop_sequence`）；
    # - tool_calls：以工具调用结束（Chat的`tool_calls`，`required`时带调用的`stop`，以及在工具调用
    #   中途用满输出上限的`length`；Anthropic的`tool_use`）；
    # - max_output_tokens：输出用满上限（Chat的`length`，Anthropic的`max_tokens`）；
    # - content_filter：服务端过滤或拒绝（Chat的`content_filter`，Anthropic的`refusal`）；
    # - cancelled：本包的两个适配器不产生，取消以`TurnCancelled`抛出；
    # - unknown：无法归入以上类别（Anthropic的`pause_turn`）。
    finish_reason: Literal[
        "completed", "tool_calls", "max_output_tokens", "content_filter", "cancelled", "unknown"
    ] = "completed"
    # 本次响应的用量，Provider报告的Token数：Chat取`prompt_tokens`与`completion_tokens`；Anthropic的
    # 输入是未缓存输入、缓存写入与缓存读取三项之和，输出取`output_tokens`。
    usage: Usage = Field(default_factory=Usage)
    # 输出在工具调用中途用满上限、被截断的调用已按拒绝形成时为真
    # （终态改记tool_calls，ADR 0109第5版）。运行时据此告诉模型原因与做法
    # （ADR 0171）；其余情况恒为假。
    tool_call_truncated: bool = Field(default=False, strict=True)


# 响应以失败结束：Provider中立的失败分类；retryable表示同一请求再试可能成功。适配器内部只在尚未交出
# 不可作废的输出时重试，交出这个事件即本次请求结束。Runtime收到后抛出
# `KernelError("provider_<code>", retryable=<retryable>)`。
class ResponseFailed(ContractModel):
    # 判别字段，固定为`response_failed`。
    type: Literal["response_failed"] = "response_failed"
    # 失败分类与两个适配器的来源（是否可重试见各适配器的`_failure`）：
    # - invalid_request：请求无法映射（`InvalidModelRequest`等）、Provider已关闭，或HTTP状态
    #   不属于下面任何一类；
    # - authentication：HTTP 401/403，或Anthropic错误类型`authentication_error`、
    #   `permission_error`；
    # - rate_limit：HTTP 429或`rate_limit_error`，可重试；
    # - quota：Chat错误码`insufficient_quota`、`quota_exceeded`，Anthropic的`billing_error`或
    #   HTTP 402；
    # - content_policy：Chat错误码`content_policy_violation`、`content_filter`，或分片带拒绝说明；
    # - provider_internal：HTTP 5xx、Anthropic的`overloaded_error`/`api_error`、Chat的其他SDK错误，
    #   可重试；
    # - transport：连接失败与超时，Chat的HTTP 408/409，Anthropic的HTTP 408/504与`timeout_error`，
    #   以及退避等待撞上总期限，可重试；
    # - invalid_provider_output：线上数据不符合协议，或无法识别的异常；
    # - context_overflow：Chat错误码`context_length_exceeded`，或Anthropic结束原因
    #   `model_context_window_exceeded`；
    # - cancelled：本包的两个适配器不产生；
    # - unknown：Anthropic在2xx状态下给出无法归类的错误类型；另作尝试结束时没有失败分类的兜底值。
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
    # 为真表示同一请求再试可能成功；只有rate_limit、provider_internal与transport会是真。
    retryable: bool = False


# Provider事件流的判别联合，按type区分。冻结在`spec/provider-event-v4.schema.json`；后三种是
# `domain.usage`里的尝试账本事件，其余是本模块定义的响应事件。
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
    """模型Provider端口：把一个模型请求变成Provider事件流。

    Runtime（`agent.model_sampling`）每个模型步骤调用一次`stream`并消费到结束；实现方是
    `OpenAIChatProvider`、`AnthropicProvider`、产品的回退包装（`product_runtime.provider_bundle`）与测试用的
    `ScriptedProvider`。
    """

    def stream(
        self, request: ModelRequest, cancel: CancelToken
    ) -> AsyncGenerator[ProviderEvent, None]:
        """为一个模型步骤发起请求并流式交出事件，以ResponseCompleted或ResponseFailed结束。

        可重试的失败可能产生多个尝试，每个尝试由ModelAttemptStarted开始、ModelAttemptFinished结束。

        Args:
            request: 本步的模型请求。
            cancel: Turn的取消令牌；每个等待点都要响应取消。

        Yields:
            Provider事件；最后一个事件是`ResponseCompleted`或`ResponseFailed`，之后不再有事件。

        Raises:
            TurnCancelled: 请求被取消。
        """
        ...


@runtime_checkable
class ModelInputTokenEstimator(Protocol):
    """可选纯能力：完整输入或已证明不变的前缀之外的输入上界，零 I/O。

    Runtime用`isinstance`判断Provider是否实现这个协议（`agent.model_request`、
    `agent.model_input_budget`）；实现时Runtime才设置预算说明字段，并用Provider的估算代替通用估算。
    当前只有`OpenAIChatProvider`实现。
    """

    @property
    def input_token_identity(self) -> tuple[str, str]:
        """估算口径的身份（Provider种类, 模型）；Runtime只在身份相同时复用已观测的输入用量。"""
        ...

    def estimate_input_tokens(self, request: ModelRequest, *, prefix_items: int = 0) -> int:
        """估算请求输入Token的上界，不做I/O。

        prefix_items大于0时只计前prefix_items个历史Item之外的部分，以及能证明重复发送的封装之外的部分。

        Args:
            request: 要估算的模型请求。
            prefix_items: 已由上一请求的Provider用量覆盖的历史Item个数，0 到`len(request.history)`；
                0 表示估算完整输入。

        Returns:
            输入 Token 上界（不小于真实输入Token数，见`agent.model_input_budget`）；
            `OpenAIChatProvider`的实现是请求体JSON的UTF-8字节数加固定余量
            `INCREMENTAL_REQUEST_OVERHEAD_TOKEN_UPPER_BOUND`（512），不是Provider分词器的Token数。

        Raises:
            InvalidModelRequest: `prefix_items`不是整数或超出范围，或请求无法映射。
        """
        ...
