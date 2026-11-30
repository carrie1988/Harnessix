"""Thread包的持久数据合同：事件载荷、Thread/Turn/Item投影及它们的对象内不变量。

`AgentEvent`是Session事件日志里的一条事件；`thread.reducer.apply_event`把事件逐条归约成`Thread`。
这里的模型同时是事件载荷与归约结果，字段和校验器就是持久JSON的形状：已发布的版本冻结在
`spec/agent-event-v*.schema.json`与`spec/agent-thread-v*.schema.json`，改动字段即改动持久格式，
须经`scripts/generate_specs.py --check`核对。

校验器只检查单个对象内部的一致性（身份唯一、字节上限、计划与指纹的绑定）。跨事件的规则——状态
迁移、调用与结果的配对、审批时效、旧版本事件不得携带新语义——分别在`turn_reducer`、`item_reducer`、
`approvals`与`event_compatibility`里。

不负责：事件的存储与序号分配（`harnessix.session`）、对外协议投影（`harnessix.protocol`）。
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from harnessix.artifacts.contracts import ArtifactRef
from harnessix.context.compaction_ledger_contracts import (
    COMPACTION_OPEN,
    CompactionEvent,
    CompactionRecord,
)
from harnessix.context.contracts import (
    ContextInspectionRecord,
    ContextPrepared,
)
from harnessix.context.tool_result_contracts import (
    ModelHistoryInspectionRecord,
    ToolResultViewDecision,
    ToolResultViewPolicy,
)
from harnessix.domain.errors import AgentFailure as AgentFailure
from harnessix.domain.ids import new_id
from harnessix.domain.models import (
    ActionStatus,
    ApprovalOutcome,
    ApprovalRecord,
    ContractModel,
    EffectClass,
    TraceContext,
    utc_now,
)
from harnessix.domain.usage import (
    ModelAttempt,
    ModelAttemptFinished,
    ModelAttemptStarted,
    ModelUsageObserved,
)
from harnessix.patches.batch_bridge_contracts import ManagedPatchBatchCallPlan
from harnessix.patches.batch_run_contracts import BatchExecutionResult
from harnessix.patches.bridge_contracts import ManagedPatchCallPlan
from harnessix.patches.managed_contracts import PatchState
from harnessix.processes.bridge_contracts import AgentProcessCallPlan
from harnessix.thread.trusted_action_contracts import (
    TrustedActionApprovalRequestContent as TrustedActionApprovalRequestContent,
)
from harnessix.thread.trusted_action_contracts import TrustedActionEffect as TrustedActionEffect
from harnessix.tools.contracts import Revision


# 一个Turn的资源预算，随TurnStarted持久化到`Turn.budget`，此后（包括重启续跑）不再改变。
# 五个字段从Agent Event v1起就存在；调用方不传预算时使用下面的默认值。
class Budget(ContractModel):
    # 模型步骤数上限，取值 1 至 1000，默认 16。`Turn.model_steps`达到它之后，
    # `turn_reducer`拒绝再进入`CALLING_MODEL`（错误码`invalid_event`）。
    max_steps: int = Field(default=16, ge=1, le=1000)
    # 已记账用量的上限，单位是Provider报告的Token数（输入加输出，即`Usage.total_tokens`），
    # 至少为 1，默认 100000。`Turn.usage`达到它之后不再开始新的模型步骤或模型尝试。
    max_tokens: int = Field(default=100_000, ge=1)
    # Turn的墙钟时限，单位秒，大于 0 且不超过 86400（一天），不接受无穷与NaN，默认 120。
    # 从`Turn.created_at`起算，暂停、离线与重启都不重置（见`approvals.remaining_seconds`）。
    timeout_seconds: float = Field(default=120.0, gt=0, le=86400, allow_inf_nan=False)
    # 输出大小上限，单位是Unicode字符数，取值 1 至 1000000，默认 65536。同一数值限制两处：
    # 一个模型步骤输出的文本与调用提案JSON的累计字符数（超过时`model_output_too_large`），
    # 以及单个Tool Result去掉类型化效果字段后的JSON字符数（超过时`tool_output_too_large`）。
    max_output_chars: int = Field(default=65536, ge=1, le=1_000_000)
    # 一次模型响应里允许的工具调用提案数（含被目录拒绝的提案），取值 1 至 128，默认 32；
    # 超过时本步骤以`tool_call_limit`失败。
    max_tool_calls_per_step: int = Field(default=32, ge=1, le=128)


# 已记账的Token用量，输入与输出分开累加。Turn.usage是整个Turn的累计（含Compaction摘要请求）；
# UsageRecorded里是一个模型步骤的响应所报告的用量。两个字段从Agent Event v1起就存在。
class Usage(ContractModel):
    # 输入用量，单位是Provider报告的Token数，不小于 0，默认 0（尚未记账）。
    input_tokens: int = Field(default=0, ge=0)
    # 输出用量，单位是Provider报告的Token数，不小于 0，默认 0（尚未记账）。
    output_tokens: int = Field(default=0, ge=0)

    @property
    def total_tokens(self) -> int:
        """输入与输出Token之和；Turn的Token预算按它与`Budget.max_tokens`比较。"""
        return self.input_tokens + self.output_tokens


# Turn的生命周期状态。正常推进的迁移见TURN_TRANSITIONS；除CANCELLING外的非终态还可以直接转入
# CANCELLING、FAILED或INTERRUPTED。COMPLETED、FAILED、CANCELLED、INTERRUPTED是终态
# （TERMINAL_TURNS）。
# 三个WAITING_*状态是等待外部结果的持久边界：审批决定、Process Action结论、用户回答。
class TurnStatus(StrEnum):
    # TurnStarted刚创建Turn；这时写入的第一条`user_message`是Turn的初始输入。
    # `execution_mode=deferred`的Turn停在这里，直到宿主开始驱动它（重启恢复不会自动驱动它）。
    ACCEPTED = "accepted"
    # 为下一模型步骤准备Context、模型历史、Compaction与计划；之后只能进入`CALLING_MODEL`。
    PREPARING_CONTEXT = "preparing_context"
    # 一个模型步骤正在进行；进入时`Turn.model_steps`加 1。助手文本、推理摘要、工具调用与
    # 目录拒绝只能在这个状态开始。
    CALLING_MODEL = "calling_model"
    # 按顺序执行本步骤的工具调用并写入Tool Result；审批请求与持久提问也只在这里生成。
    EXECUTING_TOOLS = "executing_tools"
    # 等待审批人对当前调用的审批请求作出决定（Agent Event v2起）。
    WAITING_APPROVAL = "waiting_approval"
    # 等待受管Process Action给出结论（Agent Event v9起）；只出现在旧Session里。
    WAITING_ACTION = "waiting_action"
    # 等待用户回答`ask_user`的持久提问（Agent Event v19起）。
    WAITING_INPUT = "waiting_input"
    # 最后一次模型响应没有工具调用，Turn正在收尾；只能进入`COMPLETED`。
    FINALIZING = "finalizing"
    # 已请求取消、尚未结束；只能进入`CANCELLED`或`INTERRUPTED`。
    CANCELLING = "cancelling"
    # 成功终态，不带错误。
    COMPLETED = "completed"
    # 失败终态，必须带结构化错误。
    FAILED = "failed"
    # 取消终态，必须带结构化错误（`agent.turn_finish`在取消生效时写错误码`cancelled`）。
    CANCELLED = "cancelled"
    # 中断终态，必须带结构化错误：上次进程中断后恢复（`process_interrupted`）、存在效果未知的
    # 工具结果（`uncertain_effect`）或Compaction未结算（`compaction_incomplete`）时使用。
    INTERRUPTED = "interrupted"


# TurnStatus在Agent Event v18时的冻结副本（没有WAITING_INPUT），供已发布的冒烟报告合同
# `smoke.contracts.SmokeReport`使用。成员`ACCEPTED`、`PREPARING_CONTEXT`、`CALLING_MODEL`、
# `EXECUTING_TOOLS`、`WAITING_APPROVAL`、`WAITING_ACTION`、`FINALIZING`、`CANCELLING`、
# `COMPLETED`、`FAILED`、`CANCELLED`、`INTERRUPTED`的取值与含义都与`TurnStatus`同名成员相同。
class TurnStatusV18(StrEnum):
    # 已发布辅助报告使用的冻结状态集合；新状态必须发布新报告版本。
    ACCEPTED = "accepted"
    PREPARING_CONTEXT = "preparing_context"
    CALLING_MODEL = "calling_model"
    EXECUTING_TOOLS = "executing_tools"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_ACTION = "waiting_action"
    FINALIZING = "finalizing"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


# 让生成的JSON Schema里这个枚举的定义名仍是历史上的`TurnStatus`，冻结的报告Schema因此逐字不变；
# Python里的名字`TurnStatusV18`则标明它是v18的冻结副本。
TurnStatusV18.__name__ = "TurnStatus"
TurnStatusV18.__qualname__ = "TurnStatus"


# Turn的终态：到达后该Turn不再接受事件，Thread的active_turn_id随之清空。
TERMINAL_TURNS = frozenset(
    {TurnStatus.COMPLETED, TurnStatus.FAILED, TurnStatus.CANCELLED, TurnStatus.INTERRUPTED}
)

# 每个状态正常推进时允许进入的下一状态。表外还有两条规则（见turn_reducer._change_state）：
# 非CANCELLING状态都可以转入CANCELLING、FAILED、INTERRUPTED；CALLING_MODEL回到PREPARING_CONTEXT
# 是模型重入，必须带上原因context_overflow、tool_rejection或steering之一并满足各自的前提。
TURN_TRANSITIONS = {
    TurnStatus.ACCEPTED: {TurnStatus.PREPARING_CONTEXT},
    TurnStatus.PREPARING_CONTEXT: {TurnStatus.CALLING_MODEL},
    TurnStatus.CALLING_MODEL: {
        TurnStatus.PREPARING_CONTEXT,
        TurnStatus.EXECUTING_TOOLS,
        TurnStatus.FINALIZING,
    },
    TurnStatus.EXECUTING_TOOLS: {
        TurnStatus.PREPARING_CONTEXT,
        TurnStatus.WAITING_APPROVAL,
        TurnStatus.WAITING_INPUT,
    },
    TurnStatus.WAITING_APPROVAL: {TurnStatus.EXECUTING_TOOLS, TurnStatus.WAITING_ACTION},
    TurnStatus.WAITING_ACTION: {TurnStatus.EXECUTING_TOOLS},
    TurnStatus.WAITING_INPUT: {TurnStatus.EXECUTING_TOOLS},
    TurnStatus.FINALIZING: {TurnStatus.COMPLETED},
    TurnStatus.CANCELLING: {TurnStatus.CANCELLED, TurnStatus.INTERRUPTED},
}


# Item的状态：ItemStarted创建为STARTED，ItemFinished把它落到其余三种终态之一，终态不可改写。
class ItemStatus(StrEnum):
    # ItemStarted刚创建，内容尚未定稿。
    STARTED = "started"
    # 正常完成；工具调用、Tool Result、目录拒绝等事实Item都以这个状态写入。
    COMPLETED = "completed"
    # Item本身失败，`Item.error`说明原因。例如：Turn以`CANCELLED`以外的终态结束时仍未完成的
    # Item，或连接中断后作废的助手回复（`provider_attempt_discarded`）。失败的审批Item不能带决定。
    FAILED = "failed"
    # Turn以`CANCELLED`结束时仍未完成的Item落到这个状态；取消的审批Item不能带决定。
    CANCELLED = "cancelled"


# 文本Item：用户消息、助手回复或推理摘要。user_message可以是Turn的首个输入，也可以是运行中追加的
# Steering输入（v19起）；其余两种只能在模型步骤内产生。文本在Item完成时可以与开始时不同。
class TextContent(ContractModel):
    # 文本类别：`user_message`用户输入，`assistant_message`助手回复，`reasoning_summary`模型的
    # 推理摘要。
    kind: Literal["user_message", "assistant_message", "reasoning_summary"]
    # 文本正文，至多 1000000 个Unicode字符；默认空串，开始时可以为空，完成时写入定稿正文。
    text: str = Field(default="", max_length=1_000_000)


# 模型发起的一次工具调用，连同调用时的工具契约（版本、副作用等级、是否需要审批、契约指纹）一起
# 持久化；执行前宿主按tool_fingerprint核对工具定义未变（tools.runtime）。
# call_id由宿主生成，在Thread的模型历史内唯一，回放给模型的调用ID也由它导出（models._history）；
# provider_call_id是模型服务原始给出的ID，只作记录。
class ToolCallContent(ContractModel):
    # 判别字段，固定为`tool_call`。
    kind: Literal["tool_call"] = "tool_call"
    # 宿主生成的调用ID（UUIDv7），在Thread的模型历史内唯一；审批、Tool Result与执行作用域都按它
    # 关联到这次调用。
    call_id: UUID
    # 模型服务原始给出的调用ID，1 至 256 个字符，只作记录，不参与关联。
    provider_call_id: str = Field(min_length=1, max_length=256)
    # 调用时工具的名字，1 至 256 个字符，与`ToolDescriptor.name`相同。
    tool: str = Field(min_length=1, max_length=256)
    # 调用时工具定义的版本，1 至 128 个字符，取自`ToolDescriptor.version`。
    tool_version: str = Field(min_length=1, max_length=128)
    # 调用时工具声明的副作用等级（`EffectClass`）。它决定可用的审批类型（只读审批只适用于
    # `read_only`），以及Turn收尾时未结算调用记为`unknown`（非只读）还是`failed`/`cancelled`。
    effect_class: EffectClass
    # 模型给出的调用参数，已解析为JSON对象；默认空对象。
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    # 调用时工具定义是否要求审批（Agent Event v2起）。为True时，执行前必须有已完成且批准的审批
    # Item才能记录成功结果。v1事件没有这个字段，读取时取默认值False，导出v1事件时去掉它。
    requires_approval: bool = False
    # 调用时工具定义的契约指纹（Agent Event v2起），即`approvals.tool_fingerprint`算出的64位小写
    # 十六进制SHA-256；执行前与当前定义比对，不一致时以`tool_contract_changed`拒绝。None表示
    # 没有记录契约：v1事件读取时取None（导出时去掉），这样的调用不能生成审批请求。
    tool_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


# 目录拒绝（Agent Event v21起）：模型调用了本次请求里没有的工具，或参数不是合法JSON对象时，
# Runtime不执行这次调用，只记下这条事实并在同一模型步骤内配上固定的失败结果
# （`tool_rejections.rejection_result`）。只能在`CALLING_MODEL`开始，且必须以`COMPLETED`完成。
class ToolCallRejectionContent(ContractModel):
    """已完成的目录拒绝事实，不携带可执行工具契约或原参数。"""

    # 判别字段，固定为`tool_call_rejection`。
    kind: Literal["tool_call_rejection"] = "tool_call_rejection"
    # 宿主为这条被拒绝的调用生成的ID，与`ToolCallContent.call_id`共用同一唯一性空间；配对的
    # 固定结果用它关联。
    call_id: UUID
    # 模型服务原始给出的调用ID，1 至 256 个字符，严格要求字符串类型，只作记录。
    provider_call_id: str = Field(min_length=1, max_length=256, strict=True)
    # 产生这次调用提案的模型步骤序号，1 至 1000，严格要求整数；必须等于开始时的
    # `Turn.model_steps`，模型重入时按它查找本步骤的拒绝。
    model_step: int = Field(ge=1, le=1000, strict=True)
    # 拒绝原因：`unregistered_tool`工具未在本次请求中提供（默认值，v21只有这一个取值）；
    # `invalid_arguments_json`参数不是合法JSON对象（v22 Schema起）。
    reason: Literal["unregistered_tool", "invalid_arguments_json"] = "unregistered_tool"


# ask_user工具的参数：一个问题与至多8个可选答案。
class AskUserInput(ContractModel):
    # 向用户提出的问题，1 至 4000 个Unicode字符。
    question: str = Field(min_length=1, max_length=4000)
    # 可选答案，至多 8 个，互不相同，每个 1 至 500 个Unicode字符；空元组表示让用户自由回答。
    options: tuple[str, ...] = Field(default_factory=tuple, max_length=8)

    @field_validator("options")
    @classmethod
    def valid_options(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """选项必须互不相同、非空且不超过500字符；QuestionRequestContent复用这条规则。

        不满足时抛出`ValueError("提问选项必须唯一且长度有效")`，pydantic报告为校验错误。
        """
        if len(set(value)) != len(value) or any(
            not option or len(option) > 500 for option in value
        ):
            raise ValueError("提问选项必须唯一且长度有效")
        return value


# ask_user调用在Turn里落下的持久提问（v19起），只能在EXECUTING_TOOLS为当前未结算的ask_user调用
# 生成，每个调用至多一个。提问完成后Turn才能进入WAITING_INPUT。
class QuestionRequestContent(ContractModel):
    # 判别字段，固定为`question_request`。
    kind: Literal["question_request"] = "question_request"
    # 提问的ID，回答用它指向这条提问；同一`question_id`的已完成提问必须恰好一条，回答才能通过校验。
    question_id: UUID
    # 发起提问的`ask_user`调用ID，必须是当前第一个未结算调用；每个调用至多一条提问。
    call_id: UUID
    # 问题正文，1 至 4000 个Unicode字符。
    question: str = Field(min_length=1, max_length=4000)
    # 可选答案，规则同`AskUserInput.options`；空元组表示自由回答。
    options: tuple[str, ...] = Field(default_factory=tuple, max_length=8)

    @field_validator("options")
    @classmethod
    def valid_options(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """与`AskUserInput.valid_options`相同的选项规则，拒绝时的错误消息也相同。"""
        return AskUserInput.valid_options(value)


# 用户对一条持久提问的回答（v19起），只能在WAITING_INPUT提交，每个question_id只答一次；
# 有了唯一回答，Turn才能回到EXECUTING_TOOLS去结算该ask_user调用。
class QuestionAnswerContent(ContractModel):
    # 判别字段，固定为`question_answer`。
    kind: Literal["question_answer"] = "question_answer"
    # 被回答的提问ID，必须指向本Turn里唯一一条已完成的`QuestionRequestContent`；每个提问只答一次。
    question_id: UUID
    # 该提问所属的`ask_user`调用ID，必须与提问的`call_id`相同，且是当前第一个未结算调用。
    call_id: UUID
    # 用户的回答正文，1 至 4000 个Unicode字符。
    answer: str = Field(min_length=1, max_length=4000)


# 历史合同：受管副本单文件Patch（`apply_patch`）的效果证据（Agent Event v6起），写在
# `ToolResultContent.patch`里，只出现在旧Session里。四个身份字段必须与该调用已批准的
# `ManagedPatchCallPlan`逐一相同（`item_reducer._require_patch_plan_matches`）。
class PatchEffect(ContractModel):
    """Session 私有的有界效果事实；模型不可注入，不是执行许可。"""

    # 受管副本Workspace的ID，等于计划的`workspace_id`。
    workspace_id: UUID
    # 后端Patch计划的ID，等于计划的`plan_id`。
    plan_id: UUID
    # 调用的稳定请求ID（64位小写十六进制），由Thread ID、Turn ID、调用ID与
    # `approvals.request_fingerprint`算出的调用指纹导出
    # （`patches.bridge_contracts.call_request_id`）。
    request_id: Revision
    # 被批准计划的审批指纹，等于计划的`approval_fingerprint`。
    approval_fingerprint: Revision
    # Patch的状态（`PatchState`）。成功结果只能配`applied`或恢复时的`observed_after`；
    # 失败结果只能配`pending`、`approved`、`rejected`、`failed`或`observed_before`；
    # 其余状态只能配`unknown`结果。
    state: PatchState
    # 证据来源：`execution`由执行路径在`EXECUTING_TOOLS`发布；`recovery`由重启后的核对发布，
    # 不受Turn状态限制。
    origin: Literal["execution", "recovery"]


# 历史合同：受管副本整组Patch（`apply_patch_batch`）的效果证据（Agent Event v7起），写在
# `ToolResultContent.patch_batch`里，只出现在旧Session里。四个身份字段必须与已批准整组计划的后端
# 身份逐一相同（`patch_batch_effects.validate_effect`）。
class PatchBatchEffect(ContractModel):
    """有界组效果证据；完整批准留在审批 Item，不回灌模型。"""

    # 受管副本Workspace的ID，等于整组计划后端的`workspace_id`。
    workspace_id: UUID
    # 整组Patch的ID，等于整组计划后端的`batch_id`。
    batch_id: UUID
    # 调用的稳定请求ID（64位小写十六进制），等于整组计划后端的`request_id`。
    request_id: Revision
    # 被批准整组计划的审批指纹，等于计划的`approval_fingerprint`。
    approval_fingerprint: Revision
    # 证据来源：`execution`只能在`EXECUTING_TOOLS`发布；`recovery`来自重启后的核对。
    origin: Literal["execution", "recovery"]
    # 已结束的整组运行事实（各成员状态与总效果）；None表示没有发生运行，总效果按`not_applied`
    # 核对。非None时运行必须已结束且属于本组。
    execution: BatchExecutionResult | None = None

    @model_validator(mode="after")
    def bound_execution(self) -> Self:
        """附带的运行必须已结束且属于本组；整个效果序列化后不超过8192字节。

        运行未结束或身份不符时抛出`ValueError("组效果与终止运行身份不一致")`；序列化后的UTF-8
        字节数超过 8192 时抛出`ValueError("私有组效果超过字节上限")`。
        """
        if self.execution is not None and (
            self.execution.run.phase != "finished"
            or self.execution.run.workspace_id != self.workspace_id
            or self.execution.run.batch_id != self.batch_id
        ):
            raise ValueError("组效果与终止运行身份不一致")
        if len(self.model_dump_json().encode()) > 8192:
            raise ValueError("私有组效果超过字节上限")
        return self


# Process Action投影进Session的两类状态：等待中（Turn停在WAITING_ACTION）与已有结论（可以写入
# Tool Result并离开等待）。UNKNOWN在这里算结论：它以outcome=unknown结算调用。其余Action状态不进入
# Session投影。
PROCESS_WAITING_STATUSES = frozenset(
    {ActionStatus.READY, ActionStatus.LEASED, ActionStatus.RUNNING, ActionStatus.RECONCILING}
)
# 已有结论的Action状态：拒绝、成功、失败、未知与需要人工介入。到达其中之一后不再追加状态观察，
# 结果结论按`reducer_support`里的映射由状态决定。
PROCESS_RESOLVED_STATUSES = frozenset(
    {
        ActionStatus.DENIED,
        ActionStatus.SUCCEEDED,
        ActionStatus.FAILED,
        ActionStatus.UNKNOWN,
        ActionStatus.MANUAL_INTERVENTION,
    }
)


# 历史合同：受管Process Action的状态投影（Agent Event v9起），写在`ProcessActionStateContent`与
# `ToolResultContent.process`里，只出现在旧Session里。三个身份字段必须与该调用Process审批里的
# 计划逐一相同（`reducer_support._validate_process_state`）。
class ProcessActionEffect(ContractModel):
    """Session私有Action投影；不包含argv、输出或执行许可。"""

    # 被批准计划的审批指纹，等于`AgentProcessCallPlan.approval_fingerprint`。
    plan_fingerprint: Revision
    # 宿主侧Action的ID，等于计划的`action_id`；Tool Result的`action_id`必须与它相同。
    action_id: UUID
    # 宿主侧Action的指纹，等于计划的`action_fingerprint`；审批决定也绑定这个指纹。
    action_fingerprint: Revision
    # 观察到的Action状态，只能是`PROCESS_WAITING_STATUSES`或`PROCESS_RESOLVED_STATUSES`之一。
    status: ActionStatus
    # 宿主Action Result的指纹（64位小写十六进制）；状态已有结论时必填，等待中时可以为None。
    result_fingerprint: Revision | None = None
    # 观察来源：`execution`来自执行路径，`recovery`来自重启后的核对。
    origin: Literal["execution", "recovery"]

    @model_validator(mode="after")
    def resolved_result(self) -> Self:
        """状态必须可投影（等待中或已有结论）；已有结论时必须带Action Result指纹。

        状态不在两个集合里时抛出`ValueError("Process Action状态不可投影到等待边界")`；已有结论却
        缺少指纹时抛出`ValueError("Process终止投影缺少Action Result指纹")`。
        """
        if self.status not in PROCESS_WAITING_STATUSES | PROCESS_RESOLVED_STATUSES:
            raise ValueError("Process Action状态不可投影到等待边界")
        if self.status in PROCESS_RESOLVED_STATUSES and self.result_fingerprint is None:
            raise ValueError("Process终止投影缺少Action Result指纹")
        return self


# 历史合同：一次Process Action状态观察（v9起），只出现在旧Session里。只能在WAITING_ACTION、
# Action审批已有决定之后按调用追加；每条观察必须能沿ALLOWED_ACTION_TRANSITIONS从上一条到达，
# 已有结论之后不再追加（见reducer_support._validate_process_state）。
class ProcessActionStateContent(ContractModel):
    # 判别字段，固定为`process_action_state`。
    kind: Literal["process_action_state"] = "process_action_state"
    # 被观察Action所属的调用ID，必须是当前第一个未结算调用。
    call_id: UUID
    # 这次观察到的Action状态投影。
    effect: ProcessActionEffect


# 一次工具调用的结果；每个调用恰好一个，结果完成后调用才算结算。outcome=unknown表示副作用可能已提交
# 但结论不确定：所在Turn不能以COMPLETED或CANCELLED结束，也不能被重试。
# patch、patch_batch、process、trusted_action是宿主写入的私有效果证据（不是模型输出），至多出现
# 一个；现行产品只写trusted_action，其余三种只出现在旧Session里。diff_artifact只能随patch_batch或
# trusted_action出现。
# 五个效果字段都是之后的版本才加入的；旧事件没有它们，读取时取None，序列化时值为None的效果字段
# 被省略，旧事件因此保持原来的JSON形状。
class ToolResultContent(ContractModel):
    # 判别字段，固定为`tool_result`。
    kind: Literal["tool_result"] = "tool_result"
    # 被结算的调用ID。普通结果必须属于当前第一个未结算调用；目录拒绝的固定结果配对同一步骤的拒绝。
    call_id: UUID
    # 调用结论：`succeeded`成功；`failed`已确定失败；`cancelled`调用被取消（带Patch证据的结果
    # 不能用它）；`unknown`副作用可能已提交但结论不确定。
    outcome: Literal["succeeded", "failed", "cancelled", "unknown"]
    # 工具的公开输出（任意JSON值），默认None表示没有输出。整个结果去掉四个类型化效果字段后的
    # JSON字符数受`Budget.max_output_chars`限制。
    output: JsonValue = None
    # 结果的结构化错误；None表示没有错误。合同与Reducer都不强制它与`outcome`对应；Runtime写入的
    # 非成功结果会带它，例如目录拒绝的固定结果与Turn收尾时补写的结果。
    error: AgentFailure | None = None
    # 结果绑定的宿主执行身份（Agent Event v1起）：Trusted Action为计划ID，旧Process为Action ID。
    # 带`trusted_action`或`process`证据时，校验器要求它等于证据里的ID；None表示没有执行身份。
    action_id: UUID | None = None
    # 单文件受管Patch的效果证据（Agent Event v6起），见`PatchEffect`。
    patch: PatchEffect | None = None
    # 整组受管Patch的效果证据（Agent Event v7起），见`PatchBatchEffect`。
    patch_batch: PatchBatchEffect | None = None
    # 受管Process Action的终止证据（Agent Event v9起），见`ProcessActionEffect`。
    process: ProcessActionEffect | None = None
    # Trusted Action的效果证据（Agent Event v20起），现行产品唯一写入的效果字段。
    trusted_action: TrustedActionEffect | None = None
    # 差异归档的Artifact引用（Agent Event v8起），只能随`patch_batch`或`trusted_action`出现。
    diff_artifact: ArtifactRef | None = None

    @model_serializer(mode="wrap")
    def serialize_result(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """省略为空的效果字段与diff_artifact，使不含它们的旧版本事件序列化后保持原形状。"""
        data: dict[str, Any] = handler(self)
        if self.patch is None:
            data.pop("patch", None)
        if self.patch_batch is None:
            data.pop("patch_batch", None)
        if self.process is None:
            data.pop("process", None)
        if self.trusted_action is None:
            data.pop("trusted_action", None)
        if self.diff_artifact is None:
            data.pop("diff_artifact", None)
        return data

    @model_validator(mode="after")
    def independent_effects(self) -> Self:
        """效果证据至多一种，且与结果的action_id、outcome一致。

        diff_artifact必须附属于整组或Trusted Action证据；Trusted Action的manual_intervention
        与unknown都对应outcome=unknown。

        拒绝时抛出`ValueError`，消息依次为：`差异效果引用必须附属于整组证据`、`旧专用效果与Trusted
        Action效果不能混用`、`Process效果与Tool Result Action ID不一致`、`Trusted Action效果与Tool
        Result终态不一致`。
        """
        if (
            self.diff_artifact is not None
            and self.patch_batch is None
            and self.trusted_action is None
        ):
            raise ValueError("差异效果引用必须附属于整组证据")
        effects = (self.patch, self.patch_batch, self.process, self.trusted_action)
        if sum(effect is not None for effect in effects) > 1:
            raise ValueError("旧专用效果与Trusted Action效果不能混用")
        if self.process is not None and self.action_id != self.process.action_id:
            raise ValueError("Process效果与Tool Result Action ID不一致")
        if self.trusted_action is not None:
            expected = {
                "succeeded": "succeeded",
                "failed": "failed",
                "unknown": "unknown",
                "manual_intervention": "unknown",
            }[self.trusted_action.state]
            if self.action_id != self.trusted_action.plan_id or self.outcome != expected:
                raise ValueError("Trusted Action效果与Tool Result终态不一致")
        return self


# 只读工具调用的审批请求（v2起）。request_fingerprint由approvals.request_fingerprint计算，绑定
# Thread、Turn、Workspace与完整调用。Item开始时decision为空；审批人答复时由ItemFinished写入决定，
# 请求的其余字段不可改变。
class ApprovalRequestContent(ContractModel):
    # 判别字段，固定为`approval_request`。
    kind: Literal["approval_request"] = "approval_request"
    # 审批请求的ID，在Turn的审批Item之间唯一。
    approval_id: UUID
    # 被审批的调用ID，必须是生成审批时的第一个未结算调用；每个调用至多一条审批请求。
    call_id: UUID
    # 审批指纹（64位小写十六进制），必须等于按`policy_version`重算的
    # `approvals.request_fingerprint`。
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 审批决定。ItemStarted时必须为None；以`COMPLETED`完成时必须带上，且决定的指纹等于
    # `request_fingerprint`、决定时间等于事件时间并早于Turn时限；以失败或取消完成时仍为None。
    decision: ApprovalRecord | None = None
    # 审批策略版本，只有`kernel-read-only/v1`一个取值，参与指纹计算。
    policy_version: Literal["kernel-read-only/v1"] = "kernel-read-only/v1"


# 历史合同：受管副本单文件Patch（apply_patch）的审批请求（v6起），只为读取与重放旧Session保留；
# 现行Runtime拒绝恢复执行它（agent.runtime_configuration.ensure_approval_runtime）。
class PatchApprovalRequestContent(ContractModel):
    # 判别字段，固定为`patch_approval_request`。
    kind: Literal["patch_approval_request"] = "patch_approval_request"
    # 审批策略版本，只有`kernel-managed-patch/v1`一个取值。
    policy_version: Literal["kernel-managed-patch/v1"] = "kernel-managed-patch/v1"
    # 审批请求的ID，在Turn的审批Item之间唯一。
    approval_id: UUID
    # 被审批的`apply_patch`调用ID，必须与`plan.call_id`相同。
    call_id: UUID
    # 待批准的受管Patch计划；`approvals.validate_patch_plan`核对它属于这次调用且提案摘要与参数一致。
    plan: ManagedPatchCallPlan
    # 审批指纹，必须等于`plan.approval_fingerprint`。
    request_fingerprint: Revision
    # 审批决定，规则同`ApprovalRequestContent.decision`。
    decision: ApprovalRecord | None = None

    @model_validator(mode="after")
    def bound_plan(self) -> Self:
        """请求与计划必须属于同一调用，且请求指纹等于计划的审批指纹。

        不满足时抛出`ValueError("写审批必须绑定完整调用计划")`。
        """
        if (
            self.call_id != self.plan.call_id
            or self.request_fingerprint != self.plan.approval_fingerprint
        ):
            raise ValueError("写审批必须绑定完整调用计划")
        return self


# 历史合同：受管副本整组Patch（apply_patch_batch）的审批请求（v7起；diff_artifact v8起），只为读取
# 与重放旧Session保留；现行Runtime拒绝恢复执行它。
class PatchBatchApprovalRequestContent(ContractModel):
    # 判别字段，固定为`patch_batch_approval_request`。
    kind: Literal["patch_batch_approval_request"] = "patch_batch_approval_request"
    # 审批策略版本，只有`kernel-managed-patch-batch/v1`一个取值。
    policy_version: Literal["kernel-managed-patch-batch/v1"] = "kernel-managed-patch-batch/v1"
    # 审批请求的ID，在Turn的审批Item之间唯一。
    approval_id: UUID
    # 被审批的`apply_patch_batch`调用ID，必须与`plan.call_id`相同。
    call_id: UUID
    # 待批准的整组Patch计划；`approvals.validate_batch_plan`核对它属于这次调用且提案摘要与参数一致。
    plan: ManagedPatchBatchCallPlan
    # 审批指纹，必须等于`plan.approval_fingerprint`。
    request_fingerprint: Revision
    # 审批决定，规则同`ApprovalRequestContent.decision`。
    decision: ApprovalRecord | None = None

    # 供审批人查看的完整差异归档（Agent Event v8起）。None表示没有归档：v7事件读取时取None，
    # 序列化时省略该字段。
    diff_artifact: ArtifactRef | None = None

    @model_serializer(mode="wrap")
    def serialize_request(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """diff_artifact为空时省略该字段，使v7事件序列化后保持原形状。"""
        data: dict[str, Any] = handler(self)
        if self.diff_artifact is None:
            data.pop("diff_artifact", None)
        return data

    @model_validator(mode="after")
    def bound_plan(self) -> Self:
        """请求与计划必须属于同一调用，且请求指纹等于计划的审批指纹。

        不满足时抛出`ValueError("整组审批必须绑定完整调用计划")`。
        """
        if (
            self.call_id != self.plan.call_id
            or self.request_fingerprint != self.plan.approval_fingerprint
        ):
            raise ValueError("整组审批必须绑定完整调用计划")
        return self


# 历史合同：受管Process Action（PROCESS_AGENT_FRONTENDS里的命令工具）的审批请求（v9起），只为读取
# 与重放旧Session保留；现行Runtime拒绝恢复执行它。action_status投影宿主侧Action的状态；
# 决定绑定的是计划的action_fingerprint，而不是request_fingerprint。
class ProcessApprovalRequestContent(ContractModel):
    # 判别字段，固定为`process_approval_request`。
    kind: Literal["process_approval_request"] = "process_approval_request"
    # 审批策略版本，只有`kernel-process-action/v1`一个取值。
    policy_version: Literal["kernel-process-action/v1"] = "kernel-process-action/v1"
    # 审批请求的ID，在Turn的审批Item之间唯一。
    approval_id: UUID
    # 被审批的Process前端调用ID，必须与`plan.call_id`相同。
    call_id: UUID
    # 待批准的Process调用计划；`approvals.validate_process_plan`核对它属于这次调用、程序与参数一致。
    plan: AgentProcessCallPlan
    # 审批指纹，必须等于`plan.approval_fingerprint`。
    request_fingerprint: Revision
    # 审批时宿主侧Action的状态投影，默认`PENDING_APPROVAL`；完成审批Item时可以随决定改变，
    # 允许的取值见校验器`bound_action`。
    action_status: ActionStatus = ActionStatus.PENDING_APPROVAL
    # 审批决定；决定的指纹必须等于`plan.action_fingerprint`，且不检查Turn时限。
    decision: ApprovalRecord | None = None

    @model_validator(mode="after")
    def bound_action(self) -> Self:
        """请求须绑定同一调用的完整Action计划，且决定与action_status一致。

        未决定时只能是PENDING_APPROVAL；拒绝时只能是DENIED；批准时是等待中或除DENIED外的结论状态。

        拒绝时抛出`ValueError`，消息依次为：`Process审批必须绑定完整Action计划`、`未决定的Process
        审批只能投影PENDING_APPROVAL`、`Process决定必须来自原Action审批事实`、`拒绝决定必须投影
        DENIED Action`、`批准决定与Process Action状态不一致`。
        """
        if (
            self.call_id != self.plan.call_id
            or self.request_fingerprint != self.plan.approval_fingerprint
        ):
            raise ValueError("Process审批必须绑定完整Action计划")
        if self.decision is None:
            if self.action_status is not ActionStatus.PENDING_APPROVAL:
                raise ValueError("未决定的Process审批只能投影PENDING_APPROVAL")
            return self
        if self.decision.request_fingerprint != self.plan.action_fingerprint:
            raise ValueError("Process决定必须来自原Action审批事实")
        if self.decision.outcome is ApprovalOutcome.REJECTED:
            if self.action_status is not ActionStatus.DENIED:
                raise ValueError("拒绝决定必须投影DENIED Action")
        elif self.action_status not in PROCESS_WAITING_STATUSES | (
            PROCESS_RESOLVED_STATUSES - {ActionStatus.DENIED}
        ):
            raise ValueError("批准决定与Process Action状态不一致")
        return self


# 全部审批请求Item正文；现行产品只产生ApprovalRequestContent与TrustedActionApprovalRequestContent。
ApprovalContent = (
    ApprovalRequestContent
    | PatchApprovalRequestContent
    | PatchBatchApprovalRequestContent
    | ProcessApprovalRequestContent
    | TrustedActionApprovalRequestContent
)


# 计划中的一步；step_id在同一份计划内唯一。
class PlanStep(ContractModel):
    # 步骤的ID，1 至 128 个字符，在同一份计划内唯一。
    step_id: str = Field(min_length=1, max_length=128)
    # 步骤说明，1 至 2000 个Unicode字符。
    description: str = Field(min_length=1, max_length=2000)
    # 步骤进度：`pending`未开始（默认）、`in_progress`进行中（一份计划至多一步）、
    # `completed`已完成。
    status: Literal["pending", "in_progress", "completed"] = "pending"


# 模型自报的任务计划（v3起），由内置规划控制（agent.planning）在PREPARING_CONTEXT写入。每份新计划
# 用supersedes指向Thread内最新一份已完成的计划，首份为空，形成一条线性链。
class PlanContent(ContractModel):
    # 判别字段，固定为`plan`。
    kind: Literal["plan"] = "plan"
    # 计划的步骤，按执行顺序排列，1 至 32 步。
    steps: tuple[PlanStep, ...] = Field(min_length=1, max_length=32)
    # 被替代的上一份计划的Item ID，必须等于Thread里最新一份已完成计划的Item ID；
    # Thread里还没有已完成的计划时必须为None。
    supersedes: UUID | None = None

    @model_validator(mode="after")
    def unique_steps(self) -> Self:
        """步骤ID必须唯一，且至多一步处于in_progress。

        ID重复时抛出`ValueError("Plan 步骤 ID 必须唯一")`；多步进行中时抛出
        `ValueError("Plan 最多有一个进行中步骤")`。
        """
        if len({step.step_id for step in self.steps}) != len(self.steps):
            raise ValueError("Plan 步骤 ID 必须唯一")
        if sum(step.status == "in_progress" for step in self.steps) > 1:
            raise ValueError("Plan 最多有一个进行中步骤")
        return self


# 早期的Compaction摘要Item（v3起）：用一段摘要代替已终结Turn里若干完成的消息与工具Item，且不能
# 拆散调用与结果（见item_reducer）。现行Compaction改用账本事件
# （context.compaction_ledger_contracts）与活动窗口CompactionWindow，产品不再写这种Item。
class CompactionContent(ContractModel):
    # 判别字段，固定为`context_compaction`。
    kind: Literal["context_compaction"] = "context_compaction"
    # 被摘要代替的来源Item ID，1 至 4096 个且不重复；必须是已终结Turn里已完成的文本、调用、
    # 目录拒绝或结果Item，且选中的调用与结果成对。
    source_item_ids: tuple[UUID, ...] = Field(min_length=1, max_length=4096)
    # 摘要正文，1 至 1000000 个Unicode字符。
    summary: str = Field(min_length=1, max_length=1_000_000)
    # 摘要前来源的大小，至少为 1；单位由`tokenizer`命名的计数方式决定，合同只核对它大于
    # `tokens_after`，不核对数值的来源。
    tokens_before: int = Field(ge=1)
    # 摘要后的大小，不小于 0，单位与`tokens_before`相同，必须小于`tokens_before`。
    tokens_after: int = Field(ge=0)
    # 计数方式的名字，1 至 128 个字符，只作记录。
    tokenizer: str = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_compression(self) -> Self:
        """来源Item不可重复，且摘要后的Token数必须少于摘要前。

        来源重复时抛出`ValueError("Compaction 来源 Item 不可重复")`；没有减少时抛出
        `ValueError("Compaction 记录必须减少报告的 Token 数量")`。
        """
        if len(set(self.source_item_ids)) != len(self.source_item_ids):
            raise ValueError("Compaction 来源 Item 不可重复")
        if self.tokens_after >= self.tokens_before:
            raise ValueError("Compaction 记录必须减少报告的 Token 数量")
        return self


# Turn的终止错误事实（v3起）。v3起的事件里，非成功终态之前必须先完成一条Error Item，且最后一条的
# failure等于终态事件携带的错误；存在已完成Error Item的Turn不能以COMPLETED结束。
class ErrorContent(ContractModel):
    # 判别字段，固定为`error`。
    kind: Literal["error"] = "error"
    # 导致Turn以非成功终态结束的结构化错误；最后一条已完成的Error Item的`failure`必须等于终态
    # 事件的`error`。
    failure: AgentFailure


# Item正文的判别联合，按kind区分。
ItemContent = Annotated[
    TextContent
    | ToolCallContent
    | ToolCallRejectionContent
    | ToolResultContent
    | ApprovalRequestContent
    | PatchApprovalRequestContent
    | PatchBatchApprovalRequestContent
    | ProcessApprovalRequestContent
    | TrustedActionApprovalRequestContent
    | ProcessActionStateContent
    | QuestionRequestContent
    | QuestionAnswerContent
    | PlanContent
    | CompactionContent
    | ErrorContent,
    Field(discriminator="kind"),
]


# Turn里的一条Item：ItemStarted创建为STARTED，ItemFinished把它落到终态。完成时kind不可改变；
# 文本可以与开始时不同，审批请求只能补上决定（及其投影状态），其余正文必须原样不变。
# item_id在Thread内唯一（含Fork继承的历史）；error是Item本身的终止错误。
class Item(ContractModel):
    # Item的ID，在Thread内唯一，Fork继承的历史Item也计入。
    item_id: UUID
    # Item状态：ItemStarted写为`STARTED`，ItemFinished写为三种终态之一。
    status: ItemStatus
    # Item正文，按`kind`区分类型。
    content: ItemContent
    # Item本身的终止错误，来自ItemFinished的`error`；None表示没有错误。目录拒绝及其固定结果
    # 必须以`COMPLETED`完成且不带这个错误。
    error: AgentFailure | None = None


# Fork快照里一个Artifact的历史所有者。子Thread的模型历史引用继承来的Artifact时，按这里记录的Thread
# 核对Artifact归属（context.tool_result_view、artifacts.batch_verify），而不是当作子Thread自己的。
class ForkArtifactOwner(ContractModel):
    # 继承历史的模型视图引用的Artifact ID；快照里每个Artifact只出现一次。
    artifact_id: UUID
    # 写入这个Artifact的Thread ID：来源Thread自己写的为来源Thread，来源从更早的Fork继承的沿用
    # 原所有者。
    owner_thread_id: UUID


# Fork快照两个版本的共同字段与校验，由`lifecycle.prepare_fork_snapshot`从来源Thread确定性地构造，
# 随ThreadForked（Agent Event v16起）写入子Thread的首个事件，归约后保存在`Thread.fork_snapshot`。
class _ThreadForkSnapshotBase(ContractModel):
    """Fork继承的只读历史；不属于子Thread的可执行Turn。"""

    # 继承历史里是否允许目录拒绝及其固定结果：v1为False，v2为True。类变量，不进入JSON。
    _allow_rejections: ClassVar[bool] = False
    # 固定为`none`：快照不携带任何执行、审批或重试权限，继承的调用不能在子Thread里执行。
    authority: Literal["none"] = "none"
    # Fork请求ID，1 至 256 个字符；子Thread的ID由来源Thread ID与它派生，同一请求总是得到同一个
    # 子Thread。
    request_id: str = Field(min_length=1, max_length=256)
    # 来源Thread的ID，不能等于子Thread自己的ID。
    source_thread_id: UUID
    # 构造快照时来源Thread的事件序号，至少为 1；写入前来源序号已变化时以`sequence_conflict`拒绝。
    source_sequence: int = Field(ge=1, strict=True)
    # 历史边界Turn（含）的ID。请求未指定时取来源的最后一个Turn；来源没有Turn时沿用来源继承快照的
    # 边界；两者都没有时为None。
    through_turn_id: UUID | None = None
    # 边界是来源最后一个Turn时，记下来源的活动Compaction窗口ID；边界更早或来源没有活动窗口时为None。
    source_compaction_window_id: UUID | None = None
    # 来源Thread投影规范JSON的SHA-256（`lifecycle.thread_sha256`），用来确认来源在快照之后没有变化。
    source_thread_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # `items`规范JSON的SHA-256；校验器重算并要求相等。
    source_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 按`tool_result_view_policy`得到的模型视图历史的SHA-256；历史为空时等于
    # `source_history_sha256`。
    view_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 构造快照时为没有冻结视图的Tool Result新建视图决定所用的策略。
    tool_result_view_policy: ToolResultViewPolicy
    # 继承的只读模型历史，至多 8192 个Item，只含已完成的Item，每个调用恰好配一个后续结果。
    items: tuple[Item, ...] = Field(default_factory=tuple, max_length=8192)
    # `items`里每个Tool Result恰好一个模型视图决定，按结果在历史中的顺序排列，至多 8192 个。
    tool_result_view_decisions: tuple[ToolResultViewDecision, ...] = Field(
        default_factory=tuple, max_length=8192
    )
    # 视图引用的每个Artifact的历史所有者，与视图引用一一对应，至多 16384 个。
    artifact_owners: tuple[ForkArtifactOwner, ...] = Field(default_factory=tuple, max_length=16384)

    @model_validator(mode="after")
    def safe_history(self) -> Self:
        """继承历史必须闭合、可复现，否则校验失败。

        具体为：只含已完成的文本、调用与结果Item（v2另允许目录拒绝及其固定结果），每个调用恰好有
        一个后续结果；每个Tool Result恰好冻结一个模型视图决定；Artifact所有者与视图引用一一对应；
        规范JSON不超过8 MiB，且摘要等于source_history_sha256。

        Item ID重复时抛出`ValueError("Fork历史Item身份重复")`；v2的拒绝配对不完整时抛出
        `ValueError("Fork工具拒绝事实及结果不完整或无效")`；视图决定与Tool Result不一一对应时抛出
        `ValueError("Fork历史必须为每个Tool Result冻结唯一模型视图")`；其余检查的错误消息见
        `model_invariants`里对应的校验函数。
        """
        if len({item.item_id for item in self.items}) != len(self.items):
            raise ValueError("Fork历史Item身份重复")
        from harnessix.thread.model_invariants import (
            validate_fork_artifact_owners,
            validate_fork_call_results,
            validate_fork_history_digest,
        )

        result_ids = validate_fork_call_results(self.items, self._allow_rejections)
        if self._allow_rejections:
            from harnessix.domain.errors import KernelError
            from harnessix.thread.tool_rejections import require_closed_rejection_items

            try:
                require_closed_rejection_items(self.items)
            except KernelError:
                raise ValueError("Fork工具拒绝事实及结果不完整或无效") from None
        decisions = self.tool_result_view_decisions
        decision_item_ids = [decision.item_id for decision in decisions]
        if len(set(decision_item_ids)) != len(decisions) or set(decision_item_ids) != result_ids:
            raise ValueError("Fork历史必须为每个Tool Result冻结唯一模型视图")
        validate_fork_artifact_owners(self.artifact_owners, decisions)
        validate_fork_history_digest(self.items, self.source_history_sha256)
        return self


# 第一版Fork快照（Agent Event v16起，`spec/thread-fork-v1.schema.json`）：继承历史不能含目录拒绝。
class ThreadForkSnapshot(_ThreadForkSnapshotBase):
    """冻结v1白名单；禁止在旧快照中加入拒绝历史。"""

    # 快照格式版本，固定为`harnessix.thread-fork/v1`，也是两个版本之间的判别字段。
    spec_version: Literal["harnessix.thread-fork/v1"] = "harnessix.thread-fork/v1"


# 第二版Fork快照（Agent Event v21起，`spec/thread-fork-v2.schema.json`）：继承历史可以含已闭合的
# 目录拒绝及其固定结果。
class ThreadForkSnapshotV2(_ThreadForkSnapshotBase):
    """v2继承闭合拒绝历史；拒绝记录不携带执行权限。"""

    # 允许继承历史里出现目录拒绝及其固定结果。类变量，不进入JSON。
    _allow_rejections: ClassVar[bool] = True
    # 快照格式版本，固定为`harnessix.thread-fork/v2`，也是两个版本之间的判别字段。
    spec_version: Literal["harnessix.thread-fork/v2"] = "harnessix.thread-fork/v2"


# 按spec_version区分的Fork快照。新Fork写v2；同一Fork请求已有子Thread时沿用它原来的版本。
ThreadForkSnapshotRecord = Annotated[
    ThreadForkSnapshot | ThreadForkSnapshotV2, Field(discriminator="spec_version")
]


# Thread的归档记录（v16起），由ThreadArchived归约产生；archived_event_sequence等于归档事件的序号。
# 归档后Thread不再接受事件，也不能作为Fork来源。
class ThreadArchiveRecord(ContractModel):
    # 记录格式版本，固定为`harnessix.thread-archive/v1`。
    spec_version: Literal["harnessix.thread-archive/v1"] = "harnessix.thread-archive/v1"
    # ThreadArchived事件的序号，至少为 2（序号 1 是创建事件），必须等于`Thread.sequence`。
    archived_event_sequence: int = Field(ge=2, strict=True)
    # ThreadArchived事件的发生时间，带时区。
    archived_at: AwareDatetime
    # 归档原因，取自事件的`reason`，1 至 1000 个Unicode字符；None表示没有给出原因。
    reason: str | None = Field(default=None, min_length=1, max_length=1000)


# 一次Compaction摘要发布后的活动模型历史窗口（v15起）。此后的模型历史由history_item_ids（首条用户
# 消息、摘要与保留的Item）加上发布后新增的原始Item组成，而不再是完整原始历史。
# raw_history_*记录发布时原始历史的长度、末项与身份摘要：以后据此确认这段前缀没有变化，并找出新增
# 的原始Item。history_tokens按历史文档的UTF-8字节数计量。窗口由CompactionWindowActivated发布，
# 必须紧跟摘要的结束事件；Reducer按context.compaction_window.build_compaction_window重建并逐字比对。
class CompactionWindow(ContractModel):
    # 窗口格式版本，固定为`harnessix.compaction-window/v1`。
    spec_version: Literal["harnessix.compaction-window/v1"] = "harnessix.compaction-window/v1"
    # 窗口的ID，在Thread的窗口链内唯一。
    window_id: UUID
    # 产生这次摘要的Compaction账本记录ID（`CompactionRecord.plan.compaction_id`）。
    compaction_id: UUID
    # 发布时的上一个活动窗口ID，即窗口链的前一节；None表示这是链上的第一个窗口。
    previous_window_id: UUID | None = None
    # 摘要账本记录结束事件的序号，至少为 3。
    source_finished_event_sequence: int = Field(ge=3, strict=True)
    # 发布本窗口的CompactionWindowActivated事件序号，至少为 4，必须等于
    # `source_finished_event_sequence + 1`。
    activated_event_sequence: int = Field(ge=4, strict=True)
    # 摘要计划所属的模型步骤，1 至 1000。
    model_step: int = Field(ge=1, le=1000, strict=True)
    # 窗口历史的Item ID（首条用户消息、摘要与保留的Item），按顺序排列，2 至 8192 个且不重复。
    history_item_ids: tuple[UUID, ...] = Field(min_length=2, max_length=8192)
    # 窗口历史模型视图的SHA-256，来自核对过的摘要候选。
    history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 窗口历史模型视图的大小，单位是上下文估算器的Token（`utf8-bytes/v1`，1 Token = 1 个UTF-8
    # 字节），1 至 8388608（8 MiB）。
    history_tokens: int = Field(ge=1, le=8_388_608, strict=True)
    # 发布时原始模型历史的Item数，1 至 8388608；之后的原始Item从这个位置起追加到窗口历史后面。
    raw_history_items: int = Field(ge=1, le=8_388_608, strict=True)
    # 发布时原始模型历史最后一个Item的ID，用来确认原始前缀没有变化。
    raw_history_last_item_id: UUID
    # 发布时原始模型历史全部Item ID（JSON数组）的SHA-256，用来确认原始前缀没有变化。
    raw_history_ids_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 发布事件的发生时间，带时区。
    activated_at: AwareDatetime

    @model_validator(mode="after")
    def coherent_window(self) -> Self:
        """发布事件必须紧邻摘要的结束事件，且窗口内的Item身份不重复。

        不紧邻时抛出`ValueError("窗口发布事件必须紧邻候选结束事件")`；Item ID重复时抛出
        `ValueError("活动窗口Item身份重复")`。
        """
        if self.activated_event_sequence != self.source_finished_event_sequence + 1:
            raise ValueError("窗口发布事件必须紧邻候选结束事件")
        if len(set(self.history_item_ids)) != len(self.history_item_ids):
            raise ValueError("活动窗口Item身份重复")
        return self


# 一个Turn的完整投影：用户的一次请求从接纳到终态的Item、模型尝试、Compaction账本与Context检查记录。
# request_id在Thread内唯一，request_fingerprint由接纳时的输入算出，同一请求重复提交时据此幂等接纳；
# retry_of_turn_id指向被重试的直接前一个Turn（v17起）。model_steps是已开始的模型步骤数，usage_step是
# 最后一个已记录完整响应用量的步骤：两者相等说明当前步骤的响应已经完整结束。
# 下面标注“agent-thread vN起”的字段在更早版本的Thread JSON里不存在，读取时取这里的默认值。
class Turn(ContractModel):
    # Turn的ID，取自TurnStarted事件的`turn_id`，在Thread内唯一。
    turn_id: UUID
    # 提交请求的幂等键，取自TurnStarted，在Thread内唯一。
    request_id: str
    # 接纳时由输入正文、预算、执行方式与重试来源算出的SHA-256十六进制串
    # （`agent.turn_admission.turn_request_fingerprint`），取自TurnStarted。
    request_fingerprint: str
    # 被重试的直接前一个Turn的ID（agent-thread v19起，对应Agent Event v17）；None表示不是重试。
    retry_of_turn_id: UUID | None = None
    # 执行方式（agent-thread v19起，对应Agent Event v18）：`immediate`接纳后立即驱动（默认）；
    # `deferred`只持久化接纳边界，由宿主稍后驱动。
    execution_mode: Literal["immediate", "deferred"] = "immediate"
    # 当前状态，新建时为`ACCEPTED`，迁移规则见`TURN_TRANSITIONS`与`turn_reducer._change_state`。
    status: TurnStatus = TurnStatus.ACCEPTED
    # 接纳时确定的资源预算，之后不变。
    budget: Budget
    # 接纳请求携带的W3C Trace Context；None表示请求没有携带。
    trace_context: TraceContext | None = None
    # Turn里的全部Item，按开始顺序排列（模型输出Item插在同一步骤内新到的Steering输入之前）。
    items: tuple[Item, ...] = ()
    # 已开始的模型步骤数，每次进入`CALLING_MODEL`加 1；新建时为 0。
    model_steps: int = 0
    # 最后一个已记录完整响应用量（UsageRecorded）的模型步骤序号；0 表示还没有记录。
    usage_step: int = 0
    # 整个Turn已记账的累计用量（Provider报告的Token数），含Compaction摘要请求。
    usage: Usage = Field(default_factory=Usage)
    # 各模型步骤的模型请求尝试记录，按开始顺序排列（agent-thread v4起）。
    model_attempts: tuple[ModelAttempt, ...] = ()
    # Compaction账本记录，按创建顺序排列，至多 1000 条（agent-thread v14起）。
    compactions: tuple[CompactionRecord, ...] = Field(default_factory=tuple, max_length=1000)
    # 各模型步骤的Context检查记录（agent-thread v10起）。
    context_inspections: tuple[ContextInspectionRecord, ...] = ()
    # 本Turn冻结的Tool Result模型视图决定（agent-thread v13起）。
    tool_result_view_decisions: tuple[ToolResultViewDecision, ...] = ()
    # 各模型步骤的模型历史检查记录（agent-thread v13起）。
    model_history_inspections: tuple[ModelHistoryInspectionRecord, ...] = ()
    # 终态迁移事件携带的结构化错误；`COMPLETED`与非终态时为None。
    error: AgentFailure | None = None
    # TurnStarted事件的发生时间；Turn时间预算从这里起算。
    created_at: datetime
    # 进入终态的事件的发生时间；未到终态时为None。
    completed_at: datetime | None = None

    @property
    def accounted_attempts(self) -> tuple[ModelAttempt, ...]:
        """全部需要记账的模型请求：各模型步骤的尝试加上Compaction摘要请求的尝试。"""
        return (
            *self.model_attempts,
            *(c.attempt for c in self.compactions if c.attempt is not None),
        )

    @property
    def usage_is_complete(self) -> bool:
        """用量账目能否断言完整。

        条件：至少开始过一个模型步骤，每个模型步骤都有尝试记录，全部尝试（含Compaction摘要请求的
        尝试）已结束且用量完整，没有开放的Compaction。没有开始过模型步骤时为False。
        """
        # 旧 Provider 未上报内部尝试，不能据成功响应的总量断言账目完整。
        return (
            self.model_steps > 0
            and {a.step for a in self.model_attempts} == set(range(1, self.model_steps + 1))
            and all(
                a.status != "running" and a.usage.completeness == "complete"
                for a in self.accounted_attempts
            )
            and all(c.status not in COMPACTION_OPEN for c in self.compactions)
        )


# Thread的完整投影，即reducer.replay把全部事件归约后的结果。sequence是最后一条已归约事件的序号；
# 同一时刻至多一个活跃Turn（active_turn_id）。fork_snapshot是Fork来源冻结的只读历史；archive非空后
# Thread不再接受事件。compaction_windows按发布顺序组成一条链，active_compaction_window_id指向链尾。
# 下面标注“agent-thread vN起”的字段在更早版本的Thread JSON里不存在，读取时取这里的默认值。
class Thread(ContractModel):
    # Thread的ID，取自首个事件的`AgentEvent.thread_id`。
    thread_id: UUID
    # Workspace的绝对路径，取自ThreadCreated或ThreadForked，之后不变。
    workspace: str
    # 最后一条已归约事件的序号；归约得到的Thread至少为 1，默认 0 只在手工构造时出现。
    sequence: int = 0
    # 当前活跃（未到终态）的Turn ID；None表示没有活跃Turn。
    active_turn_id: UUID | None = None
    # 全部Turn，按开始顺序排列。
    turns: tuple[Turn, ...] = ()
    # 已发布的活动Compaction窗口，按发布顺序组成线性链，至多 1000 个（agent-thread v15起）。
    compaction_windows: tuple[CompactionWindow, ...] = Field(default_factory=tuple, max_length=1000)
    # 链尾窗口的ID，此后的模型历史以它为基础；None表示还没有窗口（agent-thread v15起）。
    active_compaction_window_id: UUID | None = None
    # Fork来源冻结的只读历史；None表示不是Fork得到的Thread（agent-thread v16起）。
    fork_snapshot: ThreadForkSnapshotRecord | None = None
    # 归档记录；None表示未归档（agent-thread v16起）。
    archive: ThreadArchiveRecord | None = None
    # 首个事件的发生时间。
    created_at: datetime
    # 最后一条已归约事件的发生时间。
    updated_at: datetime

    @model_validator(mode="after")
    def closed_tool_rejections(self) -> Self:
        """每个目录拒绝事实（含Fork继承的）都配有唯一的固定失败结果，否则校验失败。

        不满足时抛出`ValueError("Thread目录拒绝配对不完整或无效")`。
        """
        from harnessix.domain.errors import KernelError
        from harnessix.thread.tool_rejections import require_closed_rejections

        try:
            require_closed_rejections(self)
        except KernelError:
            raise ValueError("Thread目录拒绝配对不完整或无效") from None
        return self

    @model_validator(mode="after")
    def linear_compaction_windows(self) -> Self:
        """校验跨Turn的结构不变量，任一不满足即校验失败。

        Compaction窗口组成线性链且活动窗口是链尾；Thread不能Fork自身；归档记录位于当前序号；
        重试Turn紧跟它的来源Turn，来源以失败、取消或中断结束且没有未知效果的Tool Result。

        自身Fork时抛出`ValueError("Thread不能Fork自身")`；归档序号不对时抛出
        `ValueError("归档记录必须位于Thread当前序号")`；窗口链与重试来源的错误消息见
        `model_invariants`里对应的校验函数。
        """
        from harnessix.thread.model_invariants import (
            validate_retry_sources,
            validate_window_chain,
        )

        validate_window_chain(self.compaction_windows, self.active_compaction_window_id)
        if self.fork_snapshot is not None and self.fork_snapshot.source_thread_id == self.thread_id:
            raise ValueError("Thread不能Fork自身")
        if self.archive is not None and self.archive.archived_event_sequence != self.sequence:
            raise ValueError("归档记录必须位于Thread当前序号")
        validate_retry_sources(self.turns)
        return self


# Thread的首个事件（序号1，不绑定Turn）：在给定的Workspace绝对路径上创建空Thread。
class ThreadCreated(ContractModel):
    # 判别字段，固定为`thread_created`。
    type: Literal["thread_created"] = "thread_created"
    # Workspace的绝对路径，1 至 4096 个字符，不能含NUL。
    workspace: str = Field(min_length=1, max_length=4096)

    @field_validator("workspace")
    @classmethod
    def absolute_workspace(cls, value: str) -> str:
        """Workspace必须是不含NUL的绝对路径。"""
        if "\x00" in value or not Path(value).is_absolute():
            raise ValueError("Workspace 必须使用绝对路径")
        return value


# Fork子Thread的首个事件（v16起）：带着来源Thread冻结的只读历史快照创建Thread，Workspace与来源相同。
# Session写入前用lifecycle.validate_fork_snapshot从来源重新求得快照并逐字比对。
class ThreadForked(ContractModel):
    # 判别字段，固定为`thread_forked`。
    type: Literal["thread_forked"] = "thread_forked"
    # Workspace的绝对路径，1 至 4096 个字符，不能含NUL；Runtime写入来源Thread的Workspace，
    # Reducer不核对两者相同。
    workspace: str = Field(min_length=1, max_length=4096)
    # 来源Thread冻结的只读历史快照（v1或v2）。
    snapshot: ThreadForkSnapshotRecord

    @field_validator("workspace")
    @classmethod
    def absolute_workspace(cls, value: str) -> str:
        """Workspace必须是不含NUL的绝对路径。"""
        if "\x00" in value or not Path(value).is_absolute():
            raise ValueError("Workspace 必须使用绝对路径")
        return value


# 归档Thread（v16起，不绑定Turn）：只能在没有活跃Turn时提交，之后Thread不再接受任何事件。
class ThreadArchived(ContractModel):
    # 判别字段，固定为`thread_archived`。
    type: Literal["thread_archived"] = "thread_archived"
    # 归档原因，1 至 1000 个Unicode字符；None表示不给出原因。
    reason: str | None = Field(default=None, min_length=1, max_length=1000)


# 接纳一个新Turn：Thread不能已有活跃Turn，turn_id与request_id在Thread内唯一。execution_mode=deferred
# （v18起）表示只持久化接纳边界、由宿主稍后驱动；retry_of_turn_id（v17起）只能指向最新的Turn。
class TurnStarted(ContractModel):
    # 判别字段，固定为`turn_started`。
    type: Literal["turn_started"] = "turn_started"
    # 提交请求的幂等键，1 至 256 个字符，在Thread内唯一。
    request_id: str = Field(min_length=1, max_length=256)
    # 请求指纹，64位小写十六进制（`agent.turn_admission.turn_request_fingerprint`）；同一
    # `request_id`再次提交时，指纹不同即以`request_conflict`拒绝。
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 被重试的Turn ID（Agent Event v17起），必须是Thread最新的Turn，以失败、取消或中断结束且没有
    # 未知效果的结果；None表示不是重试。v17之前的事件读取时取None，导出时去掉该字段。
    retry_of_turn_id: UUID | None = None
    # 执行方式（Agent Event v18起）：`immediate`立即驱动（默认）；`deferred`只持久化接纳边界。
    # v18之前的事件读取时取`immediate`，导出时去掉该字段。
    execution_mode: Literal["immediate", "deferred"] = "immediate"
    # 本Turn的资源预算。
    budget: Budget
    # 请求携带的W3C Trace Context；None表示没有。
    trace_context: TraceContext | None = None


# Turn状态迁移，规则见turn_reducer._change_state；非成功终态必须携带error。reason（v19起；
# tool_rejection v21起）只在CALLING_MODEL回到PREPARING_CONTEXT的模型重入时取normal以外的值。
class TurnStateChanged(ContractModel):
    # 判别字段，固定为`turn_state_changed`。
    type: Literal["turn_state_changed"] = "turn_state_changed"
    # 迁移的目标状态。
    status: TurnStatus
    # 结构化错误：进入`FAILED`、`CANCELLED`、`INTERRUPTED`时必填，成为`Turn.error`；进入
    # `COMPLETED`以及以`context_overflow`或`tool_rejection`重入时必须为None；其他非终态迁移
    # 不检查它，Reducer也不把它写入Turn。
    error: AgentFailure | None = None
    # 迁移原因：`normal`普通迁移（默认）；`context_overflow`上下文溢出后重新准备；`steering`
    # 运行中收到新的用户输入；`tool_rejection`本步骤有目录拒绝。v19之前的事件读取时取`normal`，
    # 导出时去掉该字段。
    reason: Literal["normal", "context_overflow", "steering", "tool_rejection"] = "normal"


# 在活跃Turn里开始一条Item；content必须与Turn当前阶段、未结算调用及审批事实相符
# （item_reducer._start_item）。
class ItemStarted(ContractModel):
    # 判别字段，固定为`item_started`。
    type: Literal["item_started"] = "item_started"
    # 新Item的ID，在Thread内（含Fork继承的历史）未被使用过。
    item_id: UUID
    # 新Item的正文。
    content: ItemContent


# 把一条已开始的Item落到终态，content的可变范围见Item上方的说明。
class ItemFinished(ContractModel):
    # 判别字段，固定为`item_finished`。
    type: Literal["item_finished"] = "item_finished"
    # 要结束的Item的ID，该Item必须仍是`STARTED`。
    item_id: UUID
    # Item的终态，只能是`COMPLETED`、`FAILED`或`CANCELLED`。
    status: Literal[ItemStatus.COMPLETED, ItemStatus.FAILED, ItemStatus.CANCELLED]
    # 定稿正文，`kind`必须与开始时相同。
    content: ItemContent
    # Item本身的终止错误；None表示没有错误。
    error: AgentFailure | None = None


# 一个模型步骤的响应完整结束时报告的用量，每步一次，只能在CALLING_MODEL记录。该步骤有尝试记录时，
# 用量必须等于最后一次成功尝试的用量且不再累加（尝试结算时已记账）；没有尝试记录的旧事件按这里累加。
class UsageRecorded(ContractModel):
    # 判别字段，固定为`usage_recorded`。
    type: Literal["usage_recorded"] = "usage_recorded"
    # 模型步骤序号，至少为 1；必须等于`Turn.model_steps`且大于`Turn.usage_step`。
    step: int = Field(ge=1)
    # 该步骤完整响应报告的用量（Provider报告的Token数）。
    usage: Usage


# 下一模型步骤发给模型的历史视图的检查记录（v13起），只能在PREPARING_CONTEXT为下一步骤记录一次。
# decisions是本步骤新冻结的Tool Result视图决定；Reducer用context.compaction_window的
# `prepare_active_model_history`从Session事实重算并逐字比对。
class ModelHistoryPrepared(ContractModel):
    # 判别字段，固定为`model_history_prepared`。
    type: Literal["model_history_prepared"] = "model_history_prepared"
    # 下一模型步骤的模型历史检查记录，`model_step`必须等于`Turn.model_steps + 1`。
    inspection: ModelHistoryInspectionRecord
    # 本步骤新冻结的Tool Result视图决定，至多 8192 个；默认空元组表示没有新决定。
    decisions: tuple[ToolResultViewDecision, ...] = Field(default_factory=tuple, max_length=8192)


# 发布一个活动Compaction窗口（v15起）：必须紧跟当前最新一次已摘要的Compaction的结束事件，且在目标
# 步骤的模型历史与Context记录之前；Reducer从Session事实重建窗口并逐字比对。
class CompactionWindowActivated(ContractModel):
    # 判别字段，固定为`compaction_window_activated`。
    type: Literal["compaction_window_activated"] = "compaction_window_activated"
    # 要发布的窗口；`activated_event_sequence`与`activated_at`必须等于本事件的序号与发生时间。
    window: CompactionWindow


# 事件载荷的判别联合，按type区分。Thread级事件（创建、Fork、归档）不绑定Turn；TurnStarted绑定
# 新Turn，其余事件只能绑定当前活跃Turn。
EventPayload = Annotated[
    ThreadCreated
    | ThreadForked
    | ThreadArchived
    | TurnStarted
    | TurnStateChanged
    | ItemStarted
    | ItemFinished
    | UsageRecorded
    | ModelAttemptStarted
    | ModelUsageObserved
    | ModelAttemptFinished
    | ModelHistoryPrepared
    | CompactionEvent
    | CompactionWindowActivated
    | ContextPrepared,
    Field(discriminator="type"),
]


# 尚未分配Thread与序号的事件；Session追加时补上thread_id与sequence，成为AgentEvent。
# schema_version是事件格式版本，新事件写最新版本。旧版本事件不得携带之后才引入的语义
# （event_compatibility.validate_event_boundary），序列化时也去掉旧版本没有的字段，使导出仍符合当时
# 冻结的Schema。
class EventDraft(ContractModel):
    # 事件格式版本，1 至 22，默认 22（当前版本）；决定这条事件允许携带哪些语义。
    schema_version: Literal[
        1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22
    ] = 22
    # 事件ID，默认新生成的UUIDv7。
    event_id: UUID = Field(default_factory=new_id)
    # 事件绑定的Turn ID：TurnStarted填新Turn的ID，其他Turn级事件填当前活跃Turn的ID；
    # 创建与Fork事件必须为None，归档事件不使用它。None表示不绑定Turn。
    turn_id: UUID | None = None
    # 事件发生时间，带时区，默认当前UTC时间；审批决定时间、Turn的创建与完成时间、Thread的
    # 更新时间都取自它。
    occurred_at: AwareDatetime = Field(default_factory=utc_now)
    # 事件载荷，按`type`区分。
    payload: EventPayload

    @model_serializer(mode="wrap")
    def serialize_event(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """按schema_version去掉该版本之后才新增的字段，使旧事件的导出符合当时冻结的Schema。"""
        from harnessix.thread.event_compatibility import (
            PAYLOAD_FIELDS_BY_VERSION,
            drop_failure_categories,
        )

        data: dict[str, Any] = handler(self)
        for introduced_in, payload_type, field in PAYLOAD_FIELDS_BY_VERSION:
            if self.schema_version < introduced_in and isinstance(self.payload, payload_type):
                data.get("payload", {}).pop(field, None)
        if self.schema_version < 3:
            drop_failure_categories(data)
        if self.schema_version == 1:
            content = data.get("payload", {}).get("content", {})
            if content.get("kind") == "tool_call":
                # 旧事件导出仍符合冻结的 v1 Schema，不泄漏兼容读取时补上的 v2 默认字段。
                content.pop("requires_approval", None)
                content.pop("tool_fingerprint", None)
        return data

    @model_validator(mode="after")
    def legacy_event_boundary(self) -> Self:
        """旧版本事件携带之后才引入的语义时校验失败（规则见event_compatibility）。"""
        from harnessix.thread.event_compatibility import validate_event_boundary

        validate_event_boundary(self)
        return self


# Session事件日志里的一条事件：sequence在Thread内从1开始连续递增，Reducer按序归约。
class AgentEvent(EventDraft):
    # 事件所属的Thread ID。
    thread_id: UUID
    # 事件在Thread内的序号，从 1 开始连续递增，没有缺口；Reducer拒绝不等于上一条加 1 的序号。
    sequence: int = Field(ge=1)


# 模型步骤进行中的一段实时增量：正文片段、推理预览或生成进度行。只在进程内推送给订阅者（如App Server
# 的长轮询缓冲），不写入事件日志；持久文本以Item完成事件为准。进度与预览的item_id是派生身份，不对应
# 持久Item；stream_sequence在同一item_id的增量流内递增。
class ItemDelta(ContractModel):
    # 增量所属的Thread ID。
    thread_id: UUID
    # 增量所属的Turn ID。
    turn_id: UUID
    # 正文增量为持久文本Item的ID；推理预览与生成进度为由Turn ID和步骤派生的身份，不对应持久Item。
    item_id: UUID
    # 产生增量的模型步骤序号，至少为 1。
    model_step: int = Field(ge=1)
    # 增量序号，至少为 1，在同一模型步骤的同一发布者内递增；同一`item_id`的增量按它排序，
    # 编号之间可以有间隔。
    stream_sequence: int = Field(ge=1)
    # 增量内容：正文与推理预览是接在已发布部分之后的文本片段；生成进度是一整行进度文本。
    delta: str
